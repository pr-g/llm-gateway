"""Statistics API query dispatch."""

from __future__ import annotations

from typing import Any, Callable

from ..stats import StatsStore


def query_stats_api(
    stats: StatsStore,
    route: str,
    query: Callable[[str, str], str],
) -> dict[str, Any] | None:
    common_filters = {
        "range_key": query("range", "30d"),
        "provider": query("provider"),
        "model": query("model"),
        "token_label": query("token_label"),
        "start_date": query("from"),
        "end_date": query("to"),
    }
    if route == "/api/stats/summary":
        return stats.query_summary(**common_filters)
    if route == "/api/stats/timeseries":
        return stats.query_timeseries(
            granularity=query("granularity", "day"),
            metric=query("metric", "tokens"),
            group_by=query("group_by", "provider"),
            **common_filters,
        )
    if route == "/api/stats/models":
        return stats.query_models(**common_filters)
    if route == "/api/stats/upstream-errors":
        return stats.query_upstream_errors(
            granularity=query("granularity", "day"),
            **common_filters,
        )
    if route == "/api/stats/daily":
        return stats.query_daily(**common_filters)
    if route == "/api/stats/recent":
        try:
            limit = int(query("limit", "50") or "50")
        except ValueError:
            limit = 50
        try:
            offset = int(query("offset", "0") or "0")
        except ValueError:
            offset = 0
        return stats.query_recent(
            limit=limit,
            offset=offset,
            provider=query("provider"),
            model=query("model"),
            token_label=query("token_label"),
            range_key=query("range"),
            start_date=query("from"),
            end_date=query("to"),
            result=query("result"),
            request_id=query("request_id"),
        )
    if route == "/api/stats/request":
        try:
            event_id = int(query("id", "0") or "0")
        except ValueError:
            event_id = 0
        detail = stats.query_request_detail(
            event_id=event_id,
            request_id=query("request_id"),
        )
        if detail is None:
            return {
                "event": None,
                "record": None,
                "records_enabled": bool(
                    getattr(stats, "enabled", False)
                    and getattr(stats, "record_content", False)
                ),
            }
        return detail
    if route == "/api/stats/quotas":
        return stats.query_quotas()
    if route == "/api/stats/storage":
        return stats.query_storage()
    return None
