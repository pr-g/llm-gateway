from __future__ import annotations

import datetime
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .model_sources import model_lookup_keys
from .routing import matches_model_pattern

LOG = logging.getLogger("llm-gateway.pricing")
COST_DECIMALS = 8


class UsageLike(Protocol):
    input_tokens: int
    uncached_input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int


def round_cost(value: Any) -> float:
    return round(float(value or 0.0), COST_DECIMALS)


def _parse_hhmm(value: Any) -> int | None:
    text = str(value or "").strip()
    if ":" not in text:
        return None
    parts = text.split(":", 1)
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    if hour == 24 and minute == 0:
        return 24 * 60
    return None


def _format_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_weekdays(value: Any) -> tuple[int, ...] | None:
    if not isinstance(value, (list, tuple, set)):
        return None
    weekdays: set[int] = set()
    for item in value:
        if isinstance(item, bool):
            continue
        try:
            day = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= day <= 6:
            weekdays.add(day)
    return tuple(sorted(weekdays))


def _parse_holiday_dates(value: Any) -> tuple[datetime.date, ...] | None:
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return None
    dates: set[datetime.date] = set()
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            dates.add(datetime.date.fromisoformat(text))
        except ValueError:
            LOG.warning("ignoring invalid holiday date %r", item)
    return tuple(sorted(dates))


@dataclass
class PriceTier:
    input_per_m: float = 0.0
    output_per_m: float = 0.0
    cache_read_per_m: float | None = None
    cache_write_per_m: float | None = None
    max_input_tokens: int | None = None


@dataclass(frozen=True)
class TokenFactors:
    input: float = 1.0
    output: float = 1.0
    cache_read: float = 1.0
    cache_write: float = 1.0


@dataclass(frozen=True)
class PricingRule:
    when: dict[str, Any]
    factor: TokenFactors = field(
        default_factory=lambda: TokenFactors()
    )
    prices: dict[str, float] | None = None


@dataclass
class ModelRate:
    input_per_m: float = 0.0
    output_per_m: float = 0.0
    cache_read_per_m: float | None = None
    cache_write_per_m: float | None = None
    currency: str = "CNY"
    tiers: list[PriceTier] = field(default_factory=list)
    rules: list[PricingRule] = field(default_factory=list)
    source: dict[str, Any] = field(
        default_factory=lambda: {"type": "local", "label": "本地配置"}
    )
    apply_adapter: bool = True


@dataclass(frozen=True)
class PeakWindow:
    start_min: int
    end_min: int
    multiplier: float = 1.0

    def matches(self, dt: datetime.datetime) -> bool:
        minute = dt.hour * 60 + dt.minute
        if self.start_min <= self.end_min:
            return self.start_min <= minute < self.end_min
        return minute >= self.start_min or minute < self.end_min

    def describe(self) -> dict[str, Any]:
        return {
            "start": _format_hhmm(self.start_min),
            "end": _format_hhmm(self.end_min),
            "multiplier": self.multiplier,
        }


class PricingAdapter:
    """Base billing policy adapter.

    Model entries own unit rates; adapters own provider-specific adjustments
    such as time-of-day pricing or future request-level fees.
    """

    type = "standard"
    label = "标准计价"

    def adjust_cost(
        self,
        raw_cost: float,
        metrics: UsageLike,
        ts: float | None,
    ) -> float:
        return raw_cost

    @property
    def peak_multiplier(self) -> float:
        return 1.0

    def describe(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "label": self.label,
            "summary": "",
            "peak_multiplier": self.peak_multiplier,
        }


class WeekdayPeakAdapter(PricingAdapter):
    type = "weekday_peak"
    label = "工作日峰谷"

    def __init__(
        self,
        raw_config: dict[str, Any] | None = None,
        *,
        default_tz: str = "Asia/Shanghai",
        default_weekdays: tuple[int, ...] = (0, 1, 2, 3, 4),
        default_windows: tuple[tuple[int, int, float], ...] = (),
        default_summary: str = "工作日峰时计价，周末空闲",
        default_holidays: tuple[str, ...] = (),
    ):
        cfg = raw_config if isinstance(raw_config, dict) else {}
        self.tz = str(cfg.get("tz") or default_tz).strip() or default_tz
        if "weekdays" in cfg:
            parsed_weekdays = _parse_weekdays(cfg.get("weekdays"))
            self.weekdays = (
                parsed_weekdays
                if parsed_weekdays is not None
                else default_weekdays
            )
        else:
            self.weekdays = default_weekdays

        parsed_holidays = _parse_holiday_dates(default_holidays) or ()
        raw_holidays = cfg.get("holidays", cfg.get("off_peak_dates"))
        if raw_holidays is not None:
            parsed_override = _parse_holiday_dates(raw_holidays)
            if parsed_override is not None:
                parsed_holidays = parsed_override
        extra_holidays = _parse_holiday_dates(
            cfg.get("extra_holidays", cfg.get("extra_off_peak_dates"))
        )
        if extra_holidays:
            parsed_holidays = tuple(
                sorted(set(parsed_holidays) | set(extra_holidays))
            )
        self.holidays = parsed_holidays

        raw_windows = cfg.get("windows")
        if raw_windows is None:
            raw_windows = cfg.get("time_windows")
        windows: list[PeakWindow] = []
        if isinstance(raw_windows, list):
            for raw_win in raw_windows:
                if not isinstance(raw_win, dict):
                    continue
                start_min = _parse_hhmm(raw_win.get("start"))
                end_min = _parse_hhmm(raw_win.get("end"))
                if start_min is None or end_min is None:
                    continue
                try:
                    multiplier = float(raw_win.get("multiplier", 1.0))
                except (TypeError, ValueError):
                    continue
                if multiplier < 0:
                    continue
                windows.append(
                    PeakWindow(
                        start_min=start_min,
                        end_min=end_min,
                        multiplier=multiplier,
                    )
                )
        elif raw_windows is None:
            windows = [
                PeakWindow(
                    start_min=start_min,
                    end_min=end_min,
                    multiplier=multiplier,
                )
                for start_min, end_min, multiplier in default_windows
            ]
        self.windows = tuple(windows)
        self._label = str(cfg.get("label") or self.label).strip() or self.label
        summary = default_summary
        if (
            self.holidays
            and summary == "工作日峰时计价，周末空闲"
        ):
            summary = "工作日峰时计价，周末及节假日空闲"
        self._summary = (
            str(
                cfg.get("summary")
                or (summary if self.windows else "")
            ).strip()
        )

    def multiplier_at(self, ts: float | None) -> float:
        check_ts = ts if ts is not None else time.time()
        try:
            dt = datetime.datetime.fromtimestamp(
                check_ts,
                tz=ZoneInfo(self.tz),
            )
        except Exception:
            dt = datetime.datetime.fromtimestamp(
                check_ts,
                tz=datetime.timezone.utc,
            )
        if dt.date() in self.holidays:
            return 1.0
        if self.weekdays is not None and dt.weekday() not in self.weekdays:
            return 1.0
        for window in self.windows:
            if window.matches(dt):
                return window.multiplier
        return 1.0

    def adjust_cost(
        self,
        raw_cost: float,
        metrics: UsageLike,
        ts: float | None,
    ) -> float:
        return raw_cost * self.multiplier_at(ts)

    @property
    def peak_multiplier(self) -> float:
        return max(
            (window.multiplier for window in self.windows),
            default=1.0,
        )

    def describe(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "label": self._label,
            "summary": self._summary,
            "peak_multiplier": self.peak_multiplier,
            "timezone": self.tz,
            "weekdays": (
                list(self.weekdays) if self.weekdays is not None else None
            ),
            "holiday_count": len(self.holidays),
            "windows": [window.describe() for window in self.windows],
        }


class DeepSeekWeekdayPeakAdapter(WeekdayPeakAdapter):
    type = "deepseek_weekday_peak"
    label = "DeepSeek 工作日峰谷"
    DEFAULT_WEEKDAYS = (0, 1, 2, 3, 4)
    DEFAULT_WINDOWS = (
        (9 * 60, 12 * 60, 2.0),
        (14 * 60, 18 * 60, 2.0),
    )
    DEFAULT_HOLIDAYS = (
        # 国务院办公厅 2025 年部分节假日安排
        "2025-01-01", "2025-01-28", "2025-01-29", "2025-01-30",
        "2025-01-31", "2025-02-01", "2025-02-02", "2025-02-03",
        "2025-02-04", "2025-04-04", "2025-04-05", "2025-04-06",
        "2025-05-01", "2025-05-02", "2025-05-03", "2025-05-04",
        "2025-05-05", "2025-05-31", "2025-06-01", "2025-06-02",
        "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-04",
        "2025-10-05", "2025-10-06", "2025-10-07", "2025-10-08",
        # 国务院办公厅 2026 年部分节假日安排
        "2026-01-01", "2026-01-02", "2026-01-03", "2026-02-15",
        "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
        "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
        "2026-04-04", "2026-04-05", "2026-04-06", "2026-05-01",
        "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
        "2026-06-19", "2026-06-20", "2026-06-21", "2026-09-25",
        "2026-09-26", "2026-09-27", "2026-10-01", "2026-10-02",
        "2026-10-03", "2026-10-04", "2026-10-05", "2026-10-06",
        "2026-10-07",
        # 国务院办公厅 2027 年部分节假日安排
        "2027-01-01", "2027-01-02", "2027-01-03", "2027-02-05",
        "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09",
        "2027-02-10", "2027-02-11", "2027-02-12", "2027-02-13",
        "2027-04-03", "2027-04-04", "2027-04-05", "2027-05-01",
        "2027-05-02", "2027-05-03", "2027-05-04", "2027-05-05",
        "2027-06-09", "2027-09-15", "2027-10-01", "2027-10-02",
        "2027-10-03", "2027-10-04", "2027-10-05", "2027-10-06",
        "2027-10-07",
    )

    def __init__(self, raw_config: dict[str, Any] | None = None):
        super().__init__(
            raw_config,
            default_tz="Asia/Shanghai",
            default_weekdays=self.DEFAULT_WEEKDAYS,
            default_windows=self.DEFAULT_WINDOWS,
            default_summary="工作日峰时 ×2，周末及法定节假日空闲",
            default_holidays=self.DEFAULT_HOLIDAYS,
        )


_UTC_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_CN_HOLIDAYS = frozenset(DeepSeekWeekdayPeakAdapter.DEFAULT_HOLIDAYS)
_CN_HOLIDAY_YEARS = frozenset(int(value[:4]) for value in _CN_HOLIDAYS)


def _non_negative_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _parse_token_factors(value: Any) -> TokenFactors | None:
    direct = _non_negative_number(value)
    if direct is not None:
        return TokenFactors(direct, direct, direct, direct)
    if not isinstance(value, dict):
        return None
    if "text" in value:
        return _parse_token_factors(value.get("text"))
    if "price" in value and not any(
        key in value for key in ("input", "output", "cache")
    ):
        return _parse_token_factors(value.get("price"))
    if not any(
        key in value
        for key in ("input", "output", "cache_read", "cache_write")
    ):
        return None

    input_value = value.get("input")
    output_value = value.get("output")
    cache_block: dict[str, Any] = {}
    if isinstance(input_value, dict):
        input_factor = _non_negative_number(input_value.get("price"))
        if isinstance(input_value.get("cache"), dict):
            cache_block = input_value["cache"]
    else:
        input_factor = _non_negative_number(input_value)
    if isinstance(output_value, dict):
        output_factor = _non_negative_number(output_value.get("price"))
    else:
        output_factor = _non_negative_number(output_value)
    cache_read_factor = _non_negative_number(cache_block.get("read"))
    cache_write_factor = _non_negative_number(cache_block.get("write"))
    if cache_read_factor is None:
        cache_read_factor = _non_negative_number(value.get("cache_read"))
    if cache_write_factor is None:
        cache_write_factor = _non_negative_number(value.get("cache_write"))
    if (
        input_factor is None
        and output_factor is None
        and cache_read_factor is None
        and cache_write_factor is None
    ):
        return None
    return TokenFactors(
        input=input_factor if input_factor is not None else 1.0,
        output=output_factor if output_factor is not None else 1.0,
        cache_read=(
            cache_read_factor if cache_read_factor is not None else 1.0
        ),
        cache_write=(
            cache_write_factor if cache_write_factor is not None else 1.0
        ),
    )


def _parse_pricing_rule(raw: Any) -> PricingRule | None:
    if not isinstance(raw, dict):
        return None
    when = raw.get("when")
    if not isinstance(when, dict):
        return None
    factor = _parse_token_factors(raw.get("factor"))
    raw_prices = raw.get("prices")
    prices: dict[str, float] | None = None
    if isinstance(raw_prices, dict):
        parsed_prices: dict[str, float] = {}
        for key in ("input", "output", "cache_read", "cache_write"):
            parsed = _non_negative_number(raw_prices.get(key))
            if parsed is not None:
                parsed_prices[key] = parsed
        if parsed_prices:
            prices = parsed_prices
    if factor is None and prices is None:
        return None
    return PricingRule(
        when=dict(when),
        factor=factor or TokenFactors(),
        prices=prices,
    )


def _tri_and(values: list[bool | None]) -> bool | None:
    if any(value is False for value in values):
        return False
    if any(value is None for value in values):
        return None
    return True


def _tri_or(values: list[bool | None]) -> bool | None:
    if any(value is True for value in values):
        return True
    if any(value is None for value in values):
        return None
    return False


def _condition_operator(value: Any) -> tuple[str, Any] | None:
    if not isinstance(value, dict) or len(value) != 1:
        return None
    operator, expected = next(iter(value.items()))
    if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
        return None
    return str(operator), expected


def _compare_values(actual: Any, operator: str, expected: Any) -> bool | None:
    if operator == "equals":
        return actual == expected
    if operator == "in":
        if not isinstance(expected, (list, tuple, set)):
            return None
        return actual in expected
    if isinstance(actual, (int, float)) and isinstance(
        expected, (int, float)
    ) and not isinstance(actual, bool) and not isinstance(expected, bool):
        left: Any = float(actual)
        right: Any = float(expected)
    elif isinstance(actual, str) and isinstance(expected, str):
        left = actual
        right = expected
    else:
        return None
    if operator == "gt":
        return left > right
    if operator == "gte":
        return left >= right
    if operator == "lt":
        return left < right
    if operator == "lte":
        return left <= right
    return None


def _normalize_day_values(expected: Any) -> list[str] | None:
    if isinstance(expected, str):
        expected = [expected]
    if not isinstance(expected, (list, tuple, set)):
        return None
    days: list[str] = []
    for item in expected:
        day = str(item or "").strip().lower()
        if day not in _UTC_DAY_NAMES:
            return None
        if day not in days:
            days.append(day)
    return days or None


_HHMM_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _condition_value_supported(key: str, raw: Any) -> bool:
    if key == "utc_days":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in"):
            return False
        return _normalize_day_values(expected) is not None
    if key == "utc_hours":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
            return False
        if operator in ("equals", "in"):
            values = (
                [expected]
                if isinstance(expected, str)
                else expected if isinstance(expected, list) else None
            )
        else:
            values = [expected] if isinstance(expected, str) else None
        return bool(values) and all(
            isinstance(item, str) and _HHMM_PATTERN.match(item)
            for item in values
        )
    if key == "date":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
            return False
        values = (
            [expected]
            if isinstance(expected, str)
            else expected if isinstance(expected, list) else None
        )
        if not values:
            return False
        try:
            for item in values:
                if not isinstance(item, str):
                    return False
                datetime.date.fromisoformat(item)
        except ValueError:
            return False
        return True
    if key == "holiday":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in"):
            return False
        values = (
            [expected]
            if isinstance(expected, str)
            else expected if isinstance(expected, list) else None
        )
        return bool(values) and all(
            str(item or "").strip().upper() == "CN" for item in values
        )
    if key == "context":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
            return False
        if operator == "in":
            return isinstance(expected, list) and all(
                _non_negative_number(item) is not None for item in expected
            )
        return _non_negative_number(expected) is not None
    if key == "weekdays_local":
        if not isinstance(raw, dict) or set(raw) - {"in", "timezone"}:
            return False
        raw_days = raw.get("in")
        if not isinstance(raw_days, list) or not raw_days:
            return False
        try:
            days = {int(item) for item in raw_days}
        except (TypeError, ValueError):
            return False
        if any(day < 0 or day > 6 for day in days):
            return False
        try:
            ZoneInfo(str(raw.get("timezone") or "UTC"))
        except Exception:
            return False
        return True
    return False


def _condition_is_supported(when: Any) -> bool:
    if not isinstance(when, dict):
        return False
    for key, value in when.items():
        if key == "all" or key == "any":
            if (
                not isinstance(value, list)
                or not value
                or not all(isinstance(item, dict) for item in value)
                or not all(_condition_is_supported(item) for item in value)
            ):
                return False
        elif key == "not":
            if not _condition_is_supported(value):
                return False
        elif not _condition_value_supported(key, value):
            return False
    return True


def _condition_is_time_based(when: Any) -> bool:
    if not isinstance(when, dict):
        return False
    for key, value in when.items():
        if key in (
            "utc_days",
            "utc_hours",
            "date",
            "holiday",
            "weekdays_local",
        ):
            return True
        if key in ("all", "any") and isinstance(value, list):
            if any(_condition_is_time_based(item) for item in value):
                return True
        elif key == "not" and _condition_is_time_based(value):
            return True
    return False


def _holiday_state(
    date_value: datetime.date, calendars: list[str]
) -> bool | None:
    normalized = [str(item or "").strip().upper() for item in calendars]
    if not normalized or any(item != "CN" for item in normalized):
        return None
    if date_value.year not in _CN_HOLIDAY_YEARS:
        return None
    return date_value.isoformat() in _CN_HOLIDAYS


def _evaluate_condition_value(
    key: str,
    raw: Any,
    dt_utc: datetime.datetime,
    metrics: UsageLike,
) -> bool | None:
    if key == "utc_days":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in"):
            return None
        days = _normalize_day_values(expected)
        if days is None:
            return None
        current = _UTC_DAY_NAMES[dt_utc.weekday()]
        return current in days if operator == "in" else current == days[0]
    if key == "utc_hours":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
            return None
        values = (
            [expected]
            if isinstance(expected, str)
            else expected if isinstance(expected, list) else None
        )
        if values is None or any(
            not isinstance(item, str)
            or not re.fullmatch(r"\d{2}:\d{2}", item)
            for item in values
        ):
            return None
        current = dt_utc.strftime("%H:%M")
        if operator == "equals":
            return current == values[0]
        if operator == "in":
            return current in values
        if not isinstance(expected, str):
            return None
        return _compare_values(current, operator, expected)
    if key == "date":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
            return None
        if isinstance(expected, list) and any(
            not isinstance(item, str) for item in expected
        ):
            return None
        if isinstance(expected, str) or isinstance(expected, list):
            return _compare_values(
                dt_utc.date().isoformat(), operator, expected
            )
        return None
    if key == "holiday":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator not in ("equals", "in"):
            return None
        calendars = (
            [expected] if isinstance(expected, str) else expected
        )
        if not isinstance(calendars, (list, tuple, set)):
            return None
        state = _holiday_state(dt_utc.date(), list(calendars))
        if state is None:
            return None
        return state if operator == "equals" else state
    if key == "context":
        operator, expected = _condition_operator(raw) or ("", None)
        if operator == "min_items":
            return None
        if operator not in ("equals", "in", "gt", "gte", "lt", "lte"):
            return None
        return _compare_values(
            int(getattr(metrics, "input_tokens", 0) or 0),
            operator,
            expected,
        )
    if key == "weekdays_local":
        if not isinstance(raw, dict):
            return None
        raw_days = raw.get("in")
        if not isinstance(raw_days, list):
            return None
        try:
            days = {int(item) for item in raw_days}
        except (TypeError, ValueError):
            return None
        if any(day < 0 or day > 6 for day in days):
            return None
        timezone_name = str(raw.get("timezone") or "UTC")
        try:
            local_dt = dt_utc.astimezone(ZoneInfo(timezone_name))
        except Exception:
            return None
        return local_dt.weekday() in days
    return None


def _evaluate_when(
    when: dict[str, Any],
    ts: float,
    metrics: UsageLike,
) -> bool | None:
    if not when:
        return True
    dt_utc = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    results: list[bool | None] = []
    for key, value in when.items():
        if key == "all":
            if not isinstance(value, list):
                return None
            results.append(
                _tri_and(
                    [
                        _evaluate_when(item, ts, metrics)
                        for item in value
                        if isinstance(item, dict)
                    ]
                )
                if all(isinstance(item, dict) for item in value)
                else None
            )
        elif key == "any":
            if not isinstance(value, list):
                return None
            results.append(
                _tri_or(
                    [
                        _evaluate_when(item, ts, metrics)
                        for item in value
                        if isinstance(item, dict)
                    ]
                )
                if all(isinstance(item, dict) for item in value)
                else None
            )
        elif key == "not":
            if not isinstance(value, dict):
                return None
            child = _evaluate_when(value, ts, metrics)
            results.append(None if child is None else not child)
        else:
            results.append(
                _evaluate_condition_value(key, value, dt_utc, metrics)
            )
    return _tri_and(results)


def _describe_hours(when: dict[str, Any]) -> list[tuple[str, str]]:
    ranges: list[tuple[str, str]] = []

    def add(pair: tuple[str, str]) -> None:
        if pair not in ranges:
            ranges.append(pair)

    def visit(node: dict[str, Any]) -> None:
        hours = node.get("utc_hours")
        if isinstance(hours, dict):
            start = hours.get("gte")
            end = hours.get("lt")
            if isinstance(start, str) and isinstance(end, str):
                add((start, end))
            elif isinstance(start, str):
                add((start, "24:00"))
            elif isinstance(end, str):
                add(("00:00", end))
            else:
                raw_values = hours.get("in", hours.get("equals"))
                if isinstance(raw_values, str):
                    raw_values = [raw_values]
                if isinstance(raw_values, list):
                    for item in raw_values:
                        value = str(item or "").strip()
                        if value:
                            add((value, value))
        all_children = node.get("all")
        if isinstance(all_children, list):
            starts: list[str] = []
            ends: list[str] = []
            remaining: list[dict[str, Any]] = []
            for child in all_children:
                if not isinstance(child, dict):
                    continue
                child_hours = child.get("utc_hours")
                if isinstance(child_hours, dict) and len(child_hours) == 1:
                    operator, value = next(iter(child_hours.items()))
                    if operator == "gte" and isinstance(value, str):
                        starts.append(value)
                        continue
                    if operator == "lt" and isinstance(value, str):
                        ends.append(value)
                        continue
                remaining.append(child)
            for index, start in enumerate(starts):
                end = ends[index] if index < len(ends) else "24:00"
                add((start, end))
            for index, end in enumerate(ends):
                if index >= len(starts):
                    add(("00:00", end))
            for child in remaining:
                visit(child)
        any_children = node.get("any")
        if isinstance(any_children, list):
            for child in any_children:
                if isinstance(child, dict):
                    visit(child)
        if isinstance(node.get("not"), dict):
            visit(node["not"])

    visit(when)
    return ranges


def _describe_days(when: dict[str, Any]) -> list[str]:
    days: list[str] = []
    for node in (when,):
        if not isinstance(node, dict):
            continue
        raw_days = node.get("utc_days")
        if isinstance(raw_days, dict):
            values = raw_days.get("in", raw_days.get("equals"))
            if isinstance(values, str):
                values = [values]
            if isinstance(values, list):
                for item in values:
                    day = str(item or "").strip().lower()
                    if day in _UTC_DAY_NAMES and day not in days:
                        days.append(day)
        local_days = node.get("weekdays_local")
        if isinstance(local_days, dict):
            raw_values = local_days.get("in")
            if isinstance(raw_values, list):
                for item in raw_values:
                    try:
                        day_index = int(item)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= day_index < len(_UTC_DAY_NAMES):
                        day = _UTC_DAY_NAMES[day_index]
                        if day not in days:
                            days.append(day)
        for key in ("all", "any"):
            children = node.get(key)
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        days.extend(
                            day for day in _describe_days(child) if day not in days
                        )
    return days


def _describe_timezones(when: dict[str, Any]) -> list[str]:
    zones: list[str] = []

    def visit(node: dict[str, Any]) -> None:
        local_days = node.get("weekdays_local")
        if isinstance(local_days, dict):
            zone = str(local_days.get("timezone") or "").strip()
            if zone and zone.upper() != "UTC" and zone not in zones:
                zones.append(zone)
        for key in ("all", "any"):
            children = node.get(key)
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        visit(child)
        if isinstance(node.get("not"), dict):
            visit(node["not"])

    visit(when)
    return zones


def describe_pricing_rules(
    rules: list[PricingRule], language: str = "zh"
) -> str:
    if not rules:
        return ""
    zh = str(language or "").lower().startswith("zh")
    day_names_zh = {
        "mon": "周一",
        "tue": "周二",
        "wed": "周三",
        "thu": "周四",
        "fri": "周五",
        "sat": "周六",
        "sun": "周日",
    }
    parts: list[str] = []
    list_separator = "、" if zh else ", "
    for rule in rules:
        if not _condition_is_supported(rule.when):
            continue
        hours = _describe_hours(rule.when)
        days = _describe_days(rule.when)
        timezones = _describe_timezones(rule.when)
        factor_values = {
            rule.factor.input,
            rule.factor.output,
            rule.factor.cache_read,
            rule.factor.cache_write,
        }
        factor = next(iter(factor_values)) if len(factor_values) == 1 else None
        schedule: list[str] = []
        if days:
            if days == ["mon", "tue", "wed", "thu", "fri"]:
                schedule.append("周一至周五" if zh else "Mon-Fri")
            elif days == ["sat", "sun"]:
                schedule.append("周末" if zh else "weekends")
            else:
                schedule.append(
                    list_separator.join(
                        day_names_zh.get(day, day) if zh else day.title()
                        for day in days
                    )
                )
        if hours:
            schedule.append(
                list_separator.join(
                    start if start == end else f"{start}–{end}"
                    for start, end in hours
                )
                + " UTC"
            )
        if timezones:
            schedule.append(" / ".join(timezones))
        holiday = ""
        not_node = rule.when.get("not")
        if isinstance(not_node, dict):
            raw_holiday = not_node.get("holiday")
            if isinstance(raw_holiday, dict):
                value = raw_holiday.get("equals")
                if isinstance(value, str) and value.upper() == "CN":
                    holiday = (
                        "CN 节假日除外" if zh else "excluding CN holidays"
                    )
        if rule.prices is not None:
            label = "非峰时价" if zh else "Off-peak price"
        elif factor is not None and factor != 1.0:
            label = (
                f"峰时 ×{factor:g}" if zh else f"Peak ×{factor:g}"
            )
        else:
            label = "条件价" if zh else "Conditional price"
        detail = (", " if not zh else "，").join(
            part for part in schedule if part
        )
        if holiday:
            if detail:
                separator = "，" if zh else "; "
                detail = f"{detail}{separator}{holiday}"
            else:
                detail = holiday
        parts.append(f"{label}（{detail}）" if detail and zh else (
            f"{label} ({detail})" if detail else label
        ))
    return "；".join(parts) if zh else "; ".join(parts)


def pricing_rules_peak_multiplier(rules: list[PricingRule]) -> float:
    peak = 1.0
    for rule in rules:
        if rule.prices is not None:
            continue
        if not _condition_is_supported(rule.when):
            continue
        if not _condition_is_time_based(rule.when):
            continue
        for value in (
            rule.factor.input,
            rule.factor.output,
            rule.factor.cache_read,
            rule.factor.cache_write,
        ):
            if value > peak:
                peak = value
    return peak


def build_pricing_adapter(raw_config: Any) -> PricingAdapter:
    if raw_config is False or raw_config is None:
        return PricingAdapter()
    if isinstance(raw_config, str):
        cfg: dict[str, Any] = {"type": raw_config}
    elif isinstance(raw_config, dict):
        cfg = dict(raw_config)
    else:
        LOG.warning("ignoring invalid pricing adapter %r", raw_config)
        return PricingAdapter()
    if cfg.get("enabled") is False:
        return PricingAdapter()
    kind = str(cfg.get("type") or cfg.get("kind") or "standard").strip().lower()
    if kind in ("deepseek", "deepseek_peak", "deepseek_weekday_peak"):
        return DeepSeekWeekdayPeakAdapter(cfg)
    if kind in ("weekday_peak", "weekday-peak", "peak"):
        return WeekdayPeakAdapter(cfg)
    if kind in ("", "standard", "flat", "none"):
        return PricingAdapter()
    LOG.warning(
        "unknown pricing adapter type %r; falling back to standard",
        kind,
    )
    return PricingAdapter()


@dataclass(frozen=True)
class ResolvedPrice:
    rate: ModelRate
    adapter: PricingAdapter
    source: dict[str, Any] = field(default_factory=dict)

    @property
    def input_per_m(self) -> float:
        return self.rate.input_per_m

    @property
    def output_per_m(self) -> float:
        return self.rate.output_per_m

    @property
    def cache_read_per_m(self) -> float | None:
        return self.rate.cache_read_per_m

    @property
    def cache_write_per_m(self) -> float | None:
        return self.rate.cache_write_per_m

    @property
    def currency(self) -> str:
        return self.rate.currency

    @property
    def tiers(self) -> list[PriceTier]:
        return self.rate.tiers

    @property
    def peak_multiplier(self) -> float:
        if self.rate.rules:
            return pricing_rules_peak_multiplier(self.rate.rules)
        return self.adapter.peak_multiplier


def _parse_model_rate_entry(
    item: dict[str, Any],
    *,
    default_currency: str,
    apply_adapter: bool,
    source: dict[str, Any] | None,
) -> ModelRate | None:
    if not isinstance(item, dict):
        return None
    try:
        input_price = float(item.get("input", 0.0) or 0.0)
        output_price = float(item.get("output", 0.0) or 0.0)
        cache_read = (
            float(item["cache_read"])
            if item.get("cache_read") is not None
            else None
        )
        cache_write = (
            float(item["cache_write"])
            if item.get("cache_write") is not None
            else None
        )
    except (TypeError, ValueError):
        return None
    currency = (
        str(item.get("currency") or default_currency).strip().upper()
        or default_currency
    )
    tiers: list[PriceTier] = []
    raw_tiers = item.get("tiers")
    if isinstance(raw_tiers, list):
        for raw_tier in raw_tiers:
            if not isinstance(raw_tier, dict):
                continue
            try:
                tier_input = float(
                    raw_tier.get("input", input_price) or 0.0
                )
                tier_output = float(
                    raw_tier.get("output", output_price) or 0.0
                )
                tier_cache_read = (
                    float(raw_tier["cache_read"])
                    if raw_tier.get("cache_read") is not None
                    else cache_read
                )
                tier_cache_write = (
                    float(raw_tier["cache_write"])
                    if raw_tier.get("cache_write") is not None
                    else cache_write
                )
                raw_max = raw_tier.get("max_input_tokens")
                tier_max = int(raw_max) if raw_max is not None else None
            except (TypeError, ValueError):
                continue
            tiers.append(
                PriceTier(
                    input_per_m=max(0.0, tier_input),
                    output_per_m=max(0.0, tier_output),
                    cache_read_per_m=(
                        max(0.0, tier_cache_read)
                        if tier_cache_read is not None
                        else None
                    ),
                    cache_write_per_m=(
                        max(0.0, tier_cache_write)
                        if tier_cache_write is not None
                        else None
                    ),
                    max_input_tokens=tier_max,
                )
            )
    rules: list[PricingRule] = []
    for field_name in ("multipliers", "rules"):
        raw_rules = item.get(field_name)
        if not isinstance(raw_rules, list):
            continue
        for raw_rule in raw_rules:
            rule = _parse_pricing_rule(raw_rule)
            if rule is not None:
                rules.append(rule)
    return ModelRate(
        input_per_m=max(0.0, input_price),
        output_per_m=max(0.0, output_price),
        cache_read_per_m=(
            max(0.0, cache_read) if cache_read is not None else None
        ),
        cache_write_per_m=(
            max(0.0, cache_write) if cache_write is not None else None
        ),
        currency=currency,
        tiers=tiers,
        rules=rules,
        source=dict(source or {}),
        apply_adapter=apply_adapter,
    )


class PricingTable:
    """Resolves model unit rates and applies provider pricing adapters."""

    def __init__(
        self,
        raw_config: dict[str, Any] | None = None,
        remote_prices: dict[str, dict[str, dict[str, Any]]] | None = None,
    ):
        cfg = raw_config if isinstance(raw_config, dict) else {}
        self.currency = (
            str(cfg.get("currency") or "CNY").strip().upper() or "CNY"
        )
        self.exchange_rates: dict[str, float] = {
            self.currency: 1.0,
            "CNY": 1.0,
            "USD": 7.2,
        }
        raw_rates = cfg.get("exchange_rates")
        if isinstance(raw_rates, dict):
            for key, value in raw_rates.items():
                try:
                    rate = float(value)
                    if rate > 0:
                        self.exchange_rates[
                            str(key).strip().upper()
                        ] = rate
                except (TypeError, ValueError):
                    continue
        self.exchange_rates[self.currency] = 1.0

        self.prefer_local_all = False
        self.prefer_local_providers: set[str] = set()
        raw_remote = cfg.get("remote")
        if isinstance(raw_remote, dict):
            prefer_local = raw_remote.get("prefer_local")
            if prefer_local is True:
                self.prefer_local_all = True
            elif isinstance(prefer_local, str):
                value = prefer_local.strip().lower()
                if value:
                    self.prefer_local_providers.add(value)
            elif isinstance(prefer_local, (list, tuple, set)):
                for item in prefer_local:
                    value = str(item or "").strip().lower()
                    if value:
                        self.prefer_local_providers.add(value)

        self.default_adapter = PricingAdapter()
        self.adapters: dict[str, PricingAdapter] = {}
        self._warned_currencies: set[str] = set()
        self._warned_models: set[tuple[str, str]] = set()
        raw_adapters = cfg.get("adapters")
        if isinstance(raw_adapters, dict):
            for provider_id, raw_adapter in raw_adapters.items():
                key = str(provider_id or "").strip()
                if key:
                    self.adapters[key] = build_pricing_adapter(raw_adapter)

        self.models: dict[str, ModelRate] = {}
        raw_models = cfg.get("models")
        if isinstance(raw_models, dict):
            for pattern, item in raw_models.items():
                if not isinstance(item, dict):
                    continue
                model_key = str(pattern).strip()
                if "time_windows" in item:
                    LOG.warning(
                        "ignoring legacy time_windows on pricing entry %r; "
                        "configure a provider adapter instead",
                        model_key,
                    )
                try:
                    input_price = float(item.get("input", 0.0) or 0.0)
                    output_price = float(item.get("output", 0.0) or 0.0)
                    cache_read = (
                        float(item["cache_read"])
                        if item.get("cache_read") is not None
                        else None
                    )
                    cache_write = (
                        float(item["cache_write"])
                        if item.get("cache_write") is not None
                        else None
                    )
                except (TypeError, ValueError):
                    continue
                item_currency = (
                    str(item.get("currency") or self.currency)
                    .strip()
                    .upper()
                    or self.currency
                )
                tiers: list[PriceTier] = []
                raw_tiers = item.get("tiers")
                if isinstance(raw_tiers, list):
                    for raw_tier in raw_tiers:
                        if not isinstance(raw_tier, dict):
                            continue
                        try:
                            t_in = float(
                                raw_tier.get("input", input_price) or 0.0
                            )
                            t_out = float(
                                raw_tier.get("output", output_price) or 0.0
                            )
                            t_cr = (
                                float(raw_tier["cache_read"])
                                if raw_tier.get("cache_read") is not None
                                else cache_read
                            )
                            t_cw = (
                                float(raw_tier["cache_write"])
                                if raw_tier.get("cache_write") is not None
                                else cache_write
                            )
                            raw_max = raw_tier.get("max_input_tokens")
                            t_max = int(raw_max) if raw_max is not None else None
                        except (TypeError, ValueError):
                            continue
                        tiers.append(
                            PriceTier(
                                input_per_m=max(0.0, t_in),
                                output_per_m=max(0.0, t_out),
                                cache_read_per_m=(
                                    max(0.0, t_cr)
                                    if t_cr is not None
                                    else None
                                ),
                                cache_write_per_m=(
                                    max(0.0, t_cw)
                                    if t_cw is not None
                                    else None
                                ),
                                max_input_tokens=t_max,
                            )
                        )
                self.models[model_key] = ModelRate(
                    input_per_m=max(0.0, input_price),
                    output_per_m=max(0.0, output_price),
                    cache_read_per_m=(
                        max(0.0, cache_read)
                        if cache_read is not None
                        else None
                    ),
                    cache_write_per_m=(
                        max(0.0, cache_write)
                        if cache_write is not None
                        else None
                    ),
                    currency=item_currency,
                    tiers=tiers,
                )
        self.remote_models: dict[str, dict[str, ModelRate]] = {}
        if isinstance(remote_prices, dict):
            for provider_id, entries in remote_prices.items():
                provider_key = str(provider_id or "").strip().lower()
                if not provider_key or not isinstance(entries, dict):
                    continue
                parsed_entries: dict[str, ModelRate] = {}
                for model_key, item in entries.items():
                    if not isinstance(item, dict):
                        continue
                    source = (
                        item.get("source")
                        if isinstance(item.get("source"), dict)
                        else {"type": "remote", "label": "远端资费"}
                    )
                    rate = _parse_model_rate_entry(
                        item,
                        default_currency="USD",
                        apply_adapter=False,
                        source=source,
                    )
                    if rate is None:
                        continue
                    parsed_entries[str(model_key).strip().lower()] = rate
                if parsed_entries:
                    self.remote_models[provider_key] = parsed_entries

        for model_key, rate in self.models.items():
            source_currency = rate.currency.upper()
            if (
                source_currency != self.currency
                and source_currency not in self.exchange_rates
            ):
                self._warn_missing_currency(source_currency, model_key)
        for entries in self.remote_models.values():
            for rate in entries.values():
                source_currency = rate.currency.upper()
                if (
                    source_currency != self.currency
                    and source_currency not in self.exchange_rates
                ):
                    self._warn_missing_currency(source_currency)

    def adapter_for(
        self,
        provider: str,
        canonical_model: str = "",
        bare_model: str = "",
    ) -> PricingAdapter:
        provider = provider.strip()
        canonical_model = canonical_model.strip()
        bare_model = bare_model.strip()
        if (
            provider
            and not bare_model
            and canonical_model.startswith(f"{provider}/")
        ):
            bare_model = canonical_model.split("/", 1)[1]
        scoped_model = (
            f"{provider}/{bare_model}"
            if provider and bare_model
            else canonical_model
        )
        for key in (scoped_model, canonical_model):
            if not key:
                continue
            adapter = self.adapters.get(key)
            if adapter is not None:
                return adapter
        for key, adapter in self.adapters.items():
            if key == "*" or "/" not in key:
                continue
            if scoped_model and matches_model_pattern(key, scoped_model):
                return adapter
        if provider:
            adapter = self.adapters.get(provider)
            if adapter is not None:
                return adapter
        if bare_model:
            adapter = self.adapters.get(bare_model)
            if adapter is not None:
                return adapter
        for key, adapter in self.adapters.items():
            if key == "*" or "/" in key:
                continue
            if matches_model_pattern(key, canonical_model, bare_model):
                return adapter
        return self.adapters.get("*") or self.default_adapter

    def lookup(
        self,
        provider: str,
        canonical_model: str,
        bare_model: str = "",
    ) -> ResolvedPrice | None:
        provider = provider.strip()
        canonical_model = canonical_model.strip()
        bare_model = bare_model.strip()
        if (
            provider
            and not bare_model
            and canonical_model.startswith(f"{provider}/")
        ):
            bare_model = canonical_model.split("/", 1)[1]
        prefer_local = self._prefers_local(provider)
        local_price = (
            self._lookup_local(provider, canonical_model, bare_model)
            if prefer_local
            else None
        )
        if local_price is not None:
            return local_price
        remote_price = self._lookup_remote(
            provider, canonical_model, bare_model
        )
        if remote_price is not None:
            return remote_price
        if prefer_local:
            return None
        return self._lookup_local(provider, canonical_model, bare_model)

    def _prefers_local(self, provider: str) -> bool:
        if self.prefer_local_all:
            return True
        providers = self.prefer_local_providers
        if "*" in providers:
            return True
        key = provider.strip().lower()
        return bool(key) and key in providers

    def _lookup_remote(
        self,
        provider: str,
        canonical_model: str,
        bare_model: str,
    ) -> ResolvedPrice | None:
        remote_keys: list[str] = []
        for value in (bare_model, canonical_model):
            for key in model_lookup_keys(value):
                lowered = key.lower()
                if lowered not in remote_keys:
                    remote_keys.append(lowered)
        remote_prices = self.remote_models.get(provider.lower())
        if not remote_prices:
            return None
        for key in remote_keys:
            remote_rate = remote_prices.get(key)
            if remote_rate is not None:
                return ResolvedPrice(
                    rate=remote_rate,
                    adapter=PricingAdapter(),
                    source=dict(remote_rate.source),
                )
        return None

    def _lookup_local(
        self,
        provider: str,
        canonical_model: str,
        bare_model: str,
    ) -> ResolvedPrice | None:
        scoped_model = (
            f"{provider}/{bare_model}"
            if provider and bare_model
            else canonical_model
        )
        provider_candidates = [
            canonical_model
            if not provider
            or canonical_model.startswith(f"{provider}/")
            else "",
            f"{provider}/{bare_model}" if provider and bare_model else "",
        ]
        rate: ModelRate | None = None
        for key in provider_candidates:
            if key and key in self.models:
                rate = self.models[key]
                break
        if rate is None and provider:
            provider_wildcard = f"{provider}/*"
            for pattern, candidate in self.models.items():
                if (
                    pattern == "*"
                    or "/" not in pattern
                    or pattern == provider_wildcard
                ):
                    continue
                pattern_provider = pattern.split("/", 1)[0]
                if pattern_provider != provider:
                    continue
                if matches_model_pattern(pattern, scoped_model):
                    rate = candidate
                    break
            if rate is None:
                rate = self.models.get(provider_wildcard)
        elif rate is None:
            for pattern, candidate in self.models.items():
                if pattern == "*" or "/" not in pattern:
                    continue
                if matches_model_pattern(pattern, scoped_model):
                    rate = candidate
                    break
        if rate is None and bare_model and "/" not in bare_model:
            rate = self.models.get(bare_model)
        if rate is None:
            for pattern, candidate in self.models.items():
                if pattern == "*" or "/" in pattern:
                    continue
                if matches_model_pattern(
                    pattern, canonical_model, bare_model
                ):
                    rate = candidate
                    break
        if rate is None and "*" in self.models:
            rate = self.models["*"]
        if rate is None:
            return None
        return ResolvedPrice(
            rate=rate,
            adapter=self.adapter_for(provider, canonical_model, bare_model),
            source=dict(rate.source),
        )

    def _warn_missing_currency(
        self, currency: str, model_key: str = ""
    ) -> None:
        if currency in self._warned_currencies:
            return
        self._warned_currencies.add(currency)
        model_part = f" for model {model_key!r}" if model_key else ""
        LOG.warning(
            "missing exchange rate for %s -> %s%s; using 1.0 "
            "(configure stats.pricing.exchange_rates.%s)",
            currency,
            self.currency,
            model_part,
            currency,
        )

    def _warn_missing_model(self, provider: str, model: str) -> None:
        key = (provider, model)
        if key in self._warned_models:
            return
        self._warned_models.add(key)
        LOG.warning(
            "no pricing configured for provider=%s model=%s; "
            "recorded cost will be 0",
            provider or "-",
            model or "-",
        )

    def _to_display_rate(self, source_currency: str) -> float:
        src = source_currency.upper()
        if src == self.currency:
            return 1.0
        src_rate = self.exchange_rates.get(src)
        dst_rate = self.exchange_rates.get(self.currency, 1.0)
        if src_rate is None:
            self._warn_missing_currency(src)
            return 1.0
        if dst_rate <= 0:
            return 1.0
        return src_rate / dst_rate

    def calculate(
        self,
        provider: str,
        canonical_model: str,
        bare_model: str,
        metrics: UsageLike,
        ts: float | None = None,
    ) -> tuple[float, bool]:
        price = self.lookup(provider, canonical_model, bare_model)
        if price is None:
            self._warn_missing_model(
                provider, canonical_model or bare_model
            )
            return 0.0, False
        input_unit = price.input_per_m
        output_unit = price.output_per_m
        cache_read_opt = price.cache_read_per_m
        cache_write_opt = price.cache_write_per_m
        if price.tiers:
            selected: PriceTier | None = None
            for tier in price.tiers:
                if (
                    tier.max_input_tokens is None
                    or metrics.input_tokens <= tier.max_input_tokens
                ):
                    selected = tier
                    break
            if selected is None:
                selected = price.tiers[-1]
            input_unit = selected.input_per_m
            output_unit = selected.output_per_m
            cache_read_opt = selected.cache_read_per_m
            cache_write_opt = selected.cache_write_per_m
        cache_read_unit = (
            cache_read_opt if cache_read_opt is not None else input_unit
        )
        cache_write_unit = (
            cache_write_opt if cache_write_opt is not None else input_unit
        )
        check_ts = ts if ts is not None else time.time()
        if not price.rate.apply_adapter:
            for rule in price.rate.rules:
                if _evaluate_when(rule.when, check_ts, metrics) is not True:
                    continue
                if rule.prices:
                    if "input" in rule.prices:
                        input_unit = rule.prices["input"]
                    if "output" in rule.prices:
                        output_unit = rule.prices["output"]
                    if "cache_read" in rule.prices:
                        cache_read_unit = rule.prices["cache_read"]
                    if "cache_write" in rule.prices:
                        cache_write_unit = rule.prices["cache_write"]
                input_unit *= rule.factor.input
                output_unit *= rule.factor.output
                cache_read_unit *= rule.factor.cache_read
                cache_write_unit *= rule.factor.cache_write
        raw_cost = (
            metrics.uncached_input_tokens * input_unit
            + metrics.cache_read_tokens * cache_read_unit
            + metrics.cache_write_tokens * cache_write_unit
            + metrics.output_tokens * output_unit
        ) / 1_000_000.0
        if price.rate.apply_adapter:
            raw_cost = price.adapter.adjust_cost(raw_cost, metrics, check_ts)
        converted = raw_cost * self._to_display_rate(price.currency)
        return round_cost(max(0.0, converted)), True
