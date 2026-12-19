from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..routing import matches_model_pattern


@dataclass
class PeriodLimit:
    tokens: int | None = None
    requests: int | None = None
    cost: float | None = None

    def is_configured(self) -> bool:
        return any(
            value is not None and value > 0
            for value in (self.tokens, self.requests, self.cost)
        )


@dataclass
class QuotaRule:
    id: str
    scope: str  # "global" | "provider" | "model"
    target: str  # "*" | provider_id | model pattern
    action: str = "warn"  # "warn" | "block"
    warn_ratio: float = 0.8
    daily: PeriodLimit = field(default_factory=PeriodLimit)
    monthly: PeriodLimit = field(default_factory=PeriodLimit)
    label: str = ""

    def matches(
        self, provider: str, canonical_model: str, bare_model: str = ""
    ) -> bool:
        if self.scope == "global":
            return True
        if self.scope == "provider":
            return self.target == "*" or provider == self.target
        if self.scope == "model":
            return matches_model_pattern(
                self.target, canonical_model, bare_model
            )
        return False


def _parse_period_limit(raw: Any) -> PeriodLimit:
    if not isinstance(raw, dict):
        return PeriodLimit()
    tokens = None
    requests = None
    cost = None
    if raw.get("tokens") is not None:
        try:
            val = int(raw["tokens"])
            if val > 0:
                tokens = val
        except (TypeError, ValueError):
            pass
    if raw.get("requests") is not None:
        try:
            val = int(raw["requests"])
            if val > 0:
                requests = val
        except (TypeError, ValueError):
            pass
    if raw.get("cost") is not None:
        try:
            val = float(raw["cost"])
            if val > 0:
                cost = val
        except (TypeError, ValueError):
            pass
    return PeriodLimit(tokens=tokens, requests=requests, cost=cost)


def parse_quota_rules(raw_limits: Any) -> tuple[float, list[QuotaRule]]:
    if not isinstance(raw_limits, dict):
        return 0.8, []
    try:
        default_warn_ratio = float(raw_limits.get("warn_ratio", 0.8))
    except (TypeError, ValueError):
        default_warn_ratio = 0.8
    default_warn_ratio = min(max(default_warn_ratio, 0.1), 1.0)

    rules: list[QuotaRule] = []
    for index, item in enumerate(raw_limits.get("rules") or [], start=1):
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        scope = str(item.get("scope") or "global").strip().lower()
        if scope not in ("global", "provider", "model"):
            continue
        target = str(item.get("target") or "*").strip() or "*"
        action = str(item.get("action") or "warn").strip().lower()
        if action not in ("warn", "block"):
            action = "warn"
        try:
            warn_ratio = float(item.get("warn_ratio", default_warn_ratio))
        except (TypeError, ValueError):
            warn_ratio = default_warn_ratio
        warn_ratio = min(max(warn_ratio, 0.1), 1.0)

        daily = _parse_period_limit(item.get("daily"))
        monthly = _parse_period_limit(item.get("monthly"))
        if not daily.is_configured() and not monthly.is_configured():
            continue
        rule_id = str(item.get("id") or f"{scope}-{target}-{index}").strip()
        label = str(item.get("label") or "").strip()
        rules.append(
            QuotaRule(
                id=rule_id,
                scope=scope,
                target=target,
                action=action,
                warn_ratio=warn_ratio,
                daily=daily,
                monthly=monthly,
                label=label,
            )
        )
    return default_warn_ratio, rules


@dataclass
class _BucketCounter:
    requests: int = 0
    tokens: int = 0
    cost: float = 0.0

    def add(self, requests: int, tokens: int, cost: float) -> None:
        self.requests += requests
        self.tokens += tokens
        self.cost += cost


@dataclass
class QuotaEvaluation:
    blocked: bool
    status: str  # "ok" | "warning" | "exceeded" | "blocked"
    blocking_alerts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def primary_rule_id(self) -> str:
        items = self.blocking_alerts or self.warnings
        return str(items[0].get("rule_id") or "") if items else ""

    def summary_message(self) -> str:
        items = self.blocking_alerts or self.warnings
        if not items:
            return ""
        parts: list[str] = []
        for item in items[:3]:
            period_label = (
                "daily" if item["period"] == "daily" else "monthly"
            )
            parts.append(
                f"{item['rule_id']}({item['scope']}:{item['target']} "
                f"{period_label} {item['metric']} {item['used']}/{item['limit']} "
                f"{item['pct']:.0f}%)"
            )
        return "; ".join(parts)
