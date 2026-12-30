"""Read-only analytics queries for the statistics store."""

from __future__ import annotations

import calendar
import datetime
import time
from pathlib import Path
from typing import Any

from ..pricing import round_cost
from .metrics import local_day_month
from .payloads import decode_payload
from .quota import PeriodLimit, _BucketCounter


_UPSTREAM_ERROR_SQL = """(
    error_type IN (
        'upstream_disconnect', 'upstream_stream_failed',
        'upstream_error', 'api_error'
    )
    OR error_type LIKE 'http_5%'
    OR (
        status = 429
        AND error_type NOT IN (
            'quota_exceeded', 'client_disconnect', 'invalid_request_error'
        )
    )
)"""
_UPSTREAM_ATTEMPT_SQL = f"(forwarded = 1 OR {_UPSTREAM_ERROR_SQL})"
_UPSTREAM_TARGET_BUCKETS = 180
_BUCKET_MINUTES = {
    "10m": 10,
    "15m": 15,
    "20m": 20,
    "30m": 30,
    "45m": 45,
    "hour": 60,
    "90m": 90,
    "2h": 120,
    "3h": 180,
    "4h": 240,
    "6h": 360,
    "8h": 480,
    "12h": 720,
    "day": 1440,
}


class StatsQueryMixin:
    """Analytics queries shared by the statistics store."""

    @staticmethod
    def _parse_day(value: str) -> datetime.date | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.date.fromisoformat(text)
        except ValueError:
            return None

    def _resolve_range(
        self,
        range_key: str = "30d",
        start_date: str = "",
        end_date: str = "",
    ) -> tuple[str, str, str]:
        now_dt = datetime.datetime.fromtimestamp(time.time()).astimezone()
        today = now_dt.date()
        retention_start = today - datetime.timedelta(
            days=self.retention_days - 1
        )

        start = self._parse_day(start_date)
        end = self._parse_day(end_date)
        if start is not None and end is not None:
            if start > end:
                start, end = end, start
            start = max(start, retention_start)
            end = min(end, today)
            if start > end:
                start = end = min(max(start, retention_start), today)
            return "custom", start.isoformat(), end.isoformat()

        key = (range_key or "30d").strip().lower()
        if key == "today":
            days = 1
        elif key == "7d":
            days = 7
        elif key == "30d":
            days = 30
        elif key == "90d":
            days = 90
        elif key == "180d":
            days = 180
        else:
            days = self.retention_days
        days = max(1, min(days, self.retention_days))
        start = today - datetime.timedelta(days=days - 1)
        return key, start.isoformat(), today.isoformat()

    def _range_clause(
        self,
        range_key: str,
        provider: str = "",
        model: str = "",
        token_label: str = "",
        start_date: str = "",
        end_date: str = "",
        resolved: tuple[str, str, str] | None = None,
    ) -> tuple[str, list[Any]]:
        if resolved is None:
            resolved = self._resolve_range(range_key, start_date, end_date)
        _, start_day, end_day = resolved
        clauses: list[str] = ["day >= ?", "day <= ?"]
        params: list[Any] = [start_day, end_day]

        if provider and provider != "all":
            clauses.append("provider = ?")
            params.append(provider)
        if model and model != "all":
            clauses.append("model = ?")
            params.append(model)
        if token_label and token_label != "all":
            clauses.append("token_label = ?")
            params.append(token_label)
        return " AND ".join(clauses), params

    def query_summary(
        self,
        range_key: str = "30d",
        provider: str = "",
        model: str = "",
        token_label: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> dict[str, Any]:
        resolved = self._resolve_range(range_key, start_date, end_date)
        resolved_key, from_day, to_day = resolved
        if not self.enabled:
            return {
                "enabled": False,
                "range": resolved_key,
                "from": from_day,
                "to": to_day,
                "currency": self.pricing.currency,
            }
        where, params = self._range_clause(
            range_key, provider, model, token_label, resolved=resolved
        )
        from_date = datetime.date.fromisoformat(from_day)
        to_date = datetime.date.fromisoformat(to_day)
        period_days = max(1, (to_date - from_date).days + 1)
        previous_to = from_date - datetime.timedelta(days=1)
        previous_from = previous_to - datetime.timedelta(days=period_days - 1)
        current_today = (
            datetime.datetime.fromtimestamp(time.time()).astimezone().date()
        )
        retention_start = current_today - datetime.timedelta(
            days=self.retention_days - 1
        )
        previous_available = previous_from >= retention_start
        previous_where, previous_params = self._range_clause(
            "custom",
            provider,
            model,
            token_label,
            start_date=previous_from.isoformat(),
            end_date=previous_to.isoformat(),
        )
        conn = self._connect()
        try:
            row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_requests,
                    COALESCE(SUM(ok), 0) AS ok_requests,
                    COALESCE(SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END), 0) AS blocked_requests,
                    COALESCE(SUM(CASE WHEN quota_status IN ('warning', 'exceeded', 'blocked') THEN 1 ELSE 0 END), 0) AS quota_alert_requests,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(uncached_input_tokens), 0) AS uncached_input_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0.0) AS total_cost,
                    COALESCE(AVG(CASE WHEN status != 429 THEN duration_ms END), 0) AS avg_duration_ms,
                    COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0) AS avg_ttft_ms
                FROM usage_events
                WHERE {where}
                """,
                params,
            ).fetchone()
            previous_row = None
            if previous_available:
                previous_row = conn.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_requests,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(cost), 0.0) AS total_cost,
                        COALESCE(AVG(CASE WHEN status != 429 THEN duration_ms END), 0) AS avg_duration_ms,
                        COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0) AS avg_ttft_ms
                    FROM usage_events
                    WHERE {previous_where}
                    """,
                    previous_params,
                ).fetchone()

            top_row = conn.execute(
                f"""
                SELECT model, provider, COUNT(*) AS reqs,
                       COALESCE(SUM(total_tokens), 0) AS tokens
                FROM usage_events
                WHERE {where}
                GROUP BY provider, model
                ORDER BY tokens DESC, reqs DESC
                LIMIT 1
                """,
                params,
            ).fetchone()

            today_str, month_str = local_day_month()
            filter_clauses: list[str] = []
            filter_params: list[Any] = []
            if provider and provider != "all":
                filter_clauses.append("provider = ?")
                filter_params.append(provider)
            if model and model != "all":
                filter_clauses.append("model = ?")
                filter_params.append(model)
            if token_label and token_label != "all":
                filter_clauses.append("token_label = ?")
                filter_params.append(token_label)
            filter_sql = "".join(
                f" AND {clause}" for clause in filter_clauses
            )
            today_row = conn.execute(
                f"""
                SELECT COUNT(*) AS reqs,
                       COALESCE(SUM(total_tokens), 0) AS tokens,
                       COALESCE(SUM(cost), 0.0) AS cost
                FROM usage_events
                WHERE day = ? AND status != 429{filter_sql}
                """,
                [today_str, *filter_params],
            ).fetchone()
            month_row = conn.execute(
                f"""
                SELECT COUNT(*) AS reqs,
                       COALESCE(SUM(total_tokens), 0) AS tokens,
                       COALESCE(SUM(cost), 0.0) AS cost
                FROM usage_events
                WHERE month = ? AND status != 429{filter_sql}
                """,
                [month_str, *filter_params],
            ).fetchone()
        finally:
            conn.close()

        total_requests = int(row["total_requests"] or 0)
        ok_requests = int(row["ok_requests"] or 0)
        input_tokens = int(row["input_tokens"] or 0)
        cache_read = int(row["cache_read_tokens"] or 0)
        success_rate = (
            ok_requests / total_requests * 100.0 if total_requests else 0.0
        )
        cache_hit_rate = (
            cache_read / input_tokens * 100.0 if input_tokens else 0.0
        )
        previous: dict[str, Any] = {
            "from": previous_from.isoformat(),
            "to": previous_to.isoformat(),
            "available": bool(previous_available and previous_row is not None),
            "total_requests": None,
            "total_tokens": None,
            "total_cost": None,
            "avg_duration_ms": None,
            "avg_ttft_ms": None,
        }
        if previous["available"] and previous_row is not None:
            previous.update(
                {
                    "total_requests": int(
                        previous_row["total_requests"] or 0
                    ),
                    "total_tokens": int(previous_row["total_tokens"] or 0),
                    "total_cost": round_cost(
                        previous_row["total_cost"]
                    ),
                    "avg_duration_ms": int(
                        round(float(previous_row["avg_duration_ms"] or 0))
                    ),
                    "avg_ttft_ms": int(
                        round(float(previous_row["avg_ttft_ms"] or 0))
                    ),
                }
            )

        return {
            "enabled": True,
            "range": resolved_key,
            "from": from_day,
            "to": to_day,
            "retention_days": self.retention_days,
            "currency": self.pricing.currency,
            "total_requests": total_requests,
            "ok_requests": ok_requests,
            "error_requests": total_requests - ok_requests,
            "blocked_requests": int(row["blocked_requests"] or 0),
            "quota_alert_requests": int(row["quota_alert_requests"] or 0),
            "success_rate": round(success_rate, 2),
            "input_tokens": input_tokens,
            "uncached_input_tokens": int(row["uncached_input_tokens"] or 0),
            "cache_read_tokens": cache_read,
            "cache_write_tokens": int(row["cache_write_tokens"] or 0),
            "cache_hit_rate": round(cache_hit_rate, 2),
            "output_tokens": int(row["output_tokens"] or 0),
            "reasoning_tokens": int(row["reasoning_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "total_cost": round_cost(row["total_cost"]),
            "avg_duration_ms": int(
                round(float(row["avg_duration_ms"] or 0))
            ),
            "avg_ttft_ms": int(round(float(row["avg_ttft_ms"] or 0))),
            "previous": previous,
            "top_model": (
                {
                    "model": str(top_row["model"]),
                    "provider": str(top_row["provider"]),
                    "requests": int(top_row["reqs"] or 0),
                    "total_tokens": int(top_row["tokens"] or 0),
                }
                if top_row
                else None
            ),
            "today": {
                "day": today_str,
                "requests": int(today_row["reqs"] or 0),
                "total_tokens": int(today_row["tokens"] or 0),
                "cost": round_cost(today_row["cost"]),
            },
            "this_month": {
                "month": month_str,
                "requests": int(month_row["reqs"] or 0),
                "total_tokens": int(month_row["tokens"] or 0),
                "cost": round_cost(month_row["cost"]),
            },
        }

    def query_models(
        self,
        range_key: str = "30d",
        provider: str = "",
        model: str = "",
        token_label: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> dict[str, Any]:
        resolved = self._resolve_range(range_key, start_date, end_date)
        resolved_key, from_day, to_day = resolved
        if not self.enabled:
            return {
                "range": resolved_key,
                "from": from_day,
                "to": to_day,
                "currency": self.pricing.currency,
                "models": [],
                "providers": [],
                "filters": {
                    "providers": [],
                    "models": [],
                    "tokens": [],
                },
            }
        where, params = self._range_clause(
            range_key, provider, model, token_label, resolved=resolved
        )
        option_where, option_params = self._range_clause(
            range_key, resolved=resolved
        )
        conn = self._connect()
        try:
            model_rows = conn.execute(
                f"""
                SELECT
                    provider,
                    model,
                    COUNT(*) AS requests,
                    COALESCE(SUM(ok), 0) AS ok_requests,
                    COALESCE(SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END), 0) AS blocked_requests,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0.0) AS cost,
                    COALESCE(AVG(CASE WHEN status != 429 THEN duration_ms END), 0) AS avg_duration_ms,
                    COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0) AS avg_ttft_ms
                FROM usage_events
                WHERE {where}
                GROUP BY provider, model
                ORDER BY total_tokens DESC, requests DESC
                """,
                params,
            ).fetchall()

            provider_rows = conn.execute(
                f"""
                SELECT
                    provider,
                    COUNT(*) AS requests,
                    COALESCE(SUM(ok), 0) AS ok_requests,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cost), 0.0) AS cost
                FROM usage_events
                WHERE {where}
                GROUP BY provider
                ORDER BY total_tokens DESC, requests DESC
                """,
                params,
            ).fetchall()

            provider_option_rows = conn.execute(
                f"""
                SELECT provider, COUNT(*) AS requests,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM usage_events
                WHERE {option_where}
                GROUP BY provider
                ORDER BY total_tokens DESC, provider ASC
                """,
                option_params,
            ).fetchall()
            model_option_rows = conn.execute(
                f"""
                SELECT provider, model
                FROM usage_events
                WHERE {option_where}
                GROUP BY provider, model
                ORDER BY provider ASC, model ASC
                """,
                option_params,
            ).fetchall()
            token_option_rows = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(token_label, ''), 'legacy') AS token_label,
                       COUNT(*) AS requests,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM usage_events
                WHERE {option_where}
                GROUP BY COALESCE(NULLIF(token_label, ''), 'legacy')
                ORDER BY total_tokens DESC, token_label ASC
                """,
                option_params,
            ).fetchall()
        finally:
            conn.close()

        models: list[dict[str, Any]] = []
        for row in model_rows:
            reqs = int(row["requests"] or 0)
            ok_reqs = int(row["ok_requests"] or 0)
            inp = int(row["input_tokens"] or 0)
            cache_r = int(row["cache_read_tokens"] or 0)
            models.append(
                {
                    "provider": str(row["provider"]),
                    "model": str(row["model"]),
                    "requests": reqs,
                    "ok_requests": ok_reqs,
                    "blocked_requests": int(row["blocked_requests"] or 0),
                    "success_rate": round(
                        (ok_reqs / reqs * 100.0) if reqs else 0.0, 2
                    ),
                    "input_tokens": inp,
                    "cache_read_tokens": cache_r,
                    "cache_write_tokens": int(
                        row["cache_write_tokens"] or 0
                    ),
                    "cache_hit_rate": round(
                        (cache_r / inp * 100.0) if inp else 0.0, 2
                    ),
                    "output_tokens": int(row["output_tokens"] or 0),
                    "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "cost": round_cost(row["cost"]),
                    "avg_duration_ms": int(
                        round(float(row["avg_duration_ms"] or 0))
                    ),
                    "avg_ttft_ms": int(
                        round(float(row["avg_ttft_ms"] or 0))
                    ),
                }
            )

        providers: list[dict[str, Any]] = []
        for row in provider_rows:
            reqs = int(row["requests"] or 0)
            ok_reqs = int(row["ok_requests"] or 0)
            providers.append(
                {
                    "provider": str(row["provider"]),
                    "requests": reqs,
                    "ok_requests": ok_reqs,
                    "success_rate": round(
                        (ok_reqs / reqs * 100.0) if reqs else 0.0, 2
                    ),
                    "input_tokens": int(row["input_tokens"] or 0),
                    "output_tokens": int(row["output_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "cost": round_cost(row["cost"]),
                }
            )

        return {
            "range": resolved_key,
            "from": from_day,
            "to": to_day,
            "currency": self.pricing.currency,
            "models": models,
            "providers": providers,
            "filters": {
                "providers": [
                    {
                        "provider": str(row["provider"]),
                        "requests": int(row["requests"] or 0),
                        "total_tokens": int(row["total_tokens"] or 0),
                    }
                    for row in provider_option_rows
                ],
                "models": [
                    {
                        "provider": str(row["provider"]),
                        "model": str(row["model"]),
                    }
                    for row in model_option_rows
                ],
                "tokens": [
                    {
                        "token_label": str(row["token_label"]),
                        "requests": int(row["requests"] or 0),
                        "total_tokens": int(row["total_tokens"] or 0),
                    }
                    for row in token_option_rows
                ],
            },
        }

    def query_daily(
        self,
        range_key: str = "30d",
        provider: str = "",
        model: str = "",
        token_label: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> dict[str, Any]:
        resolved = self._resolve_range(range_key, start_date, end_date)
        resolved_key, from_day, to_day = resolved
        if not self.enabled:
            return {
                "enabled": False,
                "range": resolved_key,
                "from": from_day,
                "to": to_day,
                "currency": self.pricing.currency,
                "days": [],
            }
        where, params = self._range_clause(
            range_key, provider, model, token_label, resolved=resolved
        )
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT
                    day,
                    COUNT(*) AS requests,
                    COALESCE(SUM(ok), 0) AS ok_requests,
                    COALESCE(SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END), 0) AS blocked_requests,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0.0) AS cost,
                    COALESCE(AVG(CASE WHEN status != 429 THEN duration_ms END), 0) AS avg_duration_ms,
                    COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0) AS avg_ttft_ms
                FROM usage_events
                WHERE {where}
                GROUP BY day
                ORDER BY day DESC
                """,
                params,
            ).fetchall()
        finally:
            conn.close()

        days: list[dict[str, Any]] = []
        for row in rows:
            reqs = int(row["requests"] or 0)
            ok_reqs = int(row["ok_requests"] or 0)
            input_tokens = int(row["input_tokens"] or 0)
            cache_read = int(row["cache_read_tokens"] or 0)
            days.append(
                {
                    "day": str(row["day"]),
                    "requests": reqs,
                    "ok_requests": ok_reqs,
                    "blocked_requests": int(
                        row["blocked_requests"] or 0
                    ),
                    "success_rate": round(
                        (ok_reqs / reqs * 100.0) if reqs else 0.0, 2
                    ),
                    "input_tokens": input_tokens,
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": int(
                        row["cache_write_tokens"] or 0
                    ),
                    "cache_hit_rate": round(
                        (cache_read / input_tokens * 100.0)
                        if input_tokens
                        else 0.0,
                        2,
                    ),
                    "output_tokens": int(row["output_tokens"] or 0),
                    "reasoning_tokens": int(
                        row["reasoning_tokens"] or 0
                    ),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "cost": round_cost(row["cost"]),
                    "avg_duration_ms": int(
                        round(float(row["avg_duration_ms"] or 0))
                    ),
                    "avg_ttft_ms": int(
                        round(float(row["avg_ttft_ms"] or 0))
                    ),
                }
            )

        return {
            "enabled": True,
            "range": resolved_key,
            "from": from_day,
            "to": to_day,
            "currency": self.pricing.currency,
            "days": days,
        }

    def query_storage(self) -> dict[str, Any]:
        if not self.enabled:
            return {
                "enabled": False,
                "retention_days": self.retention_days,
                "rows": 0,
                "db_bytes": 0,
                "wal_bytes": 0,
                "total_bytes": 0,
                "records_enabled": self.record_content,
                "records_retention_days": self.content_retention_days,
                "records_rows": 0,
                "records_bytes": 0,
                "records_max_bytes": self.content_max_bytes,
                "records_max_rows": self.content_max_rows,
            }

        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT COUNT(*) AS rows,
                       MIN(day) AS oldest_day,
                       MAX(day) AS newest_day
                FROM usage_events
                """
            ).fetchone()
            auto_vacuum = int(
                conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0
            )
            free_pages = int(
                conn.execute("PRAGMA freelist_count").fetchone()[0] or 0
            )
            record_row = conn.execute(
                """
                SELECT COUNT(*) AS rows,
                       COALESCE(SUM(
                           COALESCE(LENGTH(request_body), 0) +
                           COALESCE(LENGTH(upstream_request_body), 0) +
                           COALESCE(LENGTH(upstream_response_body), 0) +
                           COALESCE(LENGTH(response_body), 0)
                       ), 0) AS bytes
                FROM request_records
                """
            ).fetchone()
        finally:
            conn.close()

        db_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        wal_path = Path(f"{self.db_path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
        now_dt = datetime.datetime.fromtimestamp(time.time()).astimezone()
        retention_start = (
            now_dt - datetime.timedelta(days=self.retention_days - 1)
        ).strftime("%Y-%m-%d")
        return {
            "enabled": True,
            "file": self.db_path.name,
            "retention_days": self.retention_days,
            "retention_start": retention_start,
            "rows": int(row["rows"] or 0),
            "oldest_day": row["oldest_day"],
            "newest_day": row["newest_day"],
            "db_bytes": int(db_bytes),
            "wal_bytes": int(wal_bytes),
            "total_bytes": int(db_bytes + wal_bytes),
            "incremental_auto_vacuum": auto_vacuum == 2,
            "free_pages": free_pages,
            "records_enabled": self.record_content,
            "records_retention_days": self.content_retention_days,
            "records_rows": int(record_row["rows"] or 0),
            "records_bytes": int(record_row["bytes"] or 0),
            "records_max_bytes": self.content_max_bytes,
            "records_max_rows": self.content_max_rows,
            "records_max_total_bytes": self.content_max_total_bytes,
        }

    def _build_buckets(
        self,
        range_key: str,
        granularity: str,
        resolved: tuple[str, str, str] | None = None,
        *,
        full_days: bool = False,
    ) -> list[str]:
        if resolved is None:
            resolved = self._resolve_range(range_key)
        key, from_day, to_day = resolved
        if granularity == "month":
            if key == "custom":
                cursor = datetime.date.fromisoformat(from_day).replace(
                    day=1
                )
                end_month = datetime.date.fromisoformat(to_day).replace(
                    day=1
                )
                months: list[str] = []
                while cursor <= end_month:
                    months.append(cursor.strftime("%Y-%m"))
                    cursor = (
                        cursor.replace(day=28) + datetime.timedelta(days=4)
                    ).replace(day=1)
                return months
            now_dt = datetime.datetime.fromtimestamp(
                time.time()
            ).astimezone()
            months: list[str] = []
            year, month = now_dt.year, now_dt.month
            count = 3
            for _ in range(count):
                months.append(f"{year:04d}-{month:02d}")
                month -= 1
                if month == 0:
                    month = 12
                    year -= 1
            months.reverse()
            return months

        step_minutes = _BUCKET_MINUTES.get(granularity, 1440)
        if step_minutes < 1440:
            cursor = datetime.datetime.fromisoformat(from_day)
            end_dt = datetime.datetime.fromisoformat(to_day).replace(
                hour=23, minute=59
            )
            if not full_days and granularity in ("hour", "6h"):
                end_dt = min(end_dt, datetime.datetime.fromtimestamp(time.time()))
            step = datetime.timedelta(minutes=step_minutes)
            buckets: list[str] = []
            while cursor <= end_dt:
                buckets.append(cursor.strftime("%Y-%m-%d %H:%M"))
                cursor += step
            return buckets

        start = datetime.date.fromisoformat(from_day)
        end = datetime.date.fromisoformat(to_day)
        days_count = (end - start).days + 1
        return [
            (start + datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(days_count)
        ]

    def query_timeseries(
        self,
        range_key: str = "30d",
        granularity: str = "day",
        metric: str = "tokens",
        group_by: str = "provider",
        provider: str = "",
        model: str = "",
        token_label: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> dict[str, Any]:
        gran = (
            "month"
            if granularity == "month"
            else "hour"
            if granularity == "hour"
            else "day"
        )
        bucket_expr = (
            "strftime('%Y-%m-%d %H:00', ts, 'unixepoch', 'localtime')"
            if gran == "hour"
            else gran
        )
        additive_metrics = {"tokens", "requests", "cost"}
        performance_metrics = {
            "duration",
            "ttft",
            "success_rate",
            "cache_hit_rate",
        }
        met = (
            metric
            if metric
            in additive_metrics | performance_metrics | {"token_breakdown"}
            else "tokens"
        )
        grp = "model" if group_by == "model" else "provider"

        resolved = self._resolve_range(range_key, start_date, end_date)
        resolved_key, from_day, to_day = resolved
        buckets = self._build_buckets(range_key, gran, resolved=resolved)
        if not self.enabled:
            return {
                "range": resolved_key,
                "from": from_day,
                "to": to_day,
                "granularity": gran,
                "metric": met,
                "group_by": grp,
                "currency": self.pricing.currency,
                "buckets": buckets,
                "series": [],
                "totals": [0 for _ in buckets],
            }

        if gran == "month" and resolved_key != "custom" and buckets:
            clauses = ["month >= ?"]
            params: list[Any] = [buckets[0]]
            if provider and provider != "all":
                clauses.append("provider = ?")
                params.append(provider)
            if model and model != "all":
                clauses.append("model = ?")
                params.append(model)
            if token_label and token_label != "all":
                clauses.append("token_label = ?")
                params.append(token_label)
            where = " AND ".join(clauses)
        else:
            where, params = self._range_clause(
                range_key,
                provider,
                model,
                token_label,
                resolved=resolved,
            )

        if met == "token_breakdown":
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"""
                    SELECT
                        {bucket_expr} AS bucket,
                        COALESCE(SUM(uncached_input_tokens), 0) AS uncached,
                        COALESCE(SUM(cache_read_tokens), 0)
                            + COALESCE(SUM(cache_write_tokens), 0) AS cached,
                        COALESCE(SUM(output_tokens), 0) AS output
                    FROM usage_events
                    WHERE {where}
                    GROUP BY {bucket_expr}
                    ORDER BY {bucket_expr} ASC
                    """,
                    params,
                ).fetchall()
            finally:
                conn.close()

            values_by_bucket = {
                str(row["bucket"]): {
                    "uncached": int(row["uncached"] or 0),
                    "cached": int(row["cached"] or 0),
                    "output": int(row["output"] or 0),
                }
                for row in rows
            }
            components = (
                ("未缓存输入", "uncached"),
                ("缓存命中", "cached"),
                ("输出", "output"),
            )
            series: list[dict[str, Any]] = []
            for label, key in components:
                vals = [
                    values_by_bucket.get(bucket, {}).get(key, 0)
                    for bucket in buckets
                ]
                series.append(
                    {
                        "name": label,
                        "total": sum(vals),
                        "values": vals,
                    }
                )
            totals = [
                sum(int(item["values"][index]) for item in series)
                for index in range(len(buckets))
            ]
            return {
                "range": resolved_key,
                "from": from_day,
                "to": to_day,
                "granularity": gran,
                "metric": met,
                "group_by": "component",
                "currency": self.pricing.currency,
                "buckets": buckets,
                "series": series,
                "totals": totals,
            }

        if met in performance_metrics:
            numerator_expr, denominator_expr = {
                "duration": (
                    "SUM(CASE WHEN status != 429 THEN COALESCE(duration_ms, 0) ELSE 0 END)",
                    "SUM(CASE WHEN status != 429 THEN 1 ELSE 0 END)",
                ),
                "ttft": (
                    "SUM(CASE WHEN ttft_ms > 0 THEN ttft_ms ELSE 0 END)",
                    "SUM(CASE WHEN ttft_ms > 0 THEN 1 ELSE 0 END)",
                ),
                "success_rate": ("SUM(ok)", "COUNT(*)"),
                "cache_hit_rate": (
                    "SUM(cache_read_tokens)",
                    "SUM(input_tokens)",
                ),
            }[met]
            scale = 100.0 if met.endswith("_rate") else 1.0

            def ratio_value(numerator: float, denominator: float) -> Any:
                if denominator <= 0:
                    return None
                value = numerator / denominator * scale
                if scale == 100.0:
                    return round(value, 2)
                return int(round(value))

            conn = self._connect()
            try:
                rows = conn.execute(
                    f"""
                    SELECT
                        {bucket_expr} AS bucket,
                        {grp} AS grp,
                        COALESCE({numerator_expr}, 0) AS numerator,
                        COALESCE({denominator_expr}, 0) AS denominator
                    FROM usage_events
                    WHERE {where}
                    GROUP BY {bucket_expr}, {grp}
                    ORDER BY {bucket_expr} ASC
                    """,
                    params,
                ).fetchall()
            finally:
                conn.close()

            by_group: dict[str, dict[str, tuple[float, float]]] = {}
            group_totals: dict[str, tuple[float, float]] = {}
            bucket_totals: dict[str, tuple[float, float]] = {}
            for row in rows:
                bucket = str(row["bucket"])
                group = str(row["grp"])
                numerator = float(row["numerator"] or 0.0)
                denominator = float(row["denominator"] or 0.0)
                by_group.setdefault(group, {})[bucket] = (
                    numerator,
                    denominator,
                )
                old_num, old_den = group_totals.get(group, (0.0, 0.0))
                group_totals[group] = (
                    old_num + numerator,
                    old_den + denominator,
                )
                old_num, old_den = bucket_totals.get(
                    bucket, (0.0, 0.0)
                )
                bucket_totals[bucket] = (
                    old_num + numerator,
                    old_den + denominator,
                )

            ordered_groups = sorted(
                group_totals,
                key=lambda group: (
                    ratio_value(*group_totals[group])
                    if group_totals[group][1] > 0
                    else -1
                ),
                reverse=True,
            )
            max_groups = 6
            kept = ordered_groups[:max_groups]
            overflow = ordered_groups[max_groups:]

            series = []
            for group in kept:
                values = [
                    (
                        ratio_value(*by_group[group][bucket])
                        if bucket in by_group.get(group, {})
                        else None
                    )
                    for bucket in buckets
                ]
                series.append(
                    {
                        "name": group,
                        "total": ratio_value(*group_totals[group]),
                        "values": values,
                    }
                )
            if overflow:
                other_values: list[Any] = []
                for bucket in buckets:
                    numerator = 0.0
                    denominator = 0.0
                    for group in overflow:
                        num, den = by_group.get(group, {}).get(
                            bucket, (0.0, 0.0)
                        )
                        numerator += num
                        denominator += den
                    other_values.append(
                        ratio_value(numerator, denominator)
                    )
                other_num = sum(group_totals[group][0] for group in overflow)
                other_den = sum(group_totals[group][1] for group in overflow)
                series.append(
                    {
                        "name": "other",
                        "total": ratio_value(other_num, other_den),
                        "values": other_values,
                    }
                )

            totals = [
                ratio_value(*bucket_totals.get(bucket, (0.0, 0.0)))
                for bucket in buckets
            ]
            overall_num = sum(num for num, _ in group_totals.values())
            overall_den = sum(den for _, den in group_totals.values())
            return {
                "range": resolved_key,
                "from": from_day,
                "to": to_day,
                "granularity": gran,
                "metric": met,
                "group_by": grp,
                "currency": self.pricing.currency,
                "overall": ratio_value(overall_num, overall_den),
                "buckets": buckets,
                "series": series,
                "totals": totals,
            }

        value_expr = {
            "tokens": "COALESCE(SUM(total_tokens), 0)",
            "requests": "COUNT(*)",
            "cost": "COALESCE(SUM(cost), 0.0)",
        }[met]

        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT {bucket_expr} AS bucket, {grp} AS grp, {value_expr} AS val
                FROM usage_events
                WHERE {where}
                GROUP BY {bucket_expr}, {grp}
                ORDER BY {bucket_expr} ASC
                """,
                params,
            ).fetchall()
        finally:
            conn.close()

        bucket_set = set(buckets)
        for row in rows:
            b = str(row["bucket"])
            if b not in bucket_set:
                buckets.append(b)
                bucket_set.add(b)
        buckets.sort()

        totals_by_group: dict[str, float] = {}
        matrix: dict[str, dict[str, float]] = {}
        bucket_totals_raw: dict[str, float] = {}
        for row in rows:
            b = str(row["bucket"])
            g = str(row["grp"])
            v = float(row["val"] or 0.0)
            totals_by_group[g] = totals_by_group.get(g, 0.0) + v
            matrix.setdefault(g, {})[b] = v
            bucket_totals_raw[b] = bucket_totals_raw.get(b, 0.0) + v

        ordered_groups = sorted(
            totals_by_group.keys(), key=lambda g: -totals_by_group[g]
        )
        max_groups = 6
        kept = ordered_groups[:max_groups]
        overflow = ordered_groups[max_groups:]

        series: list[dict[str, Any]] = []
        for grp_name in kept:
            vals: list[float | int] = []
            for b in buckets:
                raw_v = matrix.get(grp_name, {}).get(b, 0.0)
                vals.append(
                    round_cost(raw_v) if met == "cost" else int(raw_v)
                )
            total_val = totals_by_group[grp_name]
            series.append(
                {
                    "name": grp_name,
                    "total": (
                        round_cost(total_val)
                        if met == "cost"
                        else int(total_val)
                    ),
                    "values": vals,
                }
            )

        if overflow:
            other_vals: list[float | int] = []
            other_total = 0.0
            for b in buckets:
                s = sum(matrix.get(g, {}).get(b, 0.0) for g in overflow)
                other_total += s
                other_vals.append(
                    round_cost(s) if met == "cost" else int(s)
                )
            series.append(
                {
                    "name": "other",
                    "total": (
                        round_cost(other_total)
                        if met == "cost"
                        else int(other_total)
                    ),
                    "values": other_vals,
                }
            )

        bucket_totals: list[float | int] = [
            (
                round_cost(bucket_totals_raw.get(bucket, 0.0))
                if met == "cost"
                else int(bucket_totals_raw.get(bucket, 0.0))
            )
            for bucket in buckets
        ]

        return {
            "range": resolved_key,
            "from": from_day,
            "to": to_day,
            "granularity": gran,
            "metric": met,
            "group_by": grp,
            "currency": self.pricing.currency,
            "buckets": buckets,
            "series": series,
            "totals": bucket_totals,
        }

    def query_upstream_errors(
        self,
        range_key: str = "30d",
        granularity: str = "day",
        provider: str = "",
        model: str = "",
        token_label: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> dict[str, Any]:
        resolved = self._resolve_range(range_key, start_date, end_date)
        resolved_key, from_day, to_day = resolved
        if granularity == "auto":
            start = datetime.date.fromisoformat(from_day)
            end = datetime.date.fromisoformat(to_day)
            span_minutes = ((end - start).days + 1) * 1440
            gran = min(
                _BUCKET_MINUTES,
                key=lambda key: abs(
                    span_minutes // _BUCKET_MINUTES[key] - _UPSTREAM_TARGET_BUCKETS
                ),
            )
        else:
            gran = granularity if granularity in _BUCKET_MINUTES else "day"
        minutes = _BUCKET_MINUTES[gran]
        buckets = self._build_buckets(
            range_key, gran, resolved=resolved, full_days=granularity == "auto"
        )
        timeline = {
            "range": resolved_key,
            "from": from_day,
            "to": to_day,
            "granularity": gran,
            "bucket_minutes": minutes,
            "as_of": datetime.datetime.fromtimestamp(time.time()).strftime(
                "%Y-%m-%d %H:%M"
            ),
            "buckets": buckets,
        }
        if not self.enabled:
            return {
                **timeline,
                "rows": [],
                "total_attempted": 0,
                "total_errors": 0,
                "error_rate": 0.0,
            }
        slot_expr = "0"
        if gran != "day":
            slot_expr = (
                "(strftime('%H', ts, 'unixepoch', 'localtime') * 60 + "
                f"strftime('%M', ts, 'unixepoch', 'localtime')) / {minutes}"
            )
        where, params = self._range_clause(
            range_key, provider, model, token_label, resolved=resolved
        )
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT
                    provider,
                    model,
                    day,
                    {slot_expr} AS slot,
                    COUNT(*) AS attempted,
                    SUM(CASE WHEN {_UPSTREAM_ERROR_SQL} THEN 1 ELSE 0 END) AS errors,
                    SUM(CASE WHEN error_type IN ('upstream_disconnect', 'upstream_error') THEN 1 ELSE 0 END) AS disconnect,
                    SUM(CASE WHEN error_type IN ('upstream_stream_failed', 'api_error') THEN 1 ELSE 0 END) AS stream_failed,
                    SUM(CASE WHEN error_type LIKE 'http_5%' THEN 1 ELSE 0 END) AS http_5xx,
                    SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END) AS rate_limited,
                    MAX(CASE WHEN {_UPSTREAM_ERROR_SQL} THEN ts END) AS last_error_ts
                FROM usage_events
                WHERE {where} AND {_UPSTREAM_ATTEMPT_SQL}
                GROUP BY provider, model, day, slot
                ORDER BY day, slot
                """,
                params,
            ).fetchall()
        finally:
            conn.close()

        bucket_set = set(buckets)
        by_pair: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            bucket = str(row["day"])
            if gran != "day":
                hour, minute = divmod(int(row["slot"]) * minutes, 60)
                bucket += f" {hour:02d}:{minute:02d}"
            if bucket not in bucket_set:
                buckets.append(bucket)
                bucket_set.add(bucket)
            key = (str(row["provider"]), str(row["model"]))
            entry = by_pair.setdefault(
                key,
                {
                    "attempted": 0,
                    "errors": 0,
                    "categories": {
                        "disconnect": 0,
                        "stream_failed": 0,
                        "http_5xx": 0,
                        "rate_limited": 0,
                        "other": 0,
                    },
                    "last_error_ts": None,
                    "buckets": {},
                },
            )
            attempted = int(row["attempted"] or 0)
            errors = int(row["errors"] or 0)
            categories = {
                "disconnect": int(row["disconnect"] or 0),
                "stream_failed": int(row["stream_failed"] or 0),
                "http_5xx": int(row["http_5xx"] or 0),
                "rate_limited": int(row["rate_limited"] or 0),
            }
            categories["other"] = max(
                0, errors - sum(categories.values())
            )
            entry["attempted"] += attempted
            entry["errors"] += errors
            for name, value in categories.items():
                entry["categories"][name] += value
            last_error_ts = row["last_error_ts"]
            if last_error_ts is not None and (
                entry["last_error_ts"] is None
                or float(last_error_ts) > entry["last_error_ts"]
            ):
                entry["last_error_ts"] = float(last_error_ts)
            entry["buckets"][bucket] = {
                "attempted": attempted,
                "errors": errors,
                "categories": categories,
            }
        buckets.sort()

        pairs: list[dict[str, Any]] = []
        total_attempted = 0
        total_errors = 0
        for (pair_provider, pair_model), entry in by_pair.items():
            attempted = entry["attempted"]
            errors = entry["errors"]
            total_attempted += attempted
            total_errors += errors
            rates: list[float | None] = []
            attempts: list[int] = []
            counts: list[int] = []
            bucket_categories: list[dict[str, int]] = []
            for bucket in buckets:
                bucket_data = entry["buckets"].get(bucket) or {}
                bucket_attempted = int(bucket_data.get("attempted", 0))
                bucket_errors = int(bucket_data.get("errors", 0))
                bucket_categories.append(
                    bucket_data.get("categories")
                    or {
                        "disconnect": 0,
                        "stream_failed": 0,
                        "http_5xx": 0,
                        "rate_limited": 0,
                        "other": 0,
                    }
                )
                attempts.append(bucket_attempted)
                counts.append(bucket_errors)
                rates.append(
                    round(bucket_errors / bucket_attempted * 100.0, 2)
                    if bucket_attempted
                    else None
                )
            pairs.append(
                {
                    "provider": pair_provider,
                    "model": pair_model,
                    "attempted": attempted,
                    "errors": errors,
                    "error_rate": round(
                        (errors / attempted * 100.0) if attempted else 0.0,
                        2,
                    ),
                    "categories": entry["categories"],
                    "last_error_ts": entry["last_error_ts"],
                    "rates": rates,
                    "attempts": attempts,
                    "counts": counts,
                    "bucket_categories": bucket_categories,
                }
            )
        pairs.sort(
            key=lambda item: (-item["errors"], -item["error_rate"])
        )
        return {
            **timeline,
            "rows": pairs,
            "total_attempted": total_attempted,
            "total_errors": total_errors,
            "error_rate": round(
                (total_errors / total_attempted * 100.0)
                if total_attempted
                else 0.0,
                2,
            ),
        }

    def query_recent(
        self,
        limit: int = 50,
        provider: str = "",
        model: str = "",
        token_label: str = "",
        range_key: str = "",
        start_date: str = "",
        end_date: str = "",
        offset: int = 0,
        result: str = "",
        request_id: str = "",
    ) -> dict[str, Any]:
        capped = min(max(1, int(limit or 50)), 200)
        offset = max(0, int(offset or 0))
        if not self.enabled:
            return {
                "currency": self.pricing.currency,
                "events": [],
                "total": 0,
                "limit": capped,
                "offset": offset,
                "has_more": False,
            }
        self.flush(timeout=1.0)
        clauses: list[str] = ["1 = 1"]
        params: list[Any] = []
        if range_key or (start_date and end_date):
            where, range_params = self._range_clause(
                range_key or "30d",
                start_date=start_date,
                end_date=end_date,
            )
            clauses.append(where)
            params.extend(range_params)
        if provider and provider != "all":
            clauses.append("provider = ?")
            params.append(provider)
        if model and model != "all":
            clauses.append("model = ?")
            params.append(model)
        if token_label and token_label != "all":
            clauses.append("token_label = ?")
            params.append(token_label)
        if result == "ok":
            clauses.append("ok = 1")
        elif result in ("error", "failed", "fail"):
            clauses.append("ok = 0")
        request_id = request_id.strip()
        if request_id and request_id != "all":
            clauses.append("request_id = ?")
            params.append(request_id)
        conn = self._connect()
        try:
            total_row = conn.execute(
                f"""
                SELECT COUNT(*)
                FROM usage_events
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchone()
            total = int(total_row[0]) if total_row is not None else 0
            rows = conn.execute(
                f"""
                SELECT
                    id, request_id, ts, day, month, provider, model, upstream_model,
                    route, upstream_protocol, adapter, client, token_label,
                    status, ok, outcome, usage_reported, error_type,
                    reasoning_effort, duration_ms, ttft_ms,
                    input_tokens, cache_read_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens,
                    cost, currency, quota_status, quota_rule,
                    EXISTS(
                        SELECT 1 FROM request_records
                        WHERE request_records.event_id = usage_events.id
                    ) AS has_record
                FROM usage_events
                WHERE {' AND '.join(clauses)}
                ORDER BY ts DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, capped, offset],
            ).fetchall()
        finally:
            conn.close()
        return {
            "currency": self.pricing.currency,
            "events": [dict(row) for row in rows],
            "total": total,
            "limit": capped,
            "offset": offset,
            "has_more": offset + len(rows) < total,
        }

    def query_request_detail(
        self,
        event_id: int = 0,
        request_id: str = "",
    ) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        self.flush(timeout=1.0)
        conn = self._connect()
        try:
            if event_id > 0:
                event_row = conn.execute(
                    """
                    SELECT id, request_id, ts, day, month, provider, model,
                           upstream_model, route, upstream_protocol, adapter,
                           client, token_label, status, ok, outcome,
                           usage_reported, error_type, reasoning_effort,
                           duration_ms, ttft_ms, input_tokens,
                           uncached_input_tokens, cache_read_tokens,
                           cache_write_tokens, output_tokens,
                           reasoning_tokens, total_tokens, cost, currency,
                           quota_status, quota_rule
                    FROM usage_events WHERE id = ?
                    """,
                    (int(event_id),),
                ).fetchone()
            elif request_id.strip():
                event_row = conn.execute(
                    """
                    SELECT id, request_id, ts, day, month, provider, model,
                           upstream_model, route, upstream_protocol, adapter,
                           client, token_label, status, ok, outcome,
                           usage_reported, error_type, reasoning_effort,
                           duration_ms, ttft_ms, input_tokens,
                           uncached_input_tokens, cache_read_tokens,
                           cache_write_tokens, output_tokens,
                           reasoning_tokens, total_tokens, cost, currency,
                           quota_status, quota_rule
                    FROM usage_events
                    WHERE request_id = ?
                    ORDER BY ts DESC, id DESC
                    LIMIT 1
                    """,
                    (request_id.strip(),),
                ).fetchone()
            else:
                return None
            if event_row is None:
                return None
            record_row = conn.execute(
                """
                SELECT request_body, request_size, request_truncated,
                       upstream_request_body, upstream_request_size,
                       upstream_request_truncated,
                       upstream_response_body, upstream_response_size,
                       upstream_response_truncated,
                       response_body, response_size, response_truncated,
                       encoding
                FROM request_records WHERE event_id = ?
                """,
                (int(event_row["id"]),),
            ).fetchone()
        finally:
            conn.close()

        event = dict(event_row)
        if record_row is None:
            record = {
                "available": False,
                "request_body": "",
                "request_size": 0,
                "request_truncated": False,
                "upstream_request_body": "",
                "upstream_request_size": 0,
                "upstream_request_truncated": False,
                "upstream_response_body": "",
                "upstream_response_size": 0,
                "upstream_response_truncated": False,
                "response_body": "",
                "response_size": 0,
                "response_truncated": False,
                "encoding": "",
            }
        else:
            encoding = str(record_row["encoding"] or "zlib")
            record = {
                "available": True,
                "request_body": decode_payload(
                    record_row["request_body"], encoding
                ),
                "request_size": int(record_row["request_size"] or 0),
                "request_truncated": bool(record_row["request_truncated"]),
                "upstream_request_body": decode_payload(
                    record_row["upstream_request_body"], encoding
                ),
                "upstream_request_size": int(
                    record_row["upstream_request_size"] or 0
                ),
                "upstream_request_truncated": bool(
                    record_row["upstream_request_truncated"]
                ),
                "upstream_response_body": decode_payload(
                    record_row["upstream_response_body"], encoding
                ),
                "upstream_response_size": int(
                    record_row["upstream_response_size"] or 0
                ),
                "upstream_response_truncated": bool(
                    record_row["upstream_response_truncated"]
                ),
                "response_body": decode_payload(
                    record_row["response_body"], encoding
                ),
                "response_size": int(record_row["response_size"] or 0),
                "response_truncated": bool(record_row["response_truncated"]),
                "encoding": encoding,
            }
        return {
            "event": event,
            "record": record,
            "records_enabled": self.record_content,
        }

    def query_quotas(self) -> dict[str, Any]:
        if self.enabled:
            self.flush(timeout=1.0)
            current_day, current_month = local_day_month()
            day_snapshot, month_snapshot = self._load_counters(
                current_day, current_month
            )
        else:
            self._ensure_counter_window()
            with self._counter_lock:
                day_snapshot = dict(self._day_counts)
                month_snapshot = dict(self._month_counts)
                current_day = self._current_day
                current_month = self._current_month
        month_total = _BucketCounter()
        for counter in month_snapshot.values():
            month_total.add(counter.requests, counter.tokens, counter.cost)
        current_date = (
            self._parse_day(current_day)
            or datetime.datetime.fromtimestamp(time.time())
            .astimezone()
            .date()
        )
        days_in_month = calendar.monthrange(
            current_date.year, current_date.month
        )[1]
        elapsed_days = max(1, min(current_date.day, days_in_month))
        days_remaining = max(0, days_in_month - elapsed_days)
        projected_tokens = int(
            round(month_total.tokens / elapsed_days * days_in_month)
        )
        projected_cost = round_cost(
            month_total.cost / elapsed_days * days_in_month
        )
        month_stats: dict[str, Any] = {
            "requests": month_total.requests,
            "ok_requests": 0,
            "success_rate": 0.0,
            "input_tokens": 0,
            "uncached_input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "cache_hit_rate": 0.0,
            "avg_duration_ms": 0,
            "avg_ttft_ms": 0,
            "active_days": 0,
        }
        if self.enabled:
            conn = self._connect()
            try:
                stats_row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS requests,
                        COALESCE(SUM(ok), 0) AS ok_requests,
                        COALESCE(SUM(input_tokens), 0) AS input_tokens,
                        COALESCE(SUM(uncached_input_tokens), 0)
                            AS uncached_input_tokens,
                        COALESCE(SUM(cache_read_tokens), 0)
                            AS cache_read_tokens,
                        COALESCE(SUM(cache_write_tokens), 0)
                            AS cache_write_tokens,
                        COALESCE(SUM(output_tokens), 0) AS output_tokens,
                        COALESCE(
                            AVG(CASE WHEN status != 429 THEN duration_ms END),
                            0
                        ) AS avg_duration_ms,
                        COALESCE(
                            AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END),
                            0
                        ) AS avg_ttft_ms,
                        COUNT(DISTINCT day) AS active_days
                    FROM usage_events
                    WHERE month = ? AND status != 429
                    """,
                    (current_month,),
                ).fetchone()
            finally:
                conn.close()
            reqs = int(stats_row["requests"] or 0)
            ok_reqs = int(stats_row["ok_requests"] or 0)
            input_tokens = int(stats_row["input_tokens"] or 0)
            cache_read = int(stats_row["cache_read_tokens"] or 0)
            month_stats.update(
                {
                    "requests": reqs,
                    "ok_requests": ok_reqs,
                    "success_rate": (
                        round(ok_reqs / reqs * 100.0, 2) if reqs else 0.0
                    ),
                    "input_tokens": input_tokens,
                    "uncached_input_tokens": int(
                        stats_row["uncached_input_tokens"] or 0
                    ),
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": int(
                        stats_row["cache_write_tokens"] or 0
                    ),
                    "output_tokens": int(
                        stats_row["output_tokens"] or 0
                    ),
                    "cache_hit_rate": (
                        round(cache_read / input_tokens * 100.0, 2)
                        if input_tokens
                        else 0.0
                    ),
                    "avg_duration_ms": int(
                        round(float(stats_row["avg_duration_ms"] or 0))
                    ),
                    "avg_ttft_ms": int(
                        round(float(stats_row["avg_ttft_ms"] or 0))
                    ),
                    "active_days": int(stats_row["active_days"] or 0),
                }
            )

        def build_period_view(
            limit: PeriodLimit,
            usage: _BucketCounter,
            warn_ratio: float,
            action: str,
        ) -> list[dict[str, Any]]:
            metrics_out: list[dict[str, Any]] = []
            for metric_name, used, limit_val in (
                ("tokens", usage.tokens, limit.tokens),
                ("requests", usage.requests, limit.requests),
                ("cost", round_cost(usage.cost), limit.cost),
            ):
                if limit_val is None or limit_val <= 0:
                    continue
                ratio = float(used) / float(limit_val)
                if ratio >= 1.0:
                    status = "blocked" if action == "block" else "exceeded"
                elif ratio >= warn_ratio:
                    status = "warning"
                else:
                    status = "ok"
                metrics_out.append(
                    {
                        "metric": metric_name,
                        "used": used,
                        "limit": limit_val,
                        "ratio": round(ratio, 4),
                        "pct": round(ratio * 100.0, 1),
                        "status": status,
                    }
                )
            return metrics_out

        rules_out: list[dict[str, Any]] = []
        active_alerts: list[dict[str, Any]] = []

        for rule in self.quota_rules:
            day_rule_usage = self._sum_for_rule(rule, day_snapshot)
            month_rule_usage = self._sum_for_rule(rule, month_snapshot)
            status, alerts = self._evaluate_rule_metrics(
                rule, day_rule_usage, month_rule_usage
            )
            active_alerts.extend(alerts)
            rules_out.append(
                {
                    "id": rule.id,
                    "label": rule.label or f"{rule.scope}: {rule.target}",
                    "scope": rule.scope,
                    "target": rule.target,
                    "action": rule.action,
                    "warn_ratio": rule.warn_ratio,
                    "status": status,
                    "daily": build_period_view(
                        rule.daily,
                        day_rule_usage,
                        rule.warn_ratio,
                        rule.action,
                    ),
                    "monthly": build_period_view(
                        rule.monthly,
                        month_rule_usage,
                        rule.warn_ratio,
                        rule.action,
                    ),
                }
            )

        return {
            "day": current_day,
            "month": current_month,
            "currency": self.pricing.currency,
            "month_usage": {
                "requests": month_total.requests,
                "tokens": month_total.tokens,
                "cost": round_cost(month_total.cost),
            },
            "month_forecast": {
                "elapsed_days": elapsed_days,
                "days_in_month": days_in_month,
                "days_remaining": days_remaining,
                "projected_tokens": projected_tokens,
                "projected_cost": projected_cost,
            },
            "month_stats": month_stats,
            "rules": rules_out,
            "alerts": active_alerts,
        }
