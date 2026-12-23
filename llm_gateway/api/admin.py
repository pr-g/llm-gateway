"""Non-sensitive admin overview payload builder."""

from __future__ import annotations

from typing import Any

from ..catalog import CatalogSyncer
from ..config import Config
from ..constants import LOG
from ..model_metadata import normalize_reasoning_levels, positive_int
from ..pricing import describe_pricing_rules
from ..protocols.registry import adapters_for_inbound
from ..routing import (
    is_model_excluded,
    public_endpoint_url,
    route_for_protocol,
)
from ..stats import StatsStore


def build_admin_overview(
    config: Config,
    syncer: CatalogSyncer,
    stats: StatsStore,
) -> dict[str, Any]:
    catalog, catalog_updated_at = syncer.snapshot()
    catalog_error = ""
    if catalog is None:
        try:
            catalog = syncer.sync(force=False)
            _, catalog_updated_at = syncer.snapshot()
        except Exception as exc:
            LOG.warning("admin catalog snapshot failed", exc_info=True)
            catalog_error = str(exc)
            catalog = {"models": []}

    raw_models = catalog.get("models") if isinstance(catalog, dict) else []
    if not isinstance(raw_models, list):
        raw_models = []
    else:
        raw_models = list(raw_models)
    seen_slugs = {
        str(item.get("slug") or "").strip()
        for item in raw_models
        if isinstance(item, dict)
    }
    try:
        for item in syncer.all_provider_models(force=False):
            if not isinstance(item, dict):
                continue
            slug = str(item.get("slug") or "").strip()
            if slug and slug not in seen_slugs:
                raw_models.append(item)
                seen_slugs.add(slug)
    except Exception:
        LOG.warning("admin provider model snapshot failed", exc_info=True)
    models: list[dict[str, Any]] = []
    provider_model_counts: dict[str, int] = {}
    for raw_model in raw_models:
        if not isinstance(raw_model, dict):
            continue
        slug = str(raw_model.get("slug") or "").strip()
        if not slug:
            continue
        provider = config.match_provider(slug)
        if provider is None:
            continue
        bare_model = slug.split("/", 1)[1] if "/" in slug else slug
        price = stats.pricing.lookup(provider.id, slug, bare_model)
        pricing_payload = None
        if price is not None:
            adapter = price.adapter.describe()
            rules = list(price.rate.rules)
            rule_summary_zh = describe_pricing_rules(rules, "zh")
            rule_summary_en = describe_pricing_rules(rules, "en")
            rule_summary = (
                rule_summary_zh
                if str(config.ui_language).lower().startswith("zh")
                else rule_summary_en
            )
            if rules and not price.rate.apply_adapter:
                adapter_type = "conditional"
                adapter_label = (
                    "条件计价"
                    if str(config.ui_language).lower().startswith("zh")
                    else "Conditional pricing"
                )
                adapter_summary = rule_summary
            else:
                adapter_type = adapter.get("type") or "standard"
                adapter_label = adapter.get("label") or "标准计价"
                adapter_summary = adapter.get("summary") or ""
            source = dict(price.source or {})
            source_type = str(source.get("type") or "local")
            source_label = str(source.get("label") or "")
            updated_at = 0.0
            try:
                updated_at = max(
                    0.0, float(source.get("checked_at") or 0.0)
                )
            except (TypeError, ValueError):
                updated_at = 0.0
            pricing_payload = {
                "input": price.input_per_m,
                "output": price.output_per_m,
                "cache_read": price.cache_read_per_m,
                "cache_write": price.cache_write_per_m,
                "currency": price.currency,
                "tiers": len(price.tiers),
                "adapter": adapter_type,
                "adapter_label": adapter_label,
                "adapter_summary": adapter_summary,
                "peak_multiplier": price.peak_multiplier,
                "rules": len(rules),
                "rule_summary": rule_summary,
                "rule_summary_zh": rule_summary_zh,
                "rule_summary_en": rule_summary_en,
                "source": source,
                "source_type": source_type,
                "source_label": source_label,
                "updated_at": updated_at,
            }
        if provider.protocols_configured:
            native_protocols = provider.native_protocols_for_model(
                slug, bare_model
            )
        else:
            native_protocols = (
                ["chat_completions"]
                if provider.responses_mode == "via_chat_completions"
                else ["responses"]
            )
        compatibility: list[dict[str, str]] = []
        for adapter_spec in adapters_for_inbound("responses"):
            if provider.adapter_for_model(
                adapter_spec.name, slug, bare_model
            ) is None:
                continue
            if adapter_spec.upstream_protocol not in native_protocols:
                continue
            compatibility.append(
                {
                    "route": "/v1/responses",
                    "upstream_protocol": adapter_spec.upstream_protocol,
                    "adapter": adapter_spec.name,
                }
            )
        provider_model_counts[provider.id] = (
            provider_model_counts.get(provider.id, 0) + 1
        )
        enabled = not is_model_excluded(slug, config.excluded_models)
        reasoning_levels = normalize_reasoning_levels(
            raw_model.get("supported_reasoning_levels")
        )
        models.append(
            {
                "slug": slug,
                "display_name": str(raw_model.get("display_name") or slug),
                "description": str(raw_model.get("description") or ""),
                "provider": provider.id,
                "provider_name": provider.display_name,
                "enabled": enabled,
                "visibility": str(raw_model.get("visibility") or "list"),
                "native_protocols": native_protocols,
                "compatibility": compatibility,
                "context_window": positive_int(
                    raw_model.get("max_context_window")
                )
                or positive_int(raw_model.get("context_window"))
                or 0,
                "max_output_tokens": positive_int(
                    raw_model.get("max_output_tokens")
                )
                or 0,
                "input_modalities": raw_model.get("input_modalities") or [],
                "output_modalities": raw_model.get("output_modalities") or [],
                "supported_reasoning_levels": reasoning_levels,
                "default_reasoning_level": str(
                    raw_model.get("default_reasoning_level") or ""
                ).strip().lower(),
                "protocols_configured": provider.protocols_configured,
                "pricing": pricing_payload,
            }
        )

    providers_payload: list[dict[str, Any]] = []
    for provider in config.providers:
        if provider.protocols_configured:
            native_defaults = list(provider.native_protocols)
        else:
            native_defaults = (
                ["chat_completions"]
                if provider.responses_mode == "via_chat_completions"
                else ["responses"]
            )
        protocols_payload: list[dict[str, Any]] = []
        for protocol in native_defaults:
            protocol_route = route_for_protocol(protocol)
            protocols_payload.append(
                {
                    "id": protocol,
                    "route": protocol_route,
                    "endpoint": public_endpoint_url(
                        provider.endpoint_url(protocol_route)
                        if protocol_route
                        else ""
                    ),
                    "auth": (
                        provider.protocol_auth.get(protocol)
                        or (
                            provider.anthropic_auth_header
                            if protocol == "messages"
                            and provider.anthropic_auth_header
                            else "default"
                        )
                    ),
                }
            )
        adapters_payload = [
            {
                "name": name,
                "models": list(adapter_config.get("models") or []),
                "profile": (
                    adapter_config.get("profile")
                    if isinstance(
                        adapter_config.get("profile"), (str, dict)
                    )
                    else str(adapter_config.get("profile") or "")
                ),
                "legacy": bool(adapter_config.get("legacy")),
                "enabled": adapter_config.get("enabled", True) is not False,
            }
            for name, adapter_config in provider.adapters.items()
            if isinstance(adapter_config, dict)
        ]
        providers_payload.append(
            {
                "id": provider.id,
                "display_name": provider.display_name,
                "prefix": provider.prefix,
                "base_url": public_endpoint_url(provider.base_url),
                "protocols_configured": provider.protocols_configured,
                "protocols": protocols_payload,
                "adapters": adapters_payload,
                "model_overrides": provider.model_protocols,
                "model_count": provider_model_counts.get(provider.id, 0),
                "legacy_responses_mode": (
                    provider.responses_mode
                    if not provider.protocols_configured
                    else ""
                ),
            }
        )

    try:
        storage = stats.query_storage()
    except Exception as exc:
        storage = {"error": str(exc)}
    return {
        "gateway": {
            "listen": f"{config.listen_host}:{config.listen_port}",
            "config_path": str(config.path),
            "model_cache_path": config.model_cache_path,
            "codex_catalog_path": config.codex_catalog_path,
            "refresh_interval_sec": config.catalog_refresh_interval_sec,
            "stats_enabled": config.stats_enabled,
            "default_model": config.default_model,
        },
        "catalog": {
            "updated_at": catalog_updated_at,
            "model_count": len(models),
            "provider_cache": syncer.provider_cache_snapshot(),
            "error": catalog_error,
        },
        "pricing": syncer.pricing_snapshot(),
        "providers": providers_payload,
        "models": models,
        "storage": storage,
        "access": {
            "apply_enabled": config.access_apply_enabled,
            "tokens": config.list_access_tokens(),
        },
    }
