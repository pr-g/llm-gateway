"""Normalize external model metadata sources into gateway fields."""

from __future__ import annotations

import copy
import json
import gzip
import http.client
import re
import socket
import tomllib
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .model_metadata import normalize_reasoning_levels, positive_int

MODELS_DEV_INDEX_URL = "https://models.dev/experimental/v2.0/index.json"
MODELS_DEV_PROVIDER_URL = (
    "https://models.dev/experimental/v2.0/providers/{provider}.json"
)
MODELS_DEV_MODEL_URL = (
    "https://raw.githubusercontent.com/anomalyco/models.dev/dev"
    "/models/{lab}/{model}.toml"
)
LITELLM_MODEL_URL = "https://models.litellm.ai/models/{slug}.md"

DATE_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")
MONTH_DAY_SUFFIX = re.compile(r"-(\d{2})(\d{2})$")
LITELLM_TIER_KEY = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")
MODALITY_PREFIXES = {
    "text/": "text",
    "image/": "image",
    "audio/": "audio",
    "video/": "video",
}
MODEL_METADATA_KEYS = (
    "context_window",
    "max_context_window",
    "max_output_tokens",
    "input_modalities",
    "output_modalities",
    "supported_reasoning_levels",
    "default_reasoning_level",
)


@dataclass(frozen=True)
class FetchResult:
    url: str
    body: str = ""
    status: int = 200
    etag: str = ""
    last_modified: str = ""
    not_modified: bool = False


class _FallbackHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        last_error: OSError | None = None
        for family, socktype, proto, _, sockaddr in socket.getaddrinfo(
            self.host, self.port, type=socket.SOCK_STREAM
        ):
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(min(self.timeout or 10.0, 6.0))
                sock.connect(sockaddr)
                self.sock = self._context.wrap_socket(
                    sock, server_hostname=self.host
                )
                self.sock.settimeout(self.timeout)
                if self._tunnel_host:
                    self._tunnel()
                return
            except OSError as exc:
                last_error = exc
                sock.close()
        if last_error is not None:
            raise last_error
        raise OSError("no usable address")


def _fetch_response(
    url: str,
    *,
    timeout: float = 15.0,
    etag: str = "",
    last_modified: str = "",
    max_attempts: int = 4,
) -> FetchResult | None:
    current_url = url
    attempts = max(1, int(max_attempts))
    for _ in range(attempts):
        parsed = urllib.parse.urlsplit(current_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        headers = {
            "Accept": (
                "application/json, text/markdown, "
                "text/plain;q=0.8, */*;q=0.1"
            ),
            "Accept-Encoding": "gzip",
            "User-Agent": "llm-gateway-model-metadata/1.0",
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = _FallbackHTTPSConnection(
                parsed.hostname, port, timeout=timeout
            )
        else:
            conn = http.client.HTTPConnection(
                parsed.hostname, port, timeout=timeout
            )
        try:
            conn.request(
                "GET",
                path,
                headers=headers,
            )
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location") or ""
                response.read()
                if not location:
                    return None
                current_url = urllib.parse.urljoin(current_url, location)
                continue
            if response.status == 304:
                response.read()
                return FetchResult(
                    url=current_url,
                    status=304,
                    etag=response.getheader("ETag") or etag,
                    last_modified=(
                        response.getheader("Last-Modified") or last_modified
                    ),
                    not_modified=True,
                )
            if response.status >= 400:
                response.read()
                if response.status < 500 and response.status != 429:
                    return FetchResult(
                        url=current_url,
                        status=response.status,
                        etag=response.getheader("ETag") or "",
                        last_modified=(
                            response.getheader("Last-Modified") or ""
                        ),
                    )
                continue
            body = response.read()
            if response.getheader("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return FetchResult(
                url=current_url,
                body=body.decode("utf-8", errors="replace"),
                status=response.status,
                etag=response.getheader("ETag") or "",
                last_modified=response.getheader("Last-Modified") or "",
                not_modified=False,
            )
        except Exception:
            continue
        finally:
            conn.close()
    return None


def _fetch(url: str, timeout: float = 15.0) -> str | None:
    result = _fetch_response(url, timeout=timeout)
    if (
        result is None
        or result.not_modified
        or not 200 <= result.status < 300
    ):
        return None
    return result.body


def fetch_models_dev_index(
    *,
    etag: str = "",
    last_modified: str = "",
    timeout: float = 10.0,
    max_attempts: int = 2,
) -> FetchResult | None:
    return _fetch_response(
        MODELS_DEV_INDEX_URL,
        timeout=timeout,
        etag=etag,
        last_modified=last_modified,
        max_attempts=max_attempts,
    )


def fetch_models_dev_provider_shard(
    provider: str,
    *,
    etag: str = "",
    last_modified: str = "",
    timeout: float = 10.0,
    max_attempts: int = 2,
) -> FetchResult | None:
    quoted = urllib.parse.quote(str(provider or "").strip(), safe="")
    return _fetch_response(
        MODELS_DEV_PROVIDER_URL.format(provider=quoted),
        timeout=timeout,
        etag=etag,
        last_modified=last_modified,
        max_attempts=max_attempts,
    )


def fetch_litellm_markdown_result(
    model_id: str,
    *,
    etag: str = "",
    last_modified: str = "",
    timeout: float = 10.0,
    max_attempts: int = 2,
) -> FetchResult | None:
    slug = urllib.parse.quote(model_id.lower(), safe="-._")
    return _fetch_response(
        LITELLM_MODEL_URL.format(slug=slug),
        timeout=timeout,
        etag=etag,
        last_modified=last_modified,
        max_attempts=max_attempts,
    )


def models_dev_index_providers(
    payload: object,
) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        return {}
    providers = payload.get("providers")
    if not isinstance(providers, dict):
        return {}
    return {
        str(provider_id): dict(entry)
        for provider_id, entry in providers.items()
        if str(provider_id).strip() and isinstance(entry, dict)
    }


def fetch_models_dev_provider(
    provider: str, timeout: float = 15.0
) -> dict[str, Any] | None:
    url = MODELS_DEV_PROVIDER_URL.format(provider=provider)
    payload = _fetch(url, timeout=timeout)
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def fetch_models_dev_model_toml(
    lab: str, model: str, timeout: float = 15.0
) -> str | None:
    quoted_lab = urllib.parse.quote(lab, safe="")
    quoted_model = urllib.parse.quote(model, safe="/")
    return _fetch(
        MODELS_DEV_MODEL_URL.format(lab=quoted_lab, model=quoted_model),
        timeout=timeout,
    )


def fetch_litellm_markdown(
    model_id: str, timeout: float = 15.0
) -> str | None:
    slug = urllib.parse.quote(model_id.lower(), safe="-._")
    return _fetch(LITELLM_MODEL_URL.format(slug=slug), timeout=timeout)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _per_million(value: Any) -> float | None:
    parsed = _number(value)
    if parsed is None:
        return None
    return round(parsed * 1_000_000, 8)


def normalize_modalities(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for raw in value:
        modality = str(raw or "").strip().lower()
        if not modality:
            continue
        if modality == "application/pdf":
            modality = "pdf"
        else:
            for prefix, normalized in MODALITY_PREFIXES.items():
                if modality.startswith(prefix):
                    modality = normalized
                    break
        if modality and modality not in result:
            result.append(modality)
    return result


def _effort_list(value: object) -> list[str]:
    levels = normalize_reasoning_levels(value)
    return [
        item["effort"]
        for item in levels
        if item.get("effort") and item["effort"] != "default"
    ]


def _default_effort(efforts: list[str], requested: object = None) -> str:
    wanted = str(requested or "").strip().lower()
    if wanted and wanted != "default" and wanted in efforts:
        return wanted
    for candidate in ("high", "medium", "low"):
        if candidate in efforts:
            return candidate
    return efforts[0] if efforts else ""


def _cache_price(value: Any) -> float | None:
    direct = _number(value)
    if direct is not None:
        return direct
    if not isinstance(value, dict):
        return None
    for key in ("30m", "5m"):
        parsed = _number(value.get(key))
        if parsed is not None:
            return parsed
    for candidate in value.values():
        parsed = _number(candidate)
        if parsed is not None:
            return parsed
    return None


def _context_threshold(when: Any) -> int | None:
    if not isinstance(when, dict) or set(when) != {"context"}:
        return None
    context = when.get("context")
    if not isinstance(context, dict) or set(context) != {"gt"}:
        return None
    return positive_int(context.get("gt"))


def _text_cost_factor(value: Any) -> float | dict[str, float] | None:
    direct = _number(value)
    if direct is not None:
        return direct
    if not isinstance(value, dict):
        return None
    if "text" in value:
        return _text_cost_factor(value.get("text"))
    if not any(key in value for key in ("price", "input", "output")):
        return None
    if "price" in value and not any(
        key in value for key in ("input", "output", "cache")
    ):
        return _text_cost_factor(value.get("price"))

    input_block = value.get("input")
    output_block = value.get("output")
    cache_block: dict[str, Any] = {}
    if isinstance(input_block, dict):
        input_factor = _number(input_block.get("price"))
        if isinstance(input_block.get("cache"), dict):
            cache_block = input_block["cache"]
    else:
        input_factor = _number(input_block)
    if isinstance(output_block, dict):
        output_factor = _number(output_block.get("price"))
    else:
        output_factor = _number(output_block)
    cache_read = _number(cache_block.get("read"))
    cache_write = _number(cache_block.get("write"))
    if input_factor is None and output_factor is None:
        return None
    fallback_input = input_factor if input_factor is not None else 1.0
    factors = {
        "input": fallback_input,
        "output": output_factor if output_factor is not None else 1.0,
        "cache_read": (
            cache_read if cache_read is not None else fallback_input
        ),
        "cache_write": (
            cache_write if cache_write is not None else fallback_input
        ),
    }
    unique = set(factors.values())
    if len(unique) == 1:
        return next(iter(unique))
    return factors


def _models_dev_v2_multipliers(cost: dict[str, Any]) -> list[dict[str, Any]]:
    raw_multipliers = cost.get("multipliers")
    if not isinstance(raw_multipliers, list):
        return []
    multipliers: list[dict[str, Any]] = []
    for item in raw_multipliers:
        if not isinstance(item, dict):
            continue
        when = item.get("when")
        if not isinstance(when, dict) or not when:
            continue
        factor = _text_cost_factor(item.get("factor"))
        if factor is None:
            continue
        multipliers.append({"when": when, "factor": factor})
    return multipliers


def _models_dev_v2_pricing(cost: dict[str, Any]) -> dict[str, Any] | None:
    text = cost.get("text")
    if not isinstance(text, dict):
        return None
    input_block = text.get("input")
    output_block = text.get("output")
    input_price = (
        _number(input_block.get("price"))
        if isinstance(input_block, dict)
        else _number(input_block)
    )
    output_price = (
        _number(output_block.get("price"))
        if isinstance(output_block, dict)
        else _number(output_block)
    )
    if input_price is None and output_price is None:
        return None
    cache_block = (
        input_block.get("cache") if isinstance(input_block, dict) else None
    )
    if not isinstance(cache_block, dict):
        cache_block = {}
    cache_read = _cache_price(cache_block.get("read"))
    cache_write = _cache_price(cache_block.get("write"))
    pricing: dict[str, Any] = {
        "input": input_price or 0.0,
        "output": output_price or 0.0,
        "currency": "USD",
    }
    if cache_read is not None:
        pricing["cache_read"] = cache_read
    if cache_write is not None:
        pricing["cache_write"] = cache_write

    input_overrides = (
        input_block.get("overrides")
        if isinstance(input_block, dict)
        else None
    )
    output_overrides = (
        output_block.get("overrides")
        if isinstance(output_block, dict)
        else None
    )
    thresholds: list[int] = []
    for raw_overrides in (input_overrides, output_overrides):
        if not isinstance(raw_overrides, list):
            continue
        for item in raw_overrides:
            if not isinstance(item, dict):
                continue
            threshold = _context_threshold(item.get("when"))
            if threshold is not None and threshold not in thresholds:
                thresholds.append(threshold)
    if thresholds:
        thresholds.sort()
        tiers: list[dict[str, Any]] = []
        for threshold in thresholds:
            tiers.append(
                {
                    "max_input_tokens": threshold,
                    "input": input_price or 0.0,
                    "output": output_price or 0.0,
                    **(
                        {"cache_read": cache_read}
                        if cache_read is not None
                        else {}
                    ),
                    **(
                        {"cache_write": cache_write}
                        if cache_write is not None
                        else {}
                    ),
                }
            )
            for item in input_overrides or []:
                if not isinstance(item, dict):
                    continue
                if _context_threshold(item.get("when")) == threshold:
                    override = _number(item.get("price"))
                    if override is not None:
                        input_price = override
                    override_cache = item.get("cache")
                    if isinstance(override_cache, dict):
                        override_read = _cache_price(override_cache.get("read"))
                        if override_read is not None:
                            cache_read = override_read
                        override_write = _cache_price(override_cache.get("write"))
                        if override_write is not None:
                            cache_write = override_write
            for item in output_overrides or []:
                if not isinstance(item, dict):
                    continue
                if _context_threshold(item.get("when")) == threshold:
                    override = _number(item.get("price"))
                    if override is not None:
                        output_price = override
        tiers.append(
            {
                "input": input_price or 0.0,
                "output": output_price or 0.0,
                **(
                    {"cache_read": cache_read}
                    if cache_read is not None
                    else {}
                ),
                **(
                    {"cache_write": cache_write}
                    if cache_write is not None
                    else {}
                ),
            }
        )
        pricing["tiers"] = tiers
    multipliers = _models_dev_v2_multipliers(cost)
    if multipliers:
        pricing["multipliers"] = multipliers
    return pricing


def _models_dev_v1_pricing(cost: dict[str, Any]) -> dict[str, Any] | None:
    input_price = _number(cost.get("input"))
    output_price = _number(cost.get("output"))
    if input_price is None and output_price is None:
        return None
    pricing: dict[str, Any] = {
        "input": input_price or 0.0,
        "output": output_price or 0.0,
        "currency": "USD",
    }
    for key in ("cache_read", "cache_write"):
        parsed = _number(cost.get(key))
        if parsed is not None:
            pricing[key] = parsed
    raw_tiers = cost.get("tiers")
    if isinstance(raw_tiers, list):
        overrides: list[tuple[int | None, dict[str, Any]]] = []
        for raw_tier in raw_tiers:
            if not isinstance(raw_tier, dict):
                continue
            tier: dict[str, Any] = {
                "input": _number(raw_tier.get("input")) or 0.0,
                "output": _number(raw_tier.get("output")) or 0.0,
            }
            for key in ("cache_read", "cache_write"):
                parsed = _number(raw_tier.get(key))
                if parsed is not None:
                    tier[key] = parsed
            tier_info = raw_tier.get("tier")
            size = (
                positive_int(tier_info.get("size"))
                if isinstance(tier_info, dict)
                else None
            )
            overrides.append((size, tier))
        if overrides:
            base_tier: dict[str, Any] = {
                "input": input_price or 0.0,
                "output": output_price or 0.0,
            }
            for key in ("cache_read", "cache_write"):
                parsed = _number(cost.get(key))
                if parsed is not None:
                    base_tier[key] = parsed
            thresholds = sorted(
                size for size, _ in overrides if size is not None
            )
            if thresholds:
                base_tier["max_input_tokens"] = thresholds[0]
            tiers: list[dict[str, Any]] = [base_tier]
            for index, (size, tier) in enumerate(overrides):
                if size is not None and index + 1 < len(thresholds):
                    tier = dict(tier)
                    tier["max_input_tokens"] = thresholds[index + 1]
                tiers.append(tier)
            pricing["tiers"] = tiers
    return pricing


def normalize_models_dev_model(
    entry: dict[str, Any], model_id: str = ""
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    resolved_id = str(entry.get("id") or model_id or "").strip()
    if resolved_id:
        result["id"] = resolved_id

    limit = entry.get("limit")
    if isinstance(limit, dict):
        context = positive_int(limit.get("context")) or positive_int(
            limit.get("max_context_window")
        )
        output = positive_int(limit.get("output")) or positive_int(
            limit.get("max_output_tokens")
        )
        if context is not None:
            result["context_window"] = context
            result["max_context_window"] = context
        if output is not None:
            result["max_output_tokens"] = output

    modalities = entry.get("modalities")
    if isinstance(modalities, dict):
        inputs = normalize_modalities(modalities.get("input"))
        outputs = normalize_modalities(modalities.get("output"))
    else:
        inputs = normalize_modalities(entry.get("input_modalities"))
        outputs = normalize_modalities(entry.get("output_modalities"))
    if inputs:
        result["input_modalities"] = inputs
    if outputs:
        result["output_modalities"] = outputs

    efforts: list[str] = []
    requested_default = ""
    capabilities = entry.get("capabilities")
    reasoning = (
        capabilities.get("reasoning")
        if isinstance(capabilities, dict)
        else None
    )
    if isinstance(reasoning, dict) and reasoning.get("supported") is not False:
        efforts = _effort_list(reasoning.get("effort"))
        default = reasoning.get("default")
        if isinstance(default, dict) and default.get("type") == "effort":
            requested_default = str(default.get("value") or "")
    else:
        raw_options = entry.get("reasoning_options")
        if isinstance(raw_options, list):
            for option in raw_options:
                if isinstance(option, dict) and option.get("type") == "effort":
                    efforts = _effort_list(option.get("values"))
                    break
    if efforts:
        result["supported_reasoning_levels"] = efforts
        result["default_reasoning_level"] = _default_effort(
            efforts, requested_default
        )

    cost = entry.get("cost")
    if isinstance(cost, dict):
        pricing = (
            _models_dev_v2_pricing(cost)
            if isinstance(cost.get("text"), dict)
            else _models_dev_v1_pricing(cost)
        )
        if pricing:
            result["pricing"] = pricing
    return result


def normalize_models_dev_model_toml(text: str) -> dict[str, Any]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, Any] = {}
    limit = data.get("limit")
    if isinstance(limit, dict):
        context = positive_int(limit.get("context")) or positive_int(
            limit.get("input")
        )
        output = positive_int(limit.get("output"))
        if context is not None:
            result["context_window"] = context
            result["max_context_window"] = context
        if output is not None:
            result["max_output_tokens"] = output
    modalities = data.get("modalities")
    if isinstance(modalities, dict):
        inputs = normalize_modalities(modalities.get("input"))
        outputs = normalize_modalities(modalities.get("output"))
        if inputs:
            result["input_modalities"] = inputs
        if outputs:
            result["output_modalities"] = outputs
    capabilities = data.get("capabilities")
    reasoning = (
        capabilities.get("reasoning")
        if isinstance(capabilities, dict)
        else None
    )
    if isinstance(reasoning, dict) and reasoning.get("supported") is not False:
        efforts = _effort_list(reasoning.get("effort"))
        if efforts:
            result["supported_reasoning_levels"] = efforts
            default = reasoning.get("default")
            requested = (
                default.get("value")
                if isinstance(default, dict)
                and default.get("type") == "effort"
                else None
            )
            result["default_reasoning_level"] = _default_effort(
                efforts, requested
            )
    return result


def _litellm_modalities(entry: dict[str, Any]) -> list[str]:
    supported = normalize_modalities(entry.get("supported_modalities"))
    if supported:
        return supported
    result = ["text"]
    for key, modality in (
        ("supports_vision", "image"),
        ("supports_pdf_input", "pdf"),
        ("supports_audio_input", "audio"),
        ("supports_video_input", "video"),
    ):
        if entry.get(key) is True and modality not in result:
            result.append(modality)
    return result


def _litellm_reasoning(entry: dict[str, Any]) -> tuple[list[str], str]:
    explicit = entry.get("reasoning_effort_levels")
    if isinstance(explicit, list):
        efforts = _effort_list(explicit)
    elif entry.get("supports_reasoning") is True:
        efforts = ["low", "medium", "high"]
        for key, effort in (
            ("supports_none_reasoning_effort", "none"),
            ("supports_minimal_reasoning_effort", "minimal"),
            ("supports_xhigh_reasoning_effort", "xhigh"),
            ("supports_max_reasoning_effort", "max"),
        ):
            if entry.get(key) is True and effort not in efforts:
                efforts.append(effort)
        order = {
            "none": 0,
            "minimal": 1,
            "low": 2,
            "medium": 3,
            "high": 4,
            "xhigh": 5,
            "max": 6,
        }
        efforts.sort(key=lambda item: order.get(item, 99))
    else:
        efforts = []
    default = _default_effort(
        efforts, entry.get("default_reasoning_effort")
    )
    return efforts, default


def _litellm_hours_condition(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        intervals = [value]
    elif isinstance(value, list):
        intervals = [str(item) for item in value if str(item).strip()]
    else:
        return None
    parts: list[dict[str, Any]] = []
    valid_time = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    for raw in intervals:
        text = raw.strip()
        if "-" not in text:
            return None
        start, end = (part.strip() for part in text.split("-", 1))
        if not valid_time.match(start) or not valid_time.match(end):
            return None
        if start == end:
            if start == "00:00":
                return {}
            return None
        if start < end:
            parts.append(
                {
                    "all": [
                        {"utc_hours": {"gte": start}},
                        {"utc_hours": {"lt": end}},
                    ]
                }
            )
        elif end == "00:00":
            parts.append({"utc_hours": {"gte": start}})
        else:
            parts.append(
                {
                    "any": [
                        {"utc_hours": {"gte": start}},
                        {"utc_hours": {"lt": end}},
                    ]
                }
            )
    if not parts:
        return {}
    if len(parts) == 1:
        return parts[0]
    return {"any": parts}


def _litellm_window_condition(
    window: dict[str, Any],
    *,
    default_timezone: str = "",
) -> dict[str, Any] | None:
    hours = _litellm_hours_condition(window.get("hours_utc"))
    if hours is None:
        return None
    conditions: list[dict[str, Any]] = []
    if hours:
        conditions.append(hours)
    raw_weekdays = window.get("weekdays")
    if raw_weekdays is not None:
        if not isinstance(raw_weekdays, list):
            return None
        days: list[int] = []
        for item in raw_weekdays:
            try:
                day = int(item)
            except (TypeError, ValueError):
                return None
            if day < 1 or day > 7:
                return None
            if day - 1 not in days:
                days.append(day - 1)
        if not days:
            return None
        conditions.append(
            {
                "weekdays_local": {
                    "in": sorted(days),
                    "timezone": str(
                        window.get("weekday_timezone")
                        or default_timezone
                        or "UTC"
                    ),
                }
            }
        )
    if not conditions:
        return None
    if len(conditions) == 1:
        return conditions[0]
    return {"all": conditions}


def _litellm_off_peak_rule(entry: dict[str, Any]) -> dict[str, Any] | None:
    off_peak = entry.get("off_peak_pricing")
    if not isinstance(off_peak, dict):
        return None
    prices: dict[str, float] = {}
    for key in ("input", "output", "cache_read", "cache_write"):
        source_key = {
            "input": "input_cost_per_token",
            "output": "output_cost_per_token",
            "cache_read": "cache_read_input_token_cost",
            "cache_write": "cache_creation_input_token_cost",
        }[key]
        parsed = _per_million(off_peak.get(source_key))
        if parsed is not None:
            prices[key] = parsed
    if "input" not in prices and "output" not in prices:
        return None

    default_tz = str(off_peak.get("weekday_timezone") or "")
    raw_windows = off_peak.get("windows")
    if isinstance(raw_windows, list):
        branches: list[dict[str, Any]] = []
        for raw_window in raw_windows:
            if not isinstance(raw_window, dict):
                return None
            condition = _litellm_window_condition(
                raw_window, default_timezone=default_tz
            )
            if condition is None:
                return None
            branches.append(condition)
        if not branches:
            return None
        when: dict[str, Any] = (
            branches[0] if len(branches) == 1 else {"any": branches}
        )
    else:
        condition = _litellm_window_condition(
            {
                "hours_utc": off_peak.get("hours_utc"),
                "weekdays": off_peak.get("weekdays"),
                "weekday_timezone": default_tz,
            }
        )
        if condition is None:
            return None
        when = condition
    return {"when": when, "prices": prices}


def _litellm_pricing(entry: dict[str, Any]) -> dict[str, Any] | None:
    input_price = _per_million(entry.get("input_cost_per_token"))
    output_price = _per_million(entry.get("output_cost_per_token"))
    if input_price is None and output_price is None:
        return None
    cache_read = _per_million(entry.get("cache_read_input_token_cost"))
    cache_write = _per_million(entry.get("cache_creation_input_token_cost"))
    pricing: dict[str, Any] = {
        "input": input_price or 0.0,
        "output": output_price or 0.0,
        "currency": "USD",
    }
    if cache_read is not None:
        pricing["cache_read"] = cache_read
    if cache_write is not None:
        pricing["cache_write"] = cache_write

    threshold: int | None = None
    for key in entry:
        match = LITELLM_TIER_KEY.match(str(key))
        if match:
            candidate = int(match.group(1)) * 1000
            if threshold is None or candidate < threshold:
                threshold = candidate
    if threshold is not None:
        suffix = f"_above_{threshold // 1000}k_tokens"
        tier_input = _per_million(
            entry.get(f"input_cost_per_token{suffix}")
        )
        tier_output = _per_million(
            entry.get(f"output_cost_per_token{suffix}")
        )
        tier_cache_read = _per_million(
            entry.get(f"cache_read_input_token_cost{suffix}")
        )
        tier_cache_write = _per_million(
            entry.get(f"cache_creation_input_token_cost{suffix}")
        )
        if tier_input is not None or tier_output is not None:
            base_tier: dict[str, Any] = {
                "max_input_tokens": threshold,
                "input": input_price or 0.0,
                "output": output_price or 0.0,
            }
            if cache_read is not None:
                base_tier["cache_read"] = cache_read
            if cache_write is not None:
                base_tier["cache_write"] = cache_write
            upper_tier: dict[str, Any] = {
                "input": (
                    tier_input if tier_input is not None else input_price or 0.0
                ),
                "output": (
                    tier_output
                    if tier_output is not None
                    else output_price or 0.0
                ),
            }
            if tier_cache_read is not None or cache_read is not None:
                upper_tier["cache_read"] = (
                    tier_cache_read
                    if tier_cache_read is not None
                    else cache_read
                )
            if tier_cache_write is not None or cache_write is not None:
                upper_tier["cache_write"] = (
                    tier_cache_write
                    if tier_cache_write is not None
                    else cache_write
                )
            pricing["tiers"] = [base_tier, upper_tier]
    off_peak_rule = _litellm_off_peak_rule(entry)
    if off_peak_rule is not None:
        pricing["rules"] = [off_peak_rule]
    return pricing


def normalize_litellm_entry(entry: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    context = positive_int(entry.get("max_input_tokens")) or positive_int(
        entry.get("context_window")
    )
    output = positive_int(entry.get("max_output_tokens"))
    if context is not None:
        result["context_window"] = context
        result["max_context_window"] = context
    if output is not None:
        result["max_output_tokens"] = output
    inputs = _litellm_modalities(entry)
    if inputs:
        result["input_modalities"] = inputs
    outputs = normalize_modalities(entry.get("supported_output_modalities"))
    if outputs:
        result["output_modalities"] = outputs
    efforts, default = _litellm_reasoning(entry)
    if efforts:
        result["supported_reasoning_levels"] = efforts
        result["default_reasoning_level"] = default
    pricing = _litellm_pricing(entry)
    if pricing:
        result["pricing"] = pricing
    return result


LITELLM_PROVIDER_ALIASES: dict[str, tuple[str, ...]] = {
    "deepseek": ("deepseek",),
    "openai": ("openai",),
    "anthropic": ("anthropic", "claude"),
    "google": ("google", "googleaistudio", "googlegemini", "gemini"),
    "xai": ("xai", "spacexsi", "grok"),
    "moonshotai": ("moonshotai", "moonshot", "kimi"),
    "zhipuai": ("zhipuai", "zhipu", "zai", "bigmodel", "glm"),
    "minimax": ("minimax",),
    "alibaba": ("alibaba", "alibabacloud", "dashscope", "qwen"),
    "openrouter": ("openrouter",),
}


def _compact_label(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _provider_base_label(value: object) -> str:
    text = re.sub(r"\([^)]*\)", "", str(value or ""))
    return text.strip().lower()


def _litellm_provider_hints(
    provider_id: object,
    provider_name: object,
    provider_hints: tuple[str, ...] | list[str],
) -> set[str]:
    if isinstance(provider_hints, str):
        provider_hints = (provider_hints,)
    compact_values = {
        _compact_label(value)
        for value in (provider_id, provider_name, *provider_hints)
        if _compact_label(value)
    }
    hints = set(compact_values)
    for key, aliases in LITELLM_PROVIDER_ALIASES.items():
        group = {_compact_label(key), *(_compact_label(a) for a in aliases)}
        if compact_values & group:
            hints.update(group)
    return hints


def _parse_price_cell(value: object) -> float | None:
    match = re.search(r"\$([\d,]+(?:\.\d+)?)", str(value or ""))
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _litellm_table_prices(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    columns: dict[str, int] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        lowered = [cell.lower() for cell in cells]
        if "provider" in lowered and "input" in lowered and "output" in lowered:
            columns = {"provider": lowered.index("provider")}
            for key, label in (
                ("input", "input"),
                ("output", "output"),
                ("cache_read", "cache read"),
                ("model", "model"),
            ):
                for index, cell in enumerate(lowered):
                    if label in cell:
                        columns[key] = index
                        break
            continue
        if not columns or len(cells) <= max(columns.values()):
            continue
        if all(set(cell) <= {"-", ":"} for cell in cells):
            continue
        input_price = _parse_price_cell(cells[columns["input"]])
        output_price = _parse_price_cell(cells[columns["output"]])
        if input_price is None and output_price is None:
            continue
        row: dict[str, Any] = {
            "provider": cells[columns["provider"]],
            "model": (
                cells[columns["model"]].strip("`")
                if "model" in columns
                else ""
            ),
            "input": input_price,
            "output": output_price,
        }
        if "cache_read" in columns:
            cache_read = _parse_price_cell(cells[columns["cache_read"]])
            if cache_read is not None:
                row["cache_read"] = cache_read
        rows.append(row)
    return rows


def _litellm_row_score(row: dict[str, Any], hints: set[str]) -> int:
    provider_label = _compact_label(
        _provider_base_label(row.get("provider"))
    )
    model_name = str(row.get("model") or "")
    model_prefix = _compact_label(model_name.split("/", 1)[0])
    score = 0
    for hint in hints:
        if provider_label == hint:
            score = max(score, 100)
        elif provider_label.startswith(hint):
            score = max(score, 85)
        elif len(provider_label) >= 4 and hint.startswith(provider_label):
            score = max(score, 75)
        elif model_prefix == hint:
            score = max(score, 70)
    return score


def _litellm_summary_pricing(text: str) -> dict[str, Any] | None:
    price_match = re.search(
        r"costs\s+\$([\d,]+(?:\.\d+)?)\s+per 1M input tokens and"
        r"\s+\$([\d,]+(?:\.\d+)?)\s+per 1M output tokens",
        text,
    )
    if not price_match:
        return None
    pricing: dict[str, Any] = {
        "input": float(price_match.group(1).replace(",", "")),
        "output": float(price_match.group(2).replace(",", "")),
        "currency": "USD",
    }
    cache_match = re.search(
        r"cache reads at \$([\d,]+(?:\.\d+)?) and "
        r"cache writes at \$([\d,]+(?:\.\d+)?)",
        text,
    )
    if cache_match:
        pricing["cache_read"] = float(
            cache_match.group(1).replace(",", "")
        )
        pricing["cache_write"] = float(
            cache_match.group(2).replace(",", "")
        )
    else:
        cache_read_match = re.search(
            r"cache reads at \$([\d,]+(?:\.\d+)?)",
            text,
        )
        if cache_read_match:
            pricing["cache_read"] = float(
                cache_read_match.group(1).replace(",", "")
            )
    return pricing


def normalize_litellm_markdown(
    text: str,
    *,
    provider_id: object = "",
    provider_name: object = "",
    provider_hints: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    context_match = re.search(
        r"^-\s*Context window:\s*([\d,]+)\s+tokens", text, re.M
    )
    if context_match:
        context = int(context_match.group(1).replace(",", ""))
        result["context_window"] = context
        result["max_context_window"] = context
    output_match = re.search(
        r"^-\s*Max output:\s*([\d,]+)\s+tokens", text, re.M
    )
    if output_match:
        result["max_output_tokens"] = int(
            output_match.group(1).replace(",", "")
        )
    features_match = re.search(r"^Supported:\s*(.+)$", text, re.M)
    inputs = ["text"]
    reasoning = False
    if features_match:
        features = features_match.group(1).lower()
        if "image input" in features:
            inputs.append("image")
        if "pdf input" in features:
            inputs.append("pdf")
        if "audio input" in features:
            inputs.append("audio")
        reasoning = "reasoning" in features
    result["input_modalities"] = inputs
    result["output_modalities"] = ["text"]
    if reasoning:
        result["supported_reasoning_levels"] = ["low", "medium", "high"]
        result["default_reasoning_level"] = "high"
    hints = _litellm_provider_hints(
        provider_id, provider_name, provider_hints
    )
    table_rows = _litellm_table_prices(text)
    selected: dict[str, Any] | None = None
    if table_rows:
        if hints:
            scored = [
                (_litellm_row_score(row, hints), index, row)
                for index, row in enumerate(table_rows)
            ]
            scored = [item for item in scored if item[0] > 0]
            if scored:
                scored.sort(key=lambda item: (-item[0], item[1]))
                selected = scored[0][2]
        else:
            selected = table_rows[0]
    if selected is not None:
        pricing = {
            "input": selected.get("input") or 0.0,
            "output": selected.get("output") or 0.0,
            "currency": "USD",
        }
        if selected.get("cache_read") is not None:
            pricing["cache_read"] = selected["cache_read"]
        result["pricing"] = pricing
    elif not table_rows or not hints:
        pricing = _litellm_summary_pricing(text)
        if pricing is not None:
            result["pricing"] = pricing
    return result


def iter_model_entries(models: object) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(models, dict):
        container = models.get("models") if "models" in models else models
        if isinstance(container, dict):
            return [
                (str(key), value)
                for key, value in container.items()
                if isinstance(value, dict)
            ]
        if isinstance(container, list):
            models = container
        else:
            return []
    if not isinstance(models, list):
        return []
    result: list[tuple[str, dict[str, Any]]] = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or item.get("slug") or "").strip()
        if model_id:
            result.append((model_id, item))
    return result


def _model_variants(value: str) -> list[str]:
    variants = [value]
    without_date = DATE_SUFFIX.sub("", value)
    if without_date != value:
        variants.append(without_date)
    match = MONTH_DAY_SUFFIX.search(without_date)
    if match:
        month = int(match.group(1))
        day = int(match.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            variants.append(without_date[: match.start()])
    return variants


def model_lookup_keys(model_id: object) -> list[str]:
    raw = str(model_id or "").strip()
    if not raw:
        return []
    bare = raw.rsplit("/", 1)[-1]
    keys: list[str] = []
    for candidate in (raw, bare):
        for value in _model_variants(candidate):
            lowered = value.lower()
            if value and value not in keys:
                keys.append(value)
            if lowered and lowered not in keys:
                keys.append(lowered)
    return keys


_lookup_keys = model_lookup_keys


def find_models_dev_model(
    models: object,
    model_id: str,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    entries = iter_model_entries(models)
    if not entries:
        return None
    index: dict[str, dict[str, Any]] = {}
    for entry_id, entry in entries:
        lookup_sources = [entry_id]
        for field in ("id", "canonical_id", "slug"):
            value = str(entry.get(field) or "").strip()
            if value:
                lookup_sources.append(value)
        for source in lookup_sources:
            for key in model_lookup_keys(source):
                index.setdefault(key.lower(), entry)
    lookup_id = (
        aliases.get(model_id, aliases.get(model_id.lower(), model_id))
        if aliases
        else model_id
    )
    for key in model_lookup_keys(lookup_id):
        found = index.get(key.lower())
        if found is not None:
            return normalize_models_dev_model(found, model_id)
    return None


def merge_model_metadata(
    *layers: dict[str, Any] | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        for key in MODEL_METADATA_KEYS:
            value = layer.get(key)
            if value in (None, "", [], {}):
                continue
            if key not in result:
                result[key] = value
        pricing = layer.get("pricing")
        if isinstance(pricing, dict) and pricing and "pricing" not in result:
            result["pricing"] = pricing
    return result


def resolve_model_metadata(
    model_id: str,
    *,
    provider_models: object = None,
    model_metadata: dict[str, Any] | None = None,
    model_toml: str | None = None,
    litellm_entry: dict[str, Any] | None = None,
    litellm_markdown: str | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    provider_layer = find_models_dev_model(
        provider_models, model_id, aliases=aliases
    )
    model_layer = (
        normalize_models_dev_model_toml(model_toml)
        if isinstance(model_toml, str)
        else model_metadata
    )
    litellm_layer = (
        normalize_litellm_entry(litellm_entry)
        if isinstance(litellm_entry, dict)
        else None
    )
    litellm_md_layer = (
        normalize_litellm_markdown(litellm_markdown)
        if isinstance(litellm_markdown, str)
        else None
    )
    return merge_model_metadata(
        provider_layer,
        model_layer,
        litellm_layer,
        litellm_md_layer,
    )


def to_provider_model_entry(
    model_id: str, metadata: dict[str, Any]
) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": model_id}
    for key in MODEL_METADATA_KEYS:
        value = metadata.get(key)
        if value in (None, "", [], {}):
            continue
        entry[key] = value
    return entry


def to_pricing_entry(metadata: dict[str, Any]) -> dict[str, Any] | None:
    pricing = metadata.get("pricing")
    if not isinstance(pricing, dict) or not pricing:
        return None
    entry: dict[str, Any] = {
        "input": round(float(pricing.get("input") or 0.0), 8),
        "output": round(float(pricing.get("output") or 0.0), 8),
    }
    for key in ("cache_read", "cache_write"):
        value = pricing.get(key)
        if value is not None:
            entry[key] = round(float(value), 8)
    entry["currency"] = str(pricing.get("currency") or "USD").upper()
    tiers = pricing.get("tiers")
    if isinstance(tiers, list) and tiers:
        normalized_tiers: list[dict[str, Any]] = []
        for raw in tiers:
            if not isinstance(raw, dict):
                continue
            tier: dict[str, Any] = {
                "input": round(float(raw.get("input") or 0.0), 8),
                "output": round(float(raw.get("output") or 0.0), 8),
            }
            for key in ("cache_read", "cache_write"):
                value = raw.get(key)
                if value is not None:
                    tier[key] = round(float(value), 8)
            max_input = positive_int(raw.get("max_input_tokens"))
            if max_input is not None:
                tier["max_input_tokens"] = max_input
            normalized_tiers.append(tier)
        if normalized_tiers:
            entry["tiers"] = normalized_tiers
    multipliers = pricing.get("multipliers")
    if isinstance(multipliers, list):
        normalized_multipliers: list[dict[str, Any]] = []
        for raw in multipliers:
            if not isinstance(raw, dict):
                continue
            when = raw.get("when")
            factor = raw.get("factor")
            if not isinstance(when, dict) or factor is None:
                continue
            normalized_multipliers.append(
                {
                    "when": copy.deepcopy(when),
                    "factor": copy.deepcopy(factor),
                }
            )
        if normalized_multipliers:
            entry["multipliers"] = normalized_multipliers
    rules = pricing.get("rules")
    if isinstance(rules, list):
        normalized_rules: list[dict[str, Any]] = []
        for raw in rules:
            if not isinstance(raw, dict):
                continue
            when = raw.get("when")
            if not isinstance(when, dict):
                continue
            rule: dict[str, Any] = {"when": copy.deepcopy(when)}
            if raw.get("factor") is not None:
                rule["factor"] = copy.deepcopy(raw["factor"])
            prices = raw.get("prices")
            if isinstance(prices, dict) and prices:
                normalized_prices: dict[str, float] = {}
                for key in (
                    "input",
                    "output",
                    "cache_read",
                    "cache_write",
                ):
                    value = prices.get(key)
                    if value is None:
                        continue
                    try:
                        parsed = float(value)
                    except (TypeError, ValueError):
                        continue
                    if parsed >= 0:
                        normalized_prices[key] = round(parsed, 8)
                if normalized_prices:
                    rule["prices"] = normalized_prices
            if "factor" in rule or "prices" in rule:
                normalized_rules.append(rule)
        if normalized_rules:
            entry["rules"] = normalized_rules
    return entry
