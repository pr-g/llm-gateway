from __future__ import annotations

import copy
import fnmatch
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .providers import ProviderSpec


PROTOCOLS = ("responses", "messages", "chat_completions")
PROTOCOL_ROUTES = {
    "responses": "/v1/responses",
    "messages": "/v1/messages",
    "chat_completions": "/v1/chat/completions",
}
ROUTE_PROTOCOLS = {
    route: protocol for protocol, route in PROTOCOL_ROUTES.items()
}
PROTOCOL_ALIASES = {
    "responses": "responses",
    "response": "responses",
    "messages": "messages",
    "message": "messages",
    "anthropic_messages": "messages",
    "chat": "chat_completions",
    "chat_completions": "chat_completions",
    "chat/completions": "chat_completions",
}


def normalize_protocol(value: object) -> str:
    key = str(value or "").strip().lower().replace("-", "_")
    return PROTOCOL_ALIASES.get(key, "")


def protocol_for_route(route: str) -> str:
    normalized = str(route or "").strip().rstrip("/")
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    return ROUTE_PROTOCOLS.get(normalized, "")


def route_for_protocol(protocol: str) -> str:
    return PROTOCOL_ROUTES.get(normalize_protocol(protocol), "")


def format_display_name(slug: str, raw_name: str | None = None) -> str:
    candidate = (raw_name or "").strip()
    if candidate and " " in candidate:
        return candidate.replace(" ", "-")
    return candidate or slug


def format_description(
    slug: str, raw_description: str | None = None, raw_name: str | None = None
) -> str:
    desc = (raw_description or "").strip()
    name = (raw_name or "").strip()
    if not desc or desc == slug or desc == name:
        label = name or slug
        return f"{label} coding model."
    return desc


def format_namespaced_display_name(display_prefix: str, display_name: str) -> str:
    prefix = display_prefix.strip()
    name = display_name.strip()
    if not prefix:
        return name
    if name.startswith(f"{prefix} · ") or name.startswith(f"{prefix}/"):
        return name
    return f"{prefix} · {name}" if name else prefix


def is_model_excluded(model_id: str, excluded_models: set[str]) -> bool:
    value = str(model_id or "").strip()
    if not value or not excluded_models:
        return False
    bare = value.split("/", 1)[1] if "/" in value else value
    return any(
        matches_model_pattern(pattern, value, bare)
        for pattern in excluded_models
        if str(pattern or "").strip()
    )


def expand_extra_model_aliases(
    item: dict[str, object],
    prefix_aliases: dict[str, str],
    display_prefix: str,
    hide_legacy: bool,
) -> list[dict[str, object]]:
    slug = str(item.get("slug") or "").strip()
    if not slug:
        return []
    original = copy.deepcopy(item)
    if not prefix_aliases:
        return [original]

    aliases: list[dict[str, object]] = []
    for exposed_prefix, target_prefix in prefix_aliases.items():
        if not exposed_prefix or slug.startswith(exposed_prefix):
            continue
        if target_prefix and not slug.startswith(target_prefix):
            continue
        rest = slug[len(target_prefix) :]
        if not rest:
            continue
        alias = copy.deepcopy(item)
        alias["slug"] = f"{exposed_prefix}{rest}"
        alias["display_name"] = format_namespaced_display_name(
            display_prefix, str(item.get("display_name") or rest)
        )
        alias["visibility"] = "list"
        aliases.append(alias)

    if not aliases:
        return [original]
    if hide_legacy:
        original["visibility"] = "hide"
        return [*aliases, original]
    return [original, *aliases]


def matches_model_pattern(
    pattern: str, canonical_model: str, bare_model: str = ""
) -> bool:
    pat = pattern.strip()
    if not pat:
        return False
    if pat == "*":
        return True
    if fnmatch.fnmatchcase(canonical_model, pat):
        return True
    if bare_model and fnmatch.fnmatchcase(bare_model, pat):
        return True
    return False


@dataclass
class RouteDecision:
    provider: ProviderSpec
    requested_model: str
    upstream_model: str
    canonical_model: str
    upstream_protocol: str = ""
    adapter: str = ""
    adapter_config: dict[str, Any] | None = None


def native_protocol_label(route: str) -> str:
    return protocol_for_route(route) or "unknown"


def public_endpoint_url(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
        hostname = parsed.hostname or ""
        if not hostname:
            return text
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        netloc = hostname + (f":{parsed.port}" if parsed.port else "")
        return urllib.parse.urlunsplit(
            (parsed.scheme, netloc, parsed.path, "", "")
        )
    except Exception:
        return text


def resolve_provider_protocol(
    provider: ProviderSpec,
    canonical_model: str,
    route: str,
) -> tuple[str, str, dict[str, Any] | None] | None:
    inbound = protocol_for_route(route)
    if not inbound:
        return None
    bare_model = (
        canonical_model.split("/", 1)[1]
        if "/" in canonical_model
        else canonical_model
    )
    if provider.protocols_configured:
        native = provider.native_protocols_for_model(
            canonical_model, bare_model
        )
        if inbound in native:
            return inbound, "", None
        if inbound == "responses":
            adapter = provider.adapter_for_model(
                "responses_via_chat_v1", canonical_model, bare_model
            )
            if adapter is not None and "chat_completions" in native:
                return "chat_completions", "responses_via_chat_v1", adapter
        return None

    if route == "/v1/responses" and provider.responses_mode == "via_chat_completions":
        adapter = provider.adapter_for_model(
            "responses_via_chat_v1", canonical_model, bare_model
        )
        if adapter is not None:
            return "chat_completions", "responses_via_chat_v1", adapter
    return inbound, "", None
