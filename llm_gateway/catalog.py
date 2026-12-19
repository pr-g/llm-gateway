from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .constants import (
    CATALOG_DEFAULTS,
    LOG,
    MODEL_METADATA_FIELDS,
    REASONING_LEVEL_DESCRIPTIONS,
)
from .providers import ProviderSpec, build_static_provider_catalog_entries
from .routing import (
    expand_extra_model_aliases,
    format_description,
    format_display_name,
    format_namespaced_display_name,
    is_model_excluded,
)

if TYPE_CHECKING:
    from .config import Config


def build_codex_catalog(
    provider_models: list[dict[str, object]],
    existing_catalog: dict[str, object] | None,
    default_model: str,
    excluded_models: set[str],
) -> dict[str, object]:
    existing_models = (existing_catalog or {}).get("models")
    existing_by_slug: dict[str, dict[str, object]] = {}
    if isinstance(existing_models, list):
        for item in existing_models:
            if isinstance(item, dict) and isinstance(item.get("slug"), str):
                existing_by_slug[str(item["slug"])] = item

    template_entry: dict[str, object] = {}
    for candidate in existing_by_slug.values():
        if candidate.get("base_instructions"):
            template_entry = candidate
            break
    if not template_entry:
        for item in provider_models:
            if isinstance(item, dict) and item.get("base_instructions"):
                template_entry = item
                break

    merged: list[dict[str, object]] = []
    seen: set[str] = set()

    for item in provider_models:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        if (
            not slug
            or is_model_excluded(slug, excluded_models)
            or slug in seen
        ):
            continue
        seen.add(slug)
        prior = existing_by_slug.get(slug, {})
        entry = copy.deepcopy(CATALOG_DEFAULTS)
        if template_entry.get("base_instructions"):
            entry["base_instructions"] = template_entry["base_instructions"]
        if template_entry.get("model_messages"):
            entry["model_messages"] = copy.deepcopy(
                template_entry["model_messages"]
            )
        for key, value in prior.items():
            entry[key] = copy.deepcopy(value)
        for key, value in item.items():
            if key in (
                "visibility",
                "priority",
            ):
                continue
            if key == "model_messages" and isinstance(value, dict):
                messages = copy.deepcopy(value)
                messages.setdefault("approvals", None)
                entry[key] = messages
                continue
            entry[key] = copy.deepcopy(value)
        entry["slug"] = slug
        visibility = str(item.get("visibility") or "list").strip()
        entry["visibility"] = visibility or "list"
        entry["display_name"] = str(
            item.get("display_name")
            or prior.get("display_name")
            or format_display_name(slug)
        )
        entry["description"] = str(
            item.get("description")
            or prior.get("description")
            or format_description(
                slug,
                str(item.get("description") or "") or None,
                str(item.get("display_name") or "") or None,
            )
        )
        if isinstance(entry.get("model_messages"), dict):
            entry["model_messages"].setdefault("approvals", None)
        merged.append(entry)

    if not merged and existing_by_slug:
        for slug, prior in existing_by_slug.items():
            if (
                is_model_excluded(slug, excluded_models)
            ):
                continue
            entry = copy.deepcopy(prior)
            entry["visibility"] = "list"
            merged.append(entry)

    merged.sort(key=lambda item: 0 if item.get("slug") == default_model else 1)
    for index, item in enumerate(merged, start=1):
        item["priority"] = index

    return {"models": merged}


@dataclass
class ProviderModelCache:
    models: list[dict[str, Any]] = field(default_factory=list)
    source_url: str = ""
    etag: str = ""
    last_modified: str = ""
    checked_at: float = 0.0


class CatalogSyncer:
    def __init__(self, config: Config):
        self.config = config
        self.lock = threading.Lock()
        self.cached_catalog: dict[str, object] | None = None
        self.cached_at = 0.0
        self.provider_cache: dict[str, ProviderModelCache] = {}
        self._load_provider_cache()

    def _cache_ttl(self) -> float:
        return max(30, self.config.catalog_refresh_interval_sec or 300)

    @staticmethod
    def _normalize_reasoning_levels(value: object) -> list[dict[str, str]]:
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
            levels.append(
                {"effort": effort, "description": description}
            )
        return levels

    @staticmethod
    def _normalize_provider_model(
        item: dict[str, Any],
    ) -> dict[str, Any] | None:
        model_id = str(item.get("id") or item.get("slug") or "").strip()
        if not model_id:
            return None
        if item.get("slug"):
            entry: dict[str, Any] = {"id": model_id}
            for key, value in item.items():
                if key in ("id", "slug", "priority"):
                    continue
                entry[key] = copy.deepcopy(value)
            return entry

        entry = {"id": model_id}
        display_name = item.get("display_name") or item.get("name")
        if display_name:
            entry["display_name"] = str(display_name).strip()
        handled = {
            "display_name",
            "context_window",
            "max_context_window",
            "max_output_tokens",
            "input_modalities",
            "output_modalities",
        }
        for key in MODEL_METADATA_FIELDS:
            if key in handled:
                continue
            value = item.get(key)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            entry[key] = copy.deepcopy(value)
        for key in (
            "context_window",
            "max_context_window",
            "max_output_tokens",
        ):
            value = item.get(key)
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            ):
                entry[key] = value
        if "context_window" in entry and "max_context_window" not in entry:
            entry["max_context_window"] = entry["context_window"]
        for key in ("input_modalities", "output_modalities"):
            modalities = item.get(key)
            if not isinstance(modalities, list):
                continue
            cleaned: list[str] = []
            for value in modalities:
                modality = str(value or "").strip().lower()
                if modality and modality not in cleaned:
                    cleaned.append(modality)
            if cleaned:
                entry[key] = cleaned

        levels = CatalogSyncer._normalize_reasoning_levels(
            item.get("supported_reasoning_levels")
        )
        effort = item.get("effort")
        if not levels and isinstance(effort, dict):
            levels = CatalogSyncer._normalize_reasoning_levels(
                effort.get("supported_levels")
            )
        if levels:
            entry["supported_reasoning_levels"] = levels
        default_level = item.get("default_reasoning_level")
        if not default_level and isinstance(effort, dict):
            default_level = effort.get("default_level")
        if isinstance(default_level, str) and default_level.strip():
            entry["default_reasoning_level"] = default_level.strip().lower()
        return entry

    def _fetch_json(
        self,
        url: str,
        provider: ProviderSpec,
        cache: ProviderModelCache | None = None,
    ) -> tuple[dict[str, Any] | None, str, str, bool]:
        headers = {"Accept": "application/json"}
        token = provider.resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        headers.update(provider.extra_headers)
        etag = ""
        last_modified = ""
        if cache is not None and cache.source_url == url:
            etag = cache.etag
            last_modified = cache.last_modified
            if etag:
                headers["If-None-Match"] = etag
            if last_modified:
                headers["If-Modified-Since"] = last_modified
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(
                req, timeout=provider.timeout_sec
            ) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return (
                    payload if isinstance(payload, dict) else None,
                    str(resp.headers.get("ETag") or ""),
                    str(resp.headers.get("Last-Modified") or ""),
                    False,
                )
        except urllib.error.HTTPError as exc:
            try:
                if exc.code == 304:
                    return None, etag, last_modified, True
                LOG.warning(
                    "failed to read provider models %s (%s): HTTP %s",
                    provider.id,
                    url,
                    exc.code,
                )
            finally:
                exc.close()
        except Exception:
            LOG.warning(
                "failed to read provider models %s (%s)",
                provider.id,
                url,
                exc_info=True,
            )
        return None, "", "", False

    def _normalize_catalog_models(
        self,
        provider: ProviderSpec,
        models: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_entry(entry: dict[str, Any]) -> None:
            slug = str(entry.get("slug") or "").strip()
            if not slug or slug in seen:
                return
            seen.add(slug)
            entries.append(entry)

        for item in models:
            if not isinstance(item, dict) or not item.get("slug"):
                continue
            if provider.model_prefix_aliases:
                valid_prefixes = [
                    str(prefix)
                    for prefix in (
                        list(provider.model_prefix_aliases.keys())
                        + list(provider.model_prefix_aliases.values())
                    )
                    if prefix
                ]
                expanded = expand_extra_model_aliases(
                    item,
                    provider.model_prefix_aliases,
                    provider.display_name,
                    self.config.hide_legacy_model_names,
                )
                for entry in expanded:
                    slug = str(entry.get("slug") or "")
                    if any(
                        slug.startswith(prefix) for prefix in valid_prefixes
                    ):
                        add_entry(entry)
                continue
            entry = copy.deepcopy(item)
            slug = str(entry.get("slug") or "").strip()
            if provider.prefix and not slug.startswith(provider.prefix):
                entry["slug"] = f"{provider.prefix}{slug}"
                entry["display_name"] = format_namespaced_display_name(
                    provider.display_name,
                    str(entry.get("display_name") or slug),
                )
            entry["visibility"] = str(entry.get("visibility") or "list")
            add_entry(entry)
        return entries

    def _normalize_models_payload(
        self, provider: ProviderSpec, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        raw_models: object = payload.get("data")
        if not isinstance(raw_models, list):
            raw_models = payload.get("models")
        if not isinstance(raw_models, list) or not raw_models:
            return []
        if any(
            isinstance(item, dict) and item.get("slug")
            for item in raw_models
        ):
            return self._normalize_catalog_models(provider, raw_models)
        discovered: list[dict[str, Any]] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            entry = self._normalize_provider_model(item)
            if entry is not None:
                discovered.append(entry)
        return build_static_provider_catalog_entries(
            provider,
            format_namespaced_display_name,
            discovered,
        )

    def _load_provider_cache(self) -> None:
        payload = self._load_json(Path(self.config.model_cache_path))
        if not isinstance(payload, dict):
            return
        providers = payload.get("providers")
        if not isinstance(providers, dict):
            return
        for provider in self.config.providers:
            item = providers.get(provider.id)
            if not isinstance(item, dict):
                continue
            models = item.get("models")
            if not isinstance(models, list):
                continue
            entries = [
                copy.deepcopy(entry)
                for entry in models
                if isinstance(entry, dict) and entry.get("slug")
            ]
            if not entries:
                continue
            self.provider_cache[provider.id] = ProviderModelCache(
                models=entries,
                source_url=str(item.get("source_url") or ""),
                etag=str(item.get("etag") or ""),
                last_modified=str(item.get("last_modified") or ""),
            )

    def _save_provider_cache(self) -> None:
        providers: dict[str, object] = {}
        for provider in self.config.providers:
            cache = self.provider_cache.get(provider.id)
            if cache is None or not cache.models:
                continue
            providers[provider.id] = {
                "models": cache.models,
                "source_url": cache.source_url,
                "etag": cache.etag,
                "last_modified": cache.last_modified,
            }
        if not providers:
            return
        self._write_json_if_changed(
            Path(self.config.model_cache_path),
            {"version": 1, "providers": providers},
        )

    def _refresh_provider_cache(
        self, provider: ProviderSpec, force: bool = False
    ) -> ProviderModelCache:
        cache = self.provider_cache.get(provider.id)
        if cache is None:
            cache = ProviderModelCache()
            self.provider_cache[provider.id] = cache
        now = time.time()
        ttl = self._cache_ttl()
        if (
            not force
            and cache.checked_at > 0
            and now - cache.checked_at < ttl
        ):
            return cache

        sources: list[str] = []
        if provider.catalog_url:
            sources.append(provider.catalog_url)
        models_url = provider.models_url or provider.endpoint_url("/v1/models")
        if models_url and models_url not in sources:
            sources.append(models_url)

        changed = False
        for url in sources:
            payload, etag, last_modified, not_modified = self._fetch_json(
                url, provider, cache
            )
            if not_modified:
                cache.source_url = url
                cache.etag = etag
                cache.last_modified = last_modified
                cache.checked_at = now
                return cache
            if not isinstance(payload, dict):
                continue
            entries = self._normalize_models_payload(provider, payload)
            if not entries:
                continue
            if (
                entries != cache.models
                or url != cache.source_url
                or etag != cache.etag
                or last_modified != cache.last_modified
            ):
                changed = True
            cache.models = entries
            cache.source_url = url
            cache.etag = etag
            cache.last_modified = last_modified
            cache.checked_at = now
            break

        if not cache.models and provider.static_models:
            static_entries = build_static_provider_catalog_entries(
                provider,
                format_namespaced_display_name,
                [],
            )
            if static_entries:
                cache.models = static_entries
                cache.source_url = ""
                cache.etag = ""
                cache.last_modified = ""
                changed = True
        if cache.checked_at != now:
            cache.checked_at = now
        if changed:
            self._save_provider_cache()
        return cache

    def _fetch_provider_catalog_models(
        self, force: bool = False
    ) -> list[dict[str, object]]:
        collected: list[dict[str, object]] = []
        seen: set[str] = set()
        for provider in self.config.providers:
            cache = self._refresh_provider_cache(provider, force=force)
            for entry in cache.models:
                slug = str(entry.get("slug") or "").strip()
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                collected.append(copy.deepcopy(entry))
        return collected

    def _load_json(self, path: Path) -> dict[str, object] | None:
        try:
            if path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            LOG.warning("failed to read catalog json: %s", path, exc_info=True)
        return None

    def sync_models(self, force: bool = False) -> dict[str, list[str]]:
        with self.lock:
            refreshed: dict[str, list[str]] = {}
            for provider in self.config.providers:
                cache = self._refresh_provider_cache(provider, force=force)
                refreshed[provider.id] = [
                    str(entry.get("slug") or "").strip()
                    for entry in cache.models
                    if str(entry.get("slug") or "").strip()
                    and str(entry.get("visibility") or "list") != "hide"
                ]
            return refreshed

    def _write_json_if_changed(
        self, path: Path, payload: dict[str, object]
    ) -> bool:
        target = path.resolve() if path.is_symlink() else path
        target.parent.mkdir(parents=True, exist_ok=True)
        rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if target.is_file():
            try:
                if target.read_text(encoding="utf-8") == rendered:
                    return False
            except OSError:
                pass
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", dir=target.parent
        )
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            temp_path.write_text(rendered, encoding="utf-8")
            temp_path.chmod(0o644)
            os.replace(temp_path, target)
            return True
        finally:
            temp_path.unlink(missing_ok=True)

    def _write_if_changed(
        self, path: Path, payload: dict[str, object]
    ) -> bool:
        changed = self._write_json_if_changed(path, payload)
        if changed:
            target = path.resolve() if path.is_symlink() else path
            LOG.info(
                "synced codex model catalog: %s (%d models)",
                target,
                len(payload.get("models") or []),
            )
        return changed

    def sync(self, force: bool = False) -> dict[str, object]:
        with self.lock:
            ttl = self._cache_ttl()
            if (
                not force
                and self.cached_catalog is not None
                and time.time() - self.cached_at < ttl
            ):
                return self.cached_catalog

            target_path = (
                Path(self.config.codex_catalog_path)
                if self.config.codex_catalog_path
                else None
            )
            existing = self._load_json(target_path) if target_path else None
            provider_models = self._fetch_provider_catalog_models(force=force)
            catalog = build_codex_catalog(
                provider_models=provider_models,
                existing_catalog=existing,
                default_model=self.config.default_model,
                excluded_models=self.config.excluded_models,
            )
            if target_path and catalog.get("models"):
                self._write_if_changed(target_path, catalog)
            self.cached_catalog = catalog
            self.cached_at = time.time()
            return catalog

    def snapshot(self) -> tuple[dict[str, object] | None, float]:
        with self.lock:
            return (
                copy.deepcopy(self.cached_catalog),
                float(self.cached_at),
            )

    def provider_cache_snapshot(self) -> dict[str, dict[str, Any]]:
        with self.lock:
            return {
                provider_id: {
                    "source_url": item.source_url,
                    "etag": item.etag,
                    "last_modified": item.last_modified,
                    "checked_at": float(item.checked_at),
                    "model_count": len(item.models),
                }
                for provider_id, item in self.provider_cache.items()
            }

    def start_background_loop(self) -> None:
        interval = self.config.catalog_refresh_interval_sec
        if interval <= 0:
            return

        def _worker() -> None:
            while True:
                time.sleep(interval)
                try:
                    self.sync(force=True)
                except Exception:
                    LOG.warning(
                        "background catalog refresh failed", exc_info=True
                    )

        thread = threading.Thread(
            target=_worker, name="llm-catalog-refresh", daemon=True
        )
        thread.start()
