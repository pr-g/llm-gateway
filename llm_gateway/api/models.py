"""Public health and model-list payload builders."""

from __future__ import annotations

import time
from typing import Any

from ..catalog import CatalogSyncer
from ..config import Config
from ..constants import LOG
from ..routing import is_model_excluded


def build_health_payload(config: Config) -> dict[str, Any]:
    return {
        "status": "ok",
        "listen": f"{config.listen_host}:{config.listen_port}",
        "providers": [
            {
                "id": provider.id,
                "display_name": provider.display_name,
                "type": provider.kind,
                "prefix": provider.prefix,
            }
            for provider in config.providers
        ],
        "stats": {"enabled": config.stats_enabled},
    }


def build_models_payload(
    config: Config,
    syncer: CatalogSyncer,
) -> dict[str, Any]:
    catalog: dict[str, object] = {}
    try:
        catalog = syncer.sync(force=False)
    except Exception:
        LOG.warning("catalog sync on /v1/models failed", exc_info=True)
    models: list[dict[str, object]] = []
    seen: set[str] = set()
    created = int(syncer.cached_at or time.time())
    catalog_models = catalog.get("models")
    if isinstance(catalog_models, list):
        for item in catalog_models:
            if not isinstance(item, dict):
                continue
            if str(item.get("visibility") or "") == "hide":
                continue
            model_id = str(item.get("slug") or "").strip()
            if (
                not model_id
                or is_model_excluded(model_id, config.excluded_models)
                or model_id in seen
            ):
                continue
            seen.add(model_id)
            matched_provider = config.match_provider(model_id)
            models.append(
                {
                    "id": model_id,
                    "object": "model",
                    "created": created,
                    "owned_by": (
                        matched_provider.id if matched_provider else "unknown"
                    ),
                }
            )
    models.sort(
        key=lambda item: 0 if item.get("id") == config.default_model else 1
    )
    return {"object": "list", "data": models}
