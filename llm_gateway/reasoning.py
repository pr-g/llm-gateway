"""Protocol-neutral reasoning effort compatibility helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


GENERIC_REASONING_EFFORT_MAP: dict[str, str] = {
    "none": "none",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
}

DEEPSEEK_REASONING_EFFORT_MAP: dict[str, str] = {
    "none": "none",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
    "ultra": "max",
}


@dataclass(frozen=True)
class ReasoningProfile:
    name: str = "generic"
    effort_map: dict[str, str] = field(
        default_factory=lambda: dict(GENERIC_REASONING_EFFORT_MAP)
    )
    preserve_unknown_effort: bool = False
    reasoning_content: bool = False
    default_effort: str = ""


BUILTIN_REASONING_PROFILES: dict[str, ReasoningProfile] = {
    "generic": ReasoningProfile(
        name="generic",
        effort_map=dict(GENERIC_REASONING_EFFORT_MAP),
    ),
    "deepseek": ReasoningProfile(
        name="deepseek",
        effort_map=dict(DEEPSEEK_REASONING_EFFORT_MAP),
        reasoning_content=True,
    ),
}


def normalize_effort_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key or "").strip().lower()
        mapped = str(raw_value or "").strip().lower()
        if key and mapped:
            result[key] = mapped
    return result


def normalize_default_effort(value: object) -> str:
    return str(value or "").strip().lower()


def _profile_from_dict(
    raw: dict[str, Any],
    name: str = "custom",
    registry: dict[str, ReasoningProfile] | None = None,
) -> ReasoningProfile:
    base = resolve_reasoning_profile(
        raw.get("base") or "generic", registry
    )
    effort_map = dict(base.effort_map)
    effort_map.update(normalize_effort_map(raw.get("effort_map")))
    preserve = raw.get(
        "preserve_unknown_effort", base.preserve_unknown_effort
    )
    reasoning_content = raw.get(
        "reasoning_content", base.reasoning_content
    )
    default_effort = normalize_default_effort(
        raw.get("default_effort", base.default_effort)
    )
    return ReasoningProfile(
        name=name,
        effort_map=effort_map,
        preserve_unknown_effort=bool(preserve),
        reasoning_content=bool(reasoning_content),
        default_effort=default_effort,
    )


def build_reasoning_profile_registry(
    raw_profiles: object,
) -> dict[str, ReasoningProfile]:
    registry = dict(BUILTIN_REASONING_PROFILES)
    if not isinstance(raw_profiles, dict):
        return registry
    pending: dict[str, dict[str, Any]] = {}
    for raw_name, raw_config in raw_profiles.items():
        name = str(raw_name or "").strip().lower()
        if (
            not name
            or name in BUILTIN_REASONING_PROFILES
            or not isinstance(raw_config, dict)
        ):
            continue
        pending[name] = raw_config
    for _ in range(len(pending) + 1):
        progressed = False
        for name in list(pending):
            raw_config = pending[name]
            base_name = str(
                raw_config.get("base") or "generic"
            ).strip().lower()
            if base_name in registry:
                registry[name] = _profile_from_dict(
                    raw_config, name, registry
                )
                del pending[name]
                progressed = True
        if not progressed:
            break
    for name, raw_config in pending.items():
        registry[name] = _profile_from_dict(raw_config, name, registry)
    return registry


def resolve_reasoning_profile(
    profile: object,
    registry: dict[str, ReasoningProfile] | None = None,
) -> ReasoningProfile:
    if isinstance(profile, ReasoningProfile):
        return profile
    if isinstance(profile, dict):
        return _profile_from_dict(profile, registry=registry)
    name = str(profile or "").strip().lower()
    if name:
        if registry and name in registry:
            return registry[name]
        if name in BUILTIN_REASONING_PROFILES:
            return BUILTIN_REASONING_PROFILES[name]
    return BUILTIN_REASONING_PROFILES["generic"]


def resolve_adapter_profile(
    adapter_profile: object,
    provider_profile: object = None,
    registry: dict[str, ReasoningProfile] | None = None,
) -> ReasoningProfile:
    if adapter_profile not in (None, ""):
        return resolve_reasoning_profile(adapter_profile, registry)
    if provider_profile not in (None, ""):
        return resolve_reasoning_profile(provider_profile, registry)
    return BUILTIN_REASONING_PROFILES["generic"]


def extract_reasoning_effort(payload: dict[str, Any]) -> str:
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = str(reasoning.get("effort") or "").strip().lower()
        if effort:
            return effort
    effort = str(payload.get("reasoning_effort") or "").strip().lower()
    if effort:
        return effort
    output_config = payload.get("output_config")
    if isinstance(output_config, dict):
        effort = str(output_config.get("effort") or "").strip().lower()
        if effort:
            return effort
    return ""


def normalize_reasoning_effort(
    effort: object,
    profile: object = "generic",
    registry: dict[str, ReasoningProfile] | None = None,
) -> str:
    raw = str(effort or "").strip().lower()
    if not raw:
        return ""
    resolved = resolve_reasoning_profile(profile, registry)
    mapped = resolved.effort_map.get(raw)
    if mapped:
        return mapped
    if resolved.preserve_unknown_effort:
        return raw
    return ""
