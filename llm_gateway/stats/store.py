from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..pricing import PricingTable, round_cost
from .metrics import UsageMetrics, local_day_month
from .queries import StatsQueryMixin
from .quota import PeriodLimit, QuotaEvaluation, QuotaRule, _BucketCounter

LOG = logging.getLogger("llm-gateway.stats")


class StatsStore(StatsQueryMixin):
    """Async SQLite usage store with configurable retention, aggregation, and quotas."""

    SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS usage_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL,
        day TEXT NOT NULL,
        month TEXT NOT NULL,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        upstream_model TEXT NOT NULL,
        route TEXT NOT NULL,
        upstream_protocol TEXT NOT NULL DEFAULT '',
        adapter TEXT NOT NULL DEFAULT '',
        client TEXT NOT NULL,
        token_label TEXT NOT NULL DEFAULT 'legacy',
        status INTEGER NOT NULL,
        ok INTEGER NOT NULL,
        outcome TEXT NOT NULL DEFAULT '',
        usage_reported INTEGER NOT NULL DEFAULT 0,
        error_type TEXT NOT NULL DEFAULT '',
        duration_ms INTEGER NOT NULL DEFAULT 0,
        ttft_ms INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        uncached_input_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens INTEGER NOT NULL DEFAULT 0,
        cost REAL NOT NULL DEFAULT 0.0,
        currency TEXT NOT NULL DEFAULT 'CNY',
        quota_status TEXT NOT NULL DEFAULT 'ok',
        quota_rule TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);
    CREATE INDEX IF NOT EXISTS idx_usage_day ON usage_events(day, provider, model);
    CREATE INDEX IF NOT EXISTS idx_usage_month ON usage_events(month, provider, model);
    """

    def __init__(
        self,
        db_path: Path,
        retention_days: int = 180,
        pricing: PricingTable | None = None,
        quota_rules: list[QuotaRule] | None = None,
        enabled: bool = True,
    ):
        self.db_path = Path(db_path).expanduser()
        self.retention_days = max(1, int(retention_days or 180))
        self.pricing = pricing or PricingTable()
        self.quota_rules = list(quota_rules or [])
        self.enabled = enabled

        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=10000
        )
        self._counter_lock = threading.Lock()
        self._current_day, self._current_month = local_day_month()
        self._day_counts: dict[tuple[str, str], _BucketCounter] = {}
        self._month_counts: dict[tuple[str, str], _BucketCounter] = {}
        self._closed = False
        self._writer: threading.Thread | None = None

        if self.enabled:
            self.db_path.parent.mkdir(
                parents=True, exist_ok=True, mode=0o700
            )
            self._init_db()
            self._reload_counters()
            self._writer = threading.Thread(
                target=self._writer_loop,
                name="llm-stats-writer",
                daemon=True,
            )
            self._writer.start()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            auto_vacuum = int(
                conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0
            )
            if auto_vacuum != 2:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL;")
                conn.execute("VACUUM;")
            conn.executescript(self.SCHEMA_SQL)
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(usage_events)")
            }
            migrations = {
                "request_id": "TEXT NOT NULL DEFAULT ''",
                "token_label": "TEXT NOT NULL DEFAULT 'legacy'",
                "upstream_protocol": "TEXT NOT NULL DEFAULT ''",
                "adapter": "TEXT NOT NULL DEFAULT ''",
                "outcome": "TEXT NOT NULL DEFAULT ''",
                "usage_reported": "INTEGER NOT NULL DEFAULT 0",
            }
            for column, definition in migrations.items():
                if column not in columns:
                    conn.execute(
                        f"ALTER TABLE usage_events ADD COLUMN {column} {definition}"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_token "
                "ON usage_events(token_label, day)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_request_id "
                "ON usage_events(request_id)"
            )
            conn.commit()
            self._prune_conn(conn)
            self._checkpoint_conn(conn)
            self._secure_db_files()
        finally:
            conn.close()

    def _secure_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{self.db_path}{suffix}")
            if not path.exists():
                continue
            try:
                path.chmod(0o600)
            except OSError:
                pass

    def _checkpoint_conn(self, conn: sqlite3.Connection) -> None:
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error:
            LOG.warning("usage WAL checkpoint failed", exc_info=True)

    def _prune_conn(self, conn: sqlite3.Connection) -> int:
        cutoff = time.time() - self.retention_days * 86400
        cursor = conn.execute(
            "DELETE FROM usage_events WHERE ts < ?", (cutoff,)
        )
        deleted = cursor.rowcount if cursor.rowcount is not None else 0
        conn.commit()
        if deleted > 0:
            try:
                conn.execute("PRAGMA incremental_vacuum(1000);")
                conn.commit()
            except sqlite3.Error:
                LOG.warning("usage incremental vacuum failed", exc_info=True)
            LOG.info(
                "pruned %d expired usage rows (>%dd)",
                deleted,
                self.retention_days,
            )
        return deleted

    def prune_now(self) -> int:
        if not self.enabled:
            return 0
        conn = self._connect()
        try:
            deleted = self._prune_conn(conn)
            self._checkpoint_conn(conn)
            self._secure_db_files()
            return deleted
        finally:
            conn.close()

    def reprice_all(self) -> int:
        if not self.enabled:
            return 0
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, ts, provider, model, uncached_input_tokens,
                       cache_read_tokens, cache_write_tokens, output_tokens,
                       total_tokens
                FROM usage_events
                """
            ).fetchall()
            updates: list[tuple[float, str, int]] = []
            for row in rows:
                model = str(row["model"] or "")
                bare = model.split("/", 1)[1] if "/" in model else model
                uncached = int(row["uncached_input_tokens"] or 0)
                cache_read = int(row["cache_read_tokens"] or 0)
                cache_write = int(row["cache_write_tokens"] or 0)
                output = int(row["output_tokens"] or 0)
                metrics = UsageMetrics(
                    input_tokens=uncached + cache_read + cache_write,
                    uncached_input_tokens=uncached,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    output_tokens=output,
                    total_tokens=int(row["total_tokens"] or 0),
                )
                cost, _ = self.pricing.calculate(
                    str(row["provider"] or ""),
                    model,
                    bare,
                    metrics,
                    ts=float(row["ts"] or 0.0),
                )
                updates.append((cost, self.pricing.currency, int(row["id"])))
            if updates:
                conn.executemany(
                    "UPDATE usage_events SET cost = ?, currency = ? WHERE id = ?",
                    updates,
                )
                conn.commit()
            self._reload_counters()
            return len(updates)
        finally:
            conn.close()

    def _read_counters(
        self, conn: sqlite3.Connection, day: str, month: str
    ) -> tuple[
        dict[tuple[str, str], _BucketCounter],
        dict[tuple[str, str], _BucketCounter],
    ]:
        day_map: dict[tuple[str, str], _BucketCounter] = {}
        month_map: dict[tuple[str, str], _BucketCounter] = {}
        for row in conn.execute(
            """
            SELECT provider, model, COUNT(*) AS reqs,
                   COALESCE(SUM(total_tokens), 0) AS toks,
                   COALESCE(SUM(cost), 0.0) AS cost
            FROM usage_events
            WHERE day = ? AND status != 429
            GROUP BY provider, model
            """,
            (day,),
        ):
            day_map[(str(row["provider"]), str(row["model"]))] = (
                _BucketCounter(
                    requests=int(row["reqs"] or 0),
                    tokens=int(row["toks"] or 0),
                    cost=float(row["cost"] or 0.0),
                )
            )
        for row in conn.execute(
            """
            SELECT provider, model, COUNT(*) AS reqs,
                   COALESCE(SUM(total_tokens), 0) AS toks,
                   COALESCE(SUM(cost), 0.0) AS cost
            FROM usage_events
            WHERE month = ? AND status != 429
            GROUP BY provider, model
            """,
            (month,),
        ):
            month_map[(str(row["provider"]), str(row["model"]))] = (
                _BucketCounter(
                    requests=int(row["reqs"] or 0),
                    tokens=int(row["toks"] or 0),
                    cost=float(row["cost"] or 0.0),
                )
            )
        return day_map, month_map

    def _load_counters(
        self, day: str, month: str
    ) -> tuple[
        dict[tuple[str, str], _BucketCounter],
        dict[tuple[str, str], _BucketCounter],
    ]:
        if not (self.enabled and self.db_path.is_file()):
            return {}, {}
        conn = self._connect()
        try:
            return self._read_counters(conn, day, month)
        finally:
            conn.close()

    def _reload_counters(self) -> None:
        day, month = local_day_month()
        day_map, month_map = self._load_counters(day, month)
        with self._counter_lock:
            self._current_day = day
            self._current_month = month
            self._day_counts = day_map
            self._month_counts = month_map

    def _ensure_counter_window(self) -> None:
        day, month = local_day_month()
        if day != self._current_day or month != self._current_month:
            self._reload_counters()

    def _writer_loop(self) -> None:
        conn = self._connect()
        last_prune = time.time()
        try:
            while True:
                try:
                    item = self._queue.get(timeout=5.0)
                except queue.Empty:
                    if time.time() - last_prune >= 21600:
                        try:
                            self._prune_conn(conn)
                            self._checkpoint_conn(conn)
                            self._secure_db_files()
                        except Exception:
                            LOG.warning(
                                "periodic usage prune failed", exc_info=True
                            )
                        last_prune = time.time()
                    continue

                if item is None:
                    self._queue.task_done()
                    break

                batch = [item]
                stop_after = False
                while len(batch) < 64:
                    try:
                        nxt = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        self._queue.task_done()
                        stop_after = True
                        break
                    batch.append(nxt)

                try:
                    self._insert_batch(conn, batch)
                except Exception:
                    LOG.warning(
                        "failed to persist usage events", exc_info=True
                    )
                finally:
                    for _ in batch:
                        self._queue.task_done()

                if stop_after:
                    return

                if time.time() - last_prune >= 21600:
                    try:
                        self._prune_conn(conn)
                        self._checkpoint_conn(conn)
                        self._secure_db_files()
                    except Exception:
                        LOG.warning(
                            "periodic usage prune failed", exc_info=True
                        )
                    last_prune = time.time()
        finally:
            conn.close()

    def _insert_batch(
        self, conn: sqlite3.Connection, batch: list[dict[str, Any]]
    ) -> None:
        conn.executemany(
            """
            INSERT INTO usage_events (
                request_id, ts, day, month, provider, model, upstream_model, route,
                upstream_protocol, adapter, client, token_label, status, ok,
                outcome, usage_reported, error_type, duration_ms, ttft_ms,
                input_tokens, uncached_input_tokens, cache_read_tokens,
                cache_write_tokens, output_tokens, reasoning_tokens,
                total_tokens, cost, currency, quota_status, quota_rule
            ) VALUES (
                :request_id, :ts, :day, :month, :provider, :model, :upstream_model, :route,
                :upstream_protocol, :adapter, :client, :token_label, :status, :ok,
                :outcome, :usage_reported, :error_type, :duration_ms, :ttft_ms,
                :input_tokens, :uncached_input_tokens, :cache_read_tokens,
                :cache_write_tokens, :output_tokens, :reasoning_tokens,
                :total_tokens, :cost, :currency, :quota_status, :quota_rule
            )
            """,
            batch,
        )
        conn.commit()

    def flush(self, timeout: float = 5.0) -> None:
        if not self.enabled or self._closed:
            return
        deadline = time.time() + timeout
        while not self._queue.empty() and time.time() < deadline:
            time.sleep(0.01)
        self._queue.join()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.enabled and self._writer is not None:
            try:
                self._queue.put(None, timeout=2.0)
                self._writer.join(timeout=5.0)
            except Exception:
                pass

    def _sum_for_rule(
        self,
        rule: QuotaRule,
        buckets: dict[tuple[str, str], _BucketCounter],
    ) -> _BucketCounter:
        total = _BucketCounter()
        for (provider, canonical_model), counter in buckets.items():
            bare_model = (
                canonical_model.split("/", 1)[1]
                if "/" in canonical_model
                else canonical_model
            )
            if rule.matches(provider, canonical_model, bare_model):
                total.add(counter.requests, counter.tokens, counter.cost)
        return total

    def _evaluate_rule_metrics(
        self,
        rule: QuotaRule,
        day_usage: _BucketCounter,
        month_usage: _BucketCounter,
    ) -> tuple[str, list[dict[str, Any]]]:
        alerts: list[dict[str, Any]] = []
        worst = "ok"
        rank = {"ok": 0, "warning": 1, "exceeded": 2, "blocked": 3}

        def check_period(
            period_name: str, limit: PeriodLimit, usage: _BucketCounter
        ) -> None:
            nonlocal worst
            checks = (
                ("tokens", usage.tokens, limit.tokens),
                ("requests", usage.requests, limit.requests),
                ("cost", round_cost(usage.cost), limit.cost),
            )
            for metric_name, used_val, limit_val in checks:
                if limit_val is None or limit_val <= 0:
                    continue
                ratio = float(used_val) / float(limit_val)
                if ratio >= 1.0:
                    state = "blocked" if rule.action == "block" else "exceeded"
                elif ratio >= rule.warn_ratio:
                    state = "warning"
                else:
                    state = "ok"
                if rank[state] > rank[worst]:
                    worst = state
                if state != "ok":
                    alerts.append(
                        {
                            "rule_id": rule.id,
                            "label": rule.label
                            or f"{rule.scope}:{rule.target}",
                            "scope": rule.scope,
                            "target": rule.target,
                            "action": rule.action,
                            "period": period_name,
                            "metric": metric_name,
                            "used": used_val,
                            "limit": limit_val,
                            "ratio": round(ratio, 4),
                            "pct": round(ratio * 100.0, 1),
                            "status": state,
                        }
                    )

        check_period("daily", rule.daily, day_usage)
        check_period("monthly", rule.monthly, month_usage)
        return worst, alerts

    def evaluate_quota(
        self, provider: str, canonical_model: str, bare_model: str = ""
    ) -> QuotaEvaluation:
        if not self.quota_rules:
            return QuotaEvaluation(blocked=False, status="ok")
        self._ensure_counter_window()
        with self._counter_lock:
            day_snapshot = dict(self._day_counts)
            month_snapshot = dict(self._month_counts)

        blocking_alerts: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        worst = "ok"
        rank = {"ok": 0, "warning": 1, "exceeded": 2, "blocked": 3}

        for rule in self.quota_rules:
            if not rule.matches(provider, canonical_model, bare_model):
                continue
            day_usage = self._sum_for_rule(rule, day_snapshot)
            month_usage = self._sum_for_rule(rule, month_snapshot)
            rule_status, alerts = self._evaluate_rule_metrics(
                rule, day_usage, month_usage
            )
            if rank[rule_status] > rank[worst]:
                worst = rule_status
            for alert in alerts:
                if alert["status"] == "blocked":
                    blocking_alerts.append(alert)
                else:
                    warnings.append(alert)

        return QuotaEvaluation(
            blocked=bool(blocking_alerts),
            status=worst,
            blocking_alerts=blocking_alerts,
            warnings=warnings,
        )

    def record(
        self,
        *,
        provider: str,
        canonical_model: str,
        upstream_model: str,
        route: str,
        client: str,
        status: int,
        duration_ms: int,
        metrics: UsageMetrics | None = None,
        upstream_protocol: str = "",
        adapter: str = "",
        outcome: str = "",
        error_type: str = "",
        quota_status: str = "ok",
        quota_rule: str = "",
        token_label: str = "legacy",
        ts: float | None = None,
        request_id: str = "",
    ) -> dict[str, Any]:
        event_ts = ts if ts is not None else time.time()
        day, month = local_day_month(event_ts)
        usage = metrics or UsageMetrics()
        bare_model = (
            canonical_model.split("/", 1)[1]
            if "/" in canonical_model
            else canonical_model
        )
        cost, _ = self.pricing.calculate(
            provider, canonical_model, bare_model, usage, ts=event_ts
        )
        resolved_outcome = str(outcome or usage.outcome or "").strip()
        if not resolved_outcome and error_type:
            resolved_outcome = "failed"
        semantic_ok = resolved_outcome not in (
            "failed",
            "incomplete",
            "cancelled",
        )
        ok = 1 if 200 <= status < 300 and semantic_ok else 0

        event = {
            "request_id": str(request_id or ""),
            "ts": event_ts,
            "day": day,
            "month": month,
            "provider": provider,
            "model": canonical_model,
            "upstream_model": upstream_model,
            "route": route,
            "upstream_protocol": str(upstream_protocol or ""),
            "adapter": str(adapter or ""),
            "client": client,
            "token_label": str(token_label or "legacy"),
            "status": int(status),
            "ok": ok,
            "outcome": resolved_outcome,
            "usage_reported": 1 if usage.has_usage else 0,
            "error_type": str(error_type or ""),
            "duration_ms": max(0, int(duration_ms)),
            "ttft_ms": max(0, int(usage.ttft_ms)),
            "input_tokens": max(0, int(usage.input_tokens)),
            "uncached_input_tokens": max(
                0, int(usage.uncached_input_tokens)
            ),
            "cache_read_tokens": max(0, int(usage.cache_read_tokens)),
            "cache_write_tokens": max(0, int(usage.cache_write_tokens)),
            "output_tokens": max(0, int(usage.output_tokens)),
            "reasoning_tokens": max(0, int(usage.reasoning_tokens)),
            "total_tokens": max(0, int(usage.total_tokens)),
            "cost": cost,
            "currency": self.pricing.currency,
            "quota_status": str(quota_status or "ok"),
            "quota_rule": str(quota_rule or ""),
        }

        if status != 429:
            self._ensure_counter_window()
            key = (provider, canonical_model)
            with self._counter_lock:
                if day == self._current_day:
                    self._day_counts.setdefault(key, _BucketCounter()).add(
                        1, event["total_tokens"], cost
                    )
                if month == self._current_month:
                    self._month_counts.setdefault(
                        key, _BucketCounter()
                    ).add(1, event["total_tokens"], cost)

        if self.enabled and not self._closed:
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                LOG.warning("usage stats queue full; dropping event")
        return event
