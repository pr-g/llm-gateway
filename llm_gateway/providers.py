from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model_metadata import (
    apply_model_metadata,
    normalize_metadata_fields,
    normalize_reasoning_levels,
    positive_int,
    resolve_adapter_name,
)
from .reasoning import (
    ReasoningProfile,
    build_reasoning_profile_registry,
    resolve_reasoning_profile,
)
from .routing import matches_model_pattern, normalize_protocol


_ENV_FILE_CACHE: dict[str, Any] = {"mtime": None, "values": {}}

def _lookup_env_value(name: str) -> str:
    value = str(os.environ.get(name) or "").strip()
    if value:
        return value
    env_path = Path.home() / ".config" / "llm-gateway" / "env"
    try:
        if not env_path.is_file():
            return ""
        mtime = env_path.stat().st_mtime
        if _ENV_FILE_CACHE["mtime"] != mtime:
            parsed: dict[str, str] = {}
            for line in env_path.read_text(encoding="utf-8").splitlines():
                text = line.strip()
                if not text or text.startswith("#") or "=" not in text:
                    continue
                key, raw_val = text.split("=", 1)
                key = key.strip()
                val = raw_val.strip().strip('"').strip("'")
                if key:
                    parsed[key] = val
            _ENV_FILE_CACHE["mtime"] = mtime
            _ENV_FILE_CACHE["values"] = parsed
        return str(_ENV_FILE_CACHE["values"].get(name) or "").strip()
    except Exception:
        return ""


@dataclass
class ProviderSpec:
    id: str
    display_name: str
    kind: str
    prefix: str = ""
    base_url: str = ""
    bearer_token: str = ""
    api_key_env: str = ""
    model_prefixes: list[str] = field(default_factory=list)
    model_prefix_aliases: dict[str, str] = field(default_factory=dict)
    catalog_url: str = ""
    models_url: str = ""
    strip_prefix: bool = False
    timeout_sec: float = 5.0
    endpoints: dict[str, str] = field(default_factory=dict)
    responses_mode: str = "native"  # "native" | "via_chat_completions"
    native_protocols: list[str] = field(default_factory=lambda: ["responses"])
    protocols_configured: bool = False
    protocol_models: dict[str, list[str]] = field(default_factory=dict)
    model_protocols: dict[str, list[str]] = field(default_factory=dict)
    protocol_auth: dict[str, str] = field(default_factory=dict)
    adapters: dict[str, dict[str, Any]] = field(default_factory=dict)
    anthropic_auth_header: str = ""  # "" | "x-api-key" | "Authorization"
    static_models: list[dict[str, Any]] = field(default_factory=list)
    model_defaults: dict[str, Any] = field(default_factory=dict)
    model_metadata_adapter: str = "auto"
    model_metadata_fields: dict[str, tuple[str, ...]] = field(
        default_factory=dict
    )
    reasoning_profile: ReasoningProfile = field(
        default_factory=lambda: resolve_reasoning_profile("generic")
    )
    reasoning_profiles: dict[str, ReasoningProfile] = field(
        default_factory=dict
    )
    extra_headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True

    def reasoning_profile_for(
        self, adapter_profile: object = None
    ) -> ReasoningProfile:
        if adapter_profile not in (None, ""):
            return resolve_reasoning_profile(
                adapter_profile, self.reasoning_profiles
            )
        return self.reasoning_profile

    def resolve_token(self) -> str:
        if self.bearer_token:
            return self.bearer_token
        if self.api_key_env:
            return _lookup_env_value(self.api_key_env)
        return ""

    def all_match_prefixes(self) -> list[str]:
        prefixes: list[str] = []
        if self.prefix and self.prefix not in prefixes:
            prefixes.append(self.prefix)
        for prefix in self.model_prefixes:
            if prefix and prefix not in prefixes:
                prefixes.append(prefix)
        for exposed in self.model_prefix_aliases:
            if exposed and exposed not in prefixes:
                prefixes.append(exposed)
        return prefixes

    def endpoint_url(self, route: str) -> str:
        route_key = route.lstrip("/")
        short_key = route_key[3:] if route_key.startswith("v1/") else route_key
        key_aliases = {
            "responses": ("responses", "/v1/responses"),
            "messages": ("messages", "/v1/messages"),
            "chat/completions": (
                "chat_completions",
                "chat/completions",
                "/v1/chat/completions",
            ),
            "models": ("models", "/v1/models"),
        }
        for key in key_aliases.get(short_key, (short_key, route)):
            configured = str(self.endpoints.get(key) or "").strip()
            if configured:
                if configured.startswith(("http://", "https://")):
                    return configured
                base = self.base_url.rstrip("/")
                relative = configured.lstrip("/")
                if base.endswith("/v1") and relative.startswith("v1/"):
                    relative = relative[3:]
                if base:
                    return f"{base}/{relative}"
                return configured

        base = self.base_url.rstrip("/")
        if not base:
            return ""
        suffix = route if route.startswith("/") else f"/{route}"
        if base.endswith("/v1") and suffix.startswith("/v1/"):
            suffix = suffix[3:]
        return f"{base}{suffix}"

    def rewrite_model(self, model: object) -> str:
        model_name = str(model or "").strip()
        if not model_name:
            return model_name
        for exposed, target in sorted(
            self.model_prefix_aliases.items(), key=lambda pair: -len(pair[0])
        ):
            if exposed and model_name.startswith(exposed):
                return f"{target}{model_name[len(exposed) :]}"
        if self.strip_prefix:
            candidates = sorted(self.all_match_prefixes(), key=len, reverse=True)
            for prefix in candidates:
                if prefix and model_name.startswith(prefix):
                    return model_name[len(prefix) :]
        return model_name

    def canonical_model_name(
        self, raw_model: object, upstream_model: object = ""
    ) -> str:
        raw = str(raw_model or "").strip()
        upstream = str(upstream_model or "").strip()
        preferred_prefix = self.prefix
        if not preferred_prefix and self.model_prefix_aliases:
            preferred_prefix = next(iter(self.model_prefix_aliases.keys()), "")
        if not preferred_prefix:
            preferred_prefix = f"{self.id}/"

        if raw.startswith(preferred_prefix):
            return raw

        for exposed, target in sorted(
            self.model_prefix_aliases.items(), key=lambda pair: -len(pair[0])
        ):
            if target and raw.startswith(target):
                return f"{exposed}{raw[len(target) :]}"
            if target and upstream.startswith(target):
                return f"{exposed}{upstream[len(target) :]}"

        base_name = upstream or raw
        for prefix in sorted(self.all_match_prefixes(), key=len, reverse=True):
            if prefix and base_name.startswith(prefix):
                base_name = base_name[len(prefix) :]
                break
        if not base_name:
            return preferred_prefix.rstrip("/")
        return f"{preferred_prefix}{base_name}"

    def native_protocols_for_model(
        self, canonical_model: str, bare_model: str = ""
    ) -> list[str]:
        protocols = list(self.native_protocols)
        overridden = False
        for pattern, override in self.model_protocols.items():
            if matches_model_pattern(pattern, canonical_model, bare_model):
                protocols = list(override)
                overridden = True
                break
        if self.protocol_models and not overridden:
            filtered: list[str] = []
            for protocol in protocols:
                patterns = self.protocol_models.get(protocol) or []
                if not patterns or any(
                    matches_model_pattern(pattern, canonical_model, bare_model)
                    for pattern in patterns
                ):
                    filtered.append(protocol)
            protocols = filtered
        return protocols

    def adapter_for_model(
        self, name: str, canonical_model: str, bare_model: str = ""
    ) -> dict[str, Any] | None:
        adapter = self.adapters.get(name)
        if not isinstance(adapter, dict) or adapter.get("enabled", True) is False:
            return None
        patterns = [
            str(item)
            for item in (adapter.get("models") or [])
            if str(item).strip()
        ]
        if patterns and not any(
            matches_model_pattern(pattern, canonical_model, bare_model)
            for pattern in patterns
        ):
            return None
        return adapter


def _parse_pattern_list(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _parse_protocol_list(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        protocol = normalize_protocol(item)
        if protocol and protocol not in result:
            result.append(protocol)
    return result


def _normalize_auth_mode(value: object) -> str:
    key = str(value or "").strip().lower().replace("_", "-")
    if key in ("x-api-key", "api-key", "anthropic"):
        return "x-api-key"
    if key in ("authorization", "bearer", "openai"):
        return "Authorization"
    if key == "both":
        return "both"
    return str(value or "").strip()


def _parse_static_models(raw_models: object) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(raw_models, list):
        return result
    for item in raw_models:
        if isinstance(item, str):
            model_id = item.strip()
            if model_id:
                result.append({"id": model_id})
        elif isinstance(item, dict):
            model_id = str(item.get("id") or item.get("slug") or "").strip()
            if model_id:
                normalized = copy.deepcopy(item)
                normalized["id"] = model_id
                result.append(normalized)
    return result


MODEL_DEFAULT_FIELDS: tuple[str, ...] = (
    "context_window",
    "max_context_window",
    "max_output_tokens",
)

def _parse_model_defaults(raw_defaults: object) -> dict[str, Any]:
    defaults: dict[str, Any] = {}
    if not isinstance(raw_defaults, dict):
        return defaults
    for key in MODEL_DEFAULT_FIELDS:
        normalized = positive_int(raw_defaults.get(key))
        if normalized is not None:
            defaults[key] = normalized
    raw_levels = raw_defaults.get("reasoning_levels")
    if raw_levels is None:
        raw_levels = raw_defaults.get("supported_reasoning_levels")
    levels = normalize_reasoning_levels(raw_levels)
    requested_default = str(
        raw_defaults.get("default_reasoning_level") or ""
    ).strip().lower()
    if levels:
        defaults["supported_reasoning_levels"] = levels
        efforts = [item["effort"] for item in levels]
        if requested_default in efforts:
            defaults["default_reasoning_level"] = requested_default
        elif "high" in efforts:
            defaults["default_reasoning_level"] = "high"
        else:
            defaults["default_reasoning_level"] = efforts[0]
    elif requested_default:
        defaults["default_reasoning_level"] = requested_default
    return defaults


def apply_provider_model_defaults(
    provider: ProviderSpec, entries: list[dict[str, Any]]
) -> None:
    defaults = provider.model_defaults
    if not defaults:
        return
    for entry in entries:
        has_context = "context_window" in entry
        has_max_context = "max_context_window" in entry
        if not has_context and not has_max_context:
            context = defaults.get("context_window")
            if context is not None:
                entry["context_window"] = context
                entry["max_context_window"] = defaults.get(
                    "max_context_window", context
                )
            elif "max_context_window" in defaults:
                entry["max_context_window"] = defaults["max_context_window"]
        elif has_context and not has_max_context:
            entry["max_context_window"] = entry["context_window"]
        elif has_max_context and not has_context:
            entry["context_window"] = entry["max_context_window"]
        if (
            "max_output_tokens" not in entry
            and "max_output_tokens" in defaults
        ):
            entry["max_output_tokens"] = defaults["max_output_tokens"]
        levels = entry.get("supported_reasoning_levels")
        if (
            not isinstance(levels, list) or not levels
        ) and "supported_reasoning_levels" in defaults:
            entry["supported_reasoning_levels"] = copy.deepcopy(
                defaults["supported_reasoning_levels"]
            )
        if (
            not entry.get("default_reasoning_level")
            and "default_reasoning_level" in defaults
        ):
            default_level = defaults["default_reasoning_level"]
            compatible = True
            existing_levels = entry.get("supported_reasoning_levels")
            if isinstance(existing_levels, list) and existing_levels:
                efforts = {
                    str(item.get("effort") or "").strip().lower()
                    for item in existing_levels
                    if isinstance(item, dict)
                }
                if efforts and default_level not in efforts:
                    compatible = False
            if compatible:
                entry["default_reasoning_level"] = default_level


def parse_provider_dict(
    item: dict[str, Any],
    reasoning_profiles: dict[str, Any] | None = None,
) -> ProviderSpec | None:
    if not isinstance(item, dict):
        return None
    if item.get("enabled") is False:
        return None
    kind = "http"

    provider_id = str(item.get("id") or item.get("name") or "").strip()
    if not provider_id:
        provider_id = "upstream"

    profile_registry = build_reasoning_profile_registry(reasoning_profiles)
    raw_reasoning_profile = item.get("reasoning_profile")
    if raw_reasoning_profile in (None, ""):
        raw_reasoning_profile = (
            provider_id if provider_id in profile_registry else "generic"
        )
    provider_reasoning_profile = resolve_reasoning_profile(
        raw_reasoning_profile, profile_registry
    )

    base_url = str(item.get("base_url") or "").strip().rstrip("/")
    endpoints_raw = item.get("endpoints")
    endpoints: dict[str, str] = {}
    if isinstance(endpoints_raw, dict):
        for key, value in endpoints_raw.items():
            url_text = str(value or "").strip()
            if url_text:
                endpoints[str(key).strip()] = url_text

    if not base_url and not endpoints:
        return None

    responses_mode = str(item.get("responses_mode") or "native").strip().lower()
    if responses_mode not in ("native", "via_chat_completions"):
        responses_mode = "native"

    protocols_raw = item.get("protocols")
    protocols_configured = protocols_raw is not None
    native_protocols: list[str] = []
    protocol_models: dict[str, list[str]] = {}
    protocol_auth: dict[str, str] = {}
    if isinstance(protocols_raw, dict):
        for raw_name, raw_config in protocols_raw.items():
            protocol = normalize_protocol(raw_name)
            if not protocol or raw_config is False:
                continue
            if isinstance(raw_config, str):
                config = {"endpoint": raw_config}
            else:
                config = raw_config if isinstance(raw_config, dict) else {}
            if config.get("enabled") is False:
                continue
            if protocol not in native_protocols:
                native_protocols.append(protocol)
            endpoint = str(
                config.get("endpoint") or config.get("url") or ""
            ).strip()
            if endpoint:
                endpoints[protocol] = endpoint
            models = _parse_pattern_list(config.get("models"))
            if models:
                protocol_models[protocol] = models
            auth_mode = _normalize_auth_mode(
                config.get("auth")
                or config.get("auth_header")
                or config.get("authentication")
            )
            if auth_mode:
                protocol_auth[protocol] = auth_mode
    elif isinstance(protocols_raw, list):
        native_protocols = _parse_protocol_list(protocols_raw)
    if not protocols_configured:
        native_protocols = (
            ["chat_completions"]
            if responses_mode == "via_chat_completions"
            else ["responses"]
        )

    model_protocols: dict[str, list[str]] = {}
    raw_model_protocols = item.get("model_protocols")
    if isinstance(raw_model_protocols, dict):
        for pattern, value in raw_model_protocols.items():
            protocols = _parse_protocol_list(value)
            if str(pattern).strip() and protocols:
                model_protocols[str(pattern).strip()] = protocols
    if model_protocols:
        protocols_configured = True

    adapters: dict[str, dict[str, Any]] = {}
    explicit_adapters: set[str] = set()
    raw_adapters = item.get("adapters")
    if isinstance(raw_adapters, dict):
        adapter_items = list(raw_adapters.items())
    elif isinstance(raw_adapters, list):
        adapter_items = [(name, {}) for name in raw_adapters]
    else:
        adapter_items = []
    for raw_name, raw_config in adapter_items:
        name = str(raw_name or "").strip()
        if name in ("via_chat_completions", "responses_via_chat"):
            name = "responses_via_chat_v1"
        if not name:
            continue
        explicit_adapters.add(name)
        if raw_config is False:
            continue
        config = copy.deepcopy(raw_config) if isinstance(raw_config, dict) else {}
        if config.get("enabled") is False:
            continue
        config["enabled"] = True
        config["models"] = _parse_pattern_list(config.get("models"))
        adapters[name] = config
    if (
        responses_mode == "via_chat_completions"
        and "responses_via_chat_v1" not in explicit_adapters
        and "responses_via_chat_v1" not in adapters
    ):
        adapters["responses_via_chat_v1"] = {
            "enabled": True,
            "models": [],
            "profile": raw_reasoning_profile,
            "legacy": True,
        }

    raw_metadata = item.get("model_metadata")
    raw_metadata_fields = item.get("model_metadata_fields")
    raw_metadata_adapter = item.get("model_metadata_adapter")
    if isinstance(raw_metadata, dict):
        if raw_metadata_adapter in (None, ""):
            raw_metadata_adapter = (
                raw_metadata.get("adapter")
                or raw_metadata.get("name")
            )
        if raw_metadata_fields is None:
            raw_metadata_fields = (
                raw_metadata.get("fields")
                or raw_metadata.get("field_map")
            )
    if isinstance(raw_metadata_adapter, dict):
        if raw_metadata_fields is None:
            raw_metadata_fields = (
                raw_metadata_adapter.get("fields")
                or raw_metadata_adapter.get("field_map")
            )
        raw_metadata_adapter = (
            raw_metadata_adapter.get("adapter")
            or raw_metadata_adapter.get("name")
        )
    metadata_fields = normalize_metadata_fields(raw_metadata_fields)

    prefix = str(item.get("prefix") or "").strip()
    prefixes = [
        str(value).strip()
        for value in (item.get("model_prefixes") or [])
        if str(value).strip()
    ]
    prefix_aliases: dict[str, str] = {}
    raw_aliases = item.get("model_prefix_aliases")
    if raw_aliases is None:
        raw_aliases = item.get("model_aliases")
    if isinstance(raw_aliases, dict):
        for exposed, target in raw_aliases.items():
            exposed_text = str(exposed).strip()
            target_text = "" if target is None else str(target)
            if exposed_text:
                prefix_aliases[exposed_text] = target_text

    if not prefix:
        if prefix_aliases:
            prefix = next(iter(prefix_aliases.keys()))
        elif not prefixes:
            prefix = f"{provider_id}/"

    if (
        prefix
        and prefix not in prefixes
        and prefix not in prefix_aliases
    ):
        prefixes.append(prefix)

    token = str(item.get("api_key") or item.get("bearer_token") or "").strip()
    api_key_env = str(
        item.get("api_key_env") or item.get("token_env") or ""
    ).strip()
    display_name = (
        str(
            item.get("display_name")
            or item.get("display_prefix")
            or provider_id.title()
        ).strip()
        or provider_id.title()
    )
    default_strip = bool(prefix and not prefix_aliases)
    strip_prefix = bool(item.get("strip_prefix", default_strip))

    extra_headers: dict[str, str] = {}
    raw_headers = item.get("headers")
    if isinstance(raw_headers, dict):
        for key, value in raw_headers.items():
            if str(key).strip() and value is not None:
                extra_headers[str(key).strip()] = str(value)

    return ProviderSpec(
        id=provider_id,
        display_name=display_name,
        kind=kind,
        prefix=prefix,
        base_url=base_url,
        bearer_token=token,
        api_key_env=api_key_env,
        model_prefixes=prefixes,
        model_prefix_aliases=prefix_aliases,
        catalog_url=str(item.get("catalog_url") or "").strip(),
        models_url=str(item.get("models_url") or "").strip(),
        strip_prefix=strip_prefix,
        timeout_sec=float(item.get("timeout_sec", 5) or 5),
        endpoints=endpoints,
        responses_mode=responses_mode,
        native_protocols=native_protocols,
        protocols_configured=protocols_configured,
        protocol_models=protocol_models,
        model_protocols=model_protocols,
        protocol_auth=protocol_auth,
        adapters=adapters,
        anthropic_auth_header=str(
            item.get("anthropic_auth_header") or ""
        ).strip(),
        static_models=_parse_static_models(item.get("models")),
        model_defaults=_parse_model_defaults(item.get("model_defaults")),
        model_metadata_adapter=resolve_adapter_name(
            raw_metadata_adapter, provider_id
        ),
        model_metadata_fields=metadata_fields,
        reasoning_profile=provider_reasoning_profile,
        reasoning_profiles=profile_registry,
        extra_headers=extra_headers,
        enabled=True,
    )


def build_static_provider_catalog_entries(
    provider: ProviderSpec,
    discovered_models: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    prefix = provider.prefix or (
        next(iter(provider.model_prefix_aliases.keys()), f"{provider.id}/")
    )
    discovered_by_id: dict[str, dict[str, Any]] = {}
    discovered_order: list[str] = []
    for item in discovered_models or []:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or item.get("slug") or "").strip()
        if not raw_id:
            continue
        model_id = (
            raw_id[len(prefix) :]
            if prefix and raw_id.startswith(prefix)
            else raw_id
        )
        if not model_id:
            continue
        if model_id not in discovered_by_id:
            discovered_order.append(model_id)
            discovered_by_id[model_id] = item

    static_by_id: dict[str, dict[str, Any]] = {}
    static_order: list[str] = []
    for raw_item in provider.static_models:
        raw_id = str(raw_item.get("id") or "").strip()
        if not raw_id:
            continue
        model_id = (
            raw_id[len(prefix) :]
            if prefix and raw_id.startswith(prefix)
            else raw_id
        )
        if not model_id or model_id in static_by_id:
            continue
        static_by_id[model_id] = raw_item
        static_order.append(model_id)

    def build_entry(
        model_id: str, static_item: dict[str, Any] | None
    ) -> dict[str, Any]:
        raw_discovered = discovered_by_id.get(model_id, {})
        discovered = copy.deepcopy(raw_discovered)
        apply_model_metadata(
            discovered,
            provider.model_metadata_adapter,
            provider.model_metadata_fields,
        )
        entry = copy.deepcopy(static_item or {})
        apply_model_metadata(
            entry,
            provider.model_metadata_adapter,
            provider.model_metadata_fields,
        )
        for key, value in discovered.items():
            if key in (
                "id",
                "slug",
                "visibility",
                "priority",
                "display_name",
                "description",
            ):
                continue
            if value is None or value == "" or value == []:
                continue
            entry[key] = copy.deepcopy(value)
        for key in ("id", "slug", "visibility", "priority"):
            entry.pop(key, None)
        slug = f"{prefix}{model_id}" if prefix else model_id
        raw_display = str(
            raw_discovered.get("display_name")
            or (static_item or {}).get("display_name")
            or model_id
        ).strip()
        entry["slug"] = slug
        entry["display_name"] = slug
        entry["description"] = str(
            raw_discovered.get("description")
            or (static_item or {}).get("description")
            or f"{raw_display} model via {provider.display_name}."
        )
        entry["visibility"] = str(
            raw_discovered.get("visibility")
            or (static_item or {}).get("visibility")
            or "list"
        )
        return entry

    items: list[dict[str, Any]] = []
    if discovered_by_id:
        model_ids = discovered_order
    else:
        model_ids = static_order
    for model_id in model_ids:
        items.append(build_entry(model_id, static_by_id.get(model_id)))
    return items
