"""Per-provider adapters for vendor model metadata fields."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .constants import REASONING_LEVEL_DESCRIPTIONS

Limits = tuple[int | None, int | None]
METADATA_FIELD_TARGETS: tuple[str, ...] = (
    "context_window",
    "max_context_window",
    "max_output_tokens",
    "supported_reasoning_levels",
    "default_reasoning_level",
)
MetadataFieldMap = dict[str, tuple[str, ...]]


def positive_int(value: Any) -> int | None:
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    ):
        return value
    return None


def _first_int(source: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = positive_int(source.get(key))
        if value is not None:
            return value
    return None


def _path_value(source: dict[str, Any], path: str) -> Any:
    current: Any = source
    for part in str(path).split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def normalize_metadata_fields(raw: object) -> MetadataFieldMap:
    result: dict[str, tuple[str, ...]] = {}
    if not isinstance(raw, dict):
        return result
    for raw_key, raw_paths in raw.items():
        key = str(raw_key or "").strip()
        if key not in METADATA_FIELD_TARGETS:
            continue
        if isinstance(raw_paths, str):
            paths = [raw_paths]
        elif isinstance(raw_paths, list):
            paths = [str(item) for item in raw_paths]
        else:
            continue
        cleaned = tuple(
            path.strip() for path in paths if path.strip()
        )
        if cleaned:
            result[key] = cleaned
    return result


def _first_configured(
    source: dict[str, Any], field_map: MetadataFieldMap | None, key: str
) -> Any:
    if not field_map:
        return None
    for path in field_map.get(key, ()):
        value = _path_value(source, path)
        if value not in (None, "", [], {}):
            return value
    return None


def normalize_reasoning_levels(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    levels: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, str):
            effort = item.strip().lower()
            description = REASONING_LEVEL_DESCRIPTIONS.get(effort, "")
        elif isinstance(item, dict):
            effort = str(item.get("effort") or "").strip().lower()
            description = str(
                item.get("description")
                or REASONING_LEVEL_DESCRIPTIONS.get(effort, "")
            ).strip()
        else:
            continue
        if not effort or effort in seen:
            continue
        seen.add(effort)
        levels.append({"effort": effort, "description": description})
    return levels


def apply_reasoning_metadata(
    entry: dict[str, Any],
    field_map: MetadataFieldMap | None = None,
) -> None:
    raw_levels = entry.get("supported_reasoning_levels")
    has_levels = "supported_reasoning_levels" in entry
    if raw_levels in (None, "", [], {}):
        raw_levels = _first_configured(
            entry, field_map, "supported_reasoning_levels"
        )
    if raw_levels is None:
        effort = entry.get("effort")
        if isinstance(effort, dict):
            raw_levels = effort.get("supported_levels")
    levels = normalize_reasoning_levels(raw_levels)
    if levels:
        entry["supported_reasoning_levels"] = levels
    elif has_levels:
        entry["supported_reasoning_levels"] = []
    default_level = entry.get("default_reasoning_level")
    if default_level in (None, ""):
        default_level = _first_configured(
            entry, field_map, "default_reasoning_level"
        )
    if default_level is None:
        effort = entry.get("effort")
        if isinstance(effort, dict):
            default_level = effort.get("default_level")
    if isinstance(default_level, str) and default_level.strip():
        entry["default_reasoning_level"] = default_level.strip().lower()
    else:
        entry.pop("default_reasoning_level", None)
    entry.pop("effort", None)


def _canonical(item: dict[str, Any]) -> Limits:
    return (
        _first_int(item, ("context_window", "max_context_window")),
        _first_int(item, ("max_output_tokens",)),
    )


def _anthropic(item: dict[str, Any]) -> Limits:
    return (
        positive_int(item.get("max_input_tokens")),
        positive_int(item.get("max_tokens")),
    )


def _gemini(item: dict[str, Any]) -> Limits:
    return (
        _first_int(item, ("inputTokenLimit", "input_token_limit")),
        _first_int(item, ("outputTokenLimit", "output_token_limit")),
    )


def _openrouter(item: dict[str, Any]) -> Limits:
    top_provider = item.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context = _first_int(item, ("context_length",)) or positive_int(
        top_provider.get("context_length")
    )
    output = _first_int(item, ("max_completion_tokens",)) or positive_int(
        top_provider.get("max_completion_tokens")
    )
    return context, output


def _mistral(item: dict[str, Any]) -> Limits:
    return positive_int(item.get("max_context_length")), None


def _together(item: dict[str, Any]) -> Limits:
    return positive_int(item.get("context_length")), None


def _cohere(item: dict[str, Any]) -> Limits:
    return positive_int(item.get("context_length")), None


def _fireworks(item: dict[str, Any]) -> Limits:
    return positive_int(item.get("contextLength")), None


def _xai(item: dict[str, Any]) -> Limits:
    return positive_int(item.get("max_prompt_length")), None


ADAPTERS: dict[str, Callable[[dict[str, Any]], Limits]] = {
    "canonical": _canonical,
    "openai": _canonical,
    "deepseek": _canonical,
    "anthropic": _anthropic,
    "gemini": _gemini,
    "openrouter": _openrouter,
    "mistral": _mistral,
    "together": _together,
    "cohere": _cohere,
    "fireworks": _fireworks,
    "xai": _xai,
}

AUTO_ADAPTER_ORDER: tuple[str, ...] = (
    "canonical",
    "openrouter",
    "gemini",
    "anthropic",
    "mistral",
    "together",
    "cohere",
    "fireworks",
    "xai",
)


def resolve_adapter_name(configured: object, provider_id: str = "") -> str:
    name = str(configured or "").strip().lower()
    if name in ADAPTERS or name == "auto":
        return name
    provider_name = str(provider_id or "").strip().lower()
    if provider_name in ADAPTERS:
        return provider_name
    return "auto"


def extract_model_limits(
    item: dict[str, Any],
    adapter: str = "auto",
    field_map: MetadataFieldMap | None = None,
) -> Limits:
    canonical_context = _first_int(
        item, ("context_window", "max_context_window")
    )
    canonical_output = _first_int(item, ("max_output_tokens",))
    configured_context: int | None = None
    if field_map and canonical_context is None:
        for key in ("context_window", "max_context_window"):
            for path in field_map.get(key, ()):
                configured_context = positive_int(
                    _path_value(item, path)
                )
                if configured_context is not None:
                    break
            if configured_context is not None:
                break
    configured_output: int | None = None
    if field_map and canonical_output is None:
        for path in field_map.get("max_output_tokens", ()):
            configured_output = positive_int(_path_value(item, path))
            if configured_output is not None:
                break
    if adapter != "auto" and adapter in ADAPTERS:
        context, output = ADAPTERS[adapter](item)
    else:
        context = None
        output = None
        for name in AUTO_ADAPTER_ORDER:
            item_context, item_output = ADAPTERS[name](item)
            if context is None and item_context is not None:
                context = item_context
            if output is None and item_output is not None:
                output = item_output
            if context is not None and output is not None:
                break
    if canonical_context is not None:
        context = canonical_context
    elif configured_context is not None:
        context = configured_context
    if canonical_output is not None:
        output = canonical_output
    elif configured_output is not None:
        output = configured_output
    return context, output


def apply_model_metadata(
    entry: dict[str, Any],
    adapter: str = "auto",
    field_map: MetadataFieldMap | None = None,
) -> None:
    context, output = extract_model_limits(entry, adapter, field_map)
    if context is not None:
        if positive_int(entry.get("context_window")) is None:
            entry["context_window"] = context
        if positive_int(entry.get("max_context_window")) is None:
            entry["max_context_window"] = context
    if output is not None and positive_int(
        entry.get("max_output_tokens")
    ) is None:
        entry["max_output_tokens"] = output
    apply_reasoning_metadata(entry, field_map)
