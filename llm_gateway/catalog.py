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
)
from .model_metadata import (
    apply_model_metadata,
    normalize_reasoning_levels,
)
from .pricing import PricingTable
from .pricing_sync import PricingSyncer
from .providers import (
    ProviderSpec,
    apply_provider_model_defaults,
    build_static_provider_catalog_entries,
)
from .routing import (
    expand_extra_model_aliases,
    format_description,
    is_model_excluded,
)

if TYPE_CHECKING:
    from .config import Config
    from .stats import StatsStore


PROVIDER_OWNED_METADATA_FIELDS = frozenset(
    (
        "context_window",
        "max_context_window",
        "max_output_tokens",
        "input_modalities",
        "output_modalities",
        "supported_reasoning_levels",
        "default_reasoning_level",
    )
)

CODEX_INPUT_MODALITIES = frozenset(("text", "image", "audio"))
CODEX_REQUIRED_FIELDS = (
    "slug",
    "display_name",
    "supported_reasoning_levels",
    "shell_type",
    "visibility",
    "supported_in_api",
    "priority",
    "support_verbosity",
    "truncation_policy",
    "experimental_supported_tools",
)
CODEX_VISIBILITY_VALUES = frozenset(("list", "hide", "none"))


def _has_instruction_template(entry: dict[str, object]) -> bool:
    if entry.get("base_instructions"):
        return True
    messages = entry.get("model_messages")
    return isinstance(messages, dict) and bool(
        messages.get("instructions_template")
    )


def _catalog_template(entry: dict[str, object]) -> dict[str, object]:
    template: dict[str, object] = {}
    if entry.get("base_instructions"):
        template["base_instructions"] = copy.deepcopy(
            entry["base_instructions"]
        )
    if isinstance(entry.get("model_messages"), dict):
        template["model_messages"] = copy.deepcopy(entry["model_messages"])
    return template


def _sanitize_codex_model_entry(entry: dict[str, object]) -> None:
    modalities = entry.get("input_modalities")
    if isinstance(modalities, list):
        cleaned: list[str] = []
        for raw in modalities:
            modality = str(raw or "").strip().lower()
            if modality in CODEX_INPUT_MODALITIES and modality not in cleaned:
                cleaned.append(modality)
        if cleaned:
            entry["input_modalities"] = cleaned
        else:
            entry.pop("input_modalities", None)
    levels = entry.get("supported_reasoning_levels")
    if isinstance(levels, list):
        normalized = normalize_reasoning_levels(levels)
        entry["supported_reasoning_levels"] = normalized
        if not normalized:
            entry.pop("default_reasoning_level", None)
    default_level = entry.get("default_reasoning_level")
    if isinstance(default_level, str) and default_level.strip():
        entry["default_reasoning_level"] = default_level.strip().lower()
    else:
        entry.pop("default_reasoning_level", None)


def validate_codex_catalog(catalog: dict[str, object]) -> None:
    models = catalog.get("models")
    if not isinstance(models, list):
        raise ValueError("codex catalog must contain a models list")
    seen: set[str] = set()
    for index, entry in enumerate(models):
        if not isinstance(entry, dict):
            raise ValueError(f"codex catalog model #{index} must be an object")
        missing = [key for key in CODEX_REQUIRED_FIELDS if key not in entry]
        if missing:
            raise ValueError(
                f"codex catalog model #{index} is missing fields: "
                + ", ".join(missing)
            )
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            raise ValueError(f"codex catalog model #{index} has an empty slug")
        if slug in seen:
            raise ValueError(f"codex catalog has duplicate slug: {slug}")
        seen.add(slug)
        display_name = entry.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip():
            raise ValueError(f"model `{slug}` has an empty display_name")
        visibility = entry.get("visibility")
        if visibility not in CODEX_VISIBILITY_VALUES:
            raise ValueError(f"model `{slug}` has invalid visibility: {visibility}")
        modalities = entry.get("input_modalities")
        if modalities is not None and (
            not isinstance(modalities, list)
            or any(
                not isinstance(item, str)
                or item not in CODEX_INPUT_MODALITIES
                for item in modalities
            )
        ):
            raise ValueError(
                f"model `{slug}` has invalid input_modalities: {modalities}"
            )
        default_level = entry.get("default_reasoning_level")
        if default_level is not None and (
            not isinstance(default_level, str) or not default_level.strip()
        ):
            raise ValueError(
                f"model `{slug}` has invalid default_reasoning_level: "
                f"{default_level!r}"
            )
        levels = entry.get("supported_reasoning_levels")
        if not isinstance(levels, list):
            raise ValueError(
                f"model `{slug}` has invalid supported_reasoning_levels"
            )
        for level in levels:
            if (
                not isinstance(level, dict)
                or not isinstance(level.get("effort"), str)
                or not level["effort"].strip()
                or not isinstance(level.get("description"), str)
            ):
                raise ValueError(
                    f"model `{slug}` has invalid reasoning level: {level!r}"
                )
        priority = entry.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError(f"model `{slug}` has invalid priority: {priority!r}")


def project_codex_catalog(catalog: dict[str, object]) -> dict[str, object]:
    projected = copy.deepcopy(catalog)
    models = projected.get("models")
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, dict):
                _sanitize_codex_model_entry(entry)
    return projected


def build_codex_catalog(
    provider_models: list[dict[str, object]],
    existing_catalog: dict[str, object] | None,
    default_model: str,
    excluded_models: set[str],
    fallback_template: dict[str, object] | None = None,
) -> dict[str, object]:
    existing_models = (existing_catalog or {}).get("models")
    existing_by_slug: dict[str, dict[str, object]] = {}
    if isinstance(existing_models, list):
        for item in existing_models:
            if isinstance(item, dict) and isinstance(item.get("slug"), str):
                existing_by_slug[str(item["slug"])] = item

    template_entry: dict[str, object] = {}
    for candidate in existing_by_slug.values():
        if _has_instruction_template(candidate):
            template_entry = candidate
            break
    if not template_entry:
        for item in provider_models:
            if isinstance(item, dict) and _has_instruction_template(item):
                template_entry = item
                break
    if not template_entry and fallback_template:
        if _has_instruction_template(fallback_template):
            template_entry = fallback_template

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
            if key in PROVIDER_OWNED_METADATA_FIELDS:
                continue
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
        entry.pop("effort", None)
        entry["slug"] = slug
        visibility = str(item.get("visibility") or "list").strip()
        entry["visibility"] = visibility or "list"
        entry["display_name"] = slug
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
            entry["display_name"] = slug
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
    def __init__(
        self, config: Config, stats: StatsStore | None = None
    ):
        self.config = config
        self.stats = stats
        self.lock = threading.Lock()
        self._pricing_lock = threading.Lock()
        self.cached_catalog: dict[str, object] | None = None
        self.cached_codex_catalog: dict[str, object] | None = None
        self.cached_at = 0.0
        self.provider_cache: dict[str, ProviderModelCache] = {}
        self.catalog_template: dict[str, object] = {}
        template = self._load_json(self._template_path())
        if isinstance(template, dict) and _has_instruction_template(template):
            self.catalog_template = template
        self._load_provider_cache()
        self.pricing_syncer = PricingSyncer(config)
        self._apply_pricing_table()

    def _apply_pricing_table(self) -> PricingTable:
        table = PricingTable(
            self.config.pricing_config,
            self.pricing_syncer.pricing_entries(),
        )
        if self.stats is not None:
            self.stats.set_pricing(table)
        return table

    def _pricing_models(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        with self.lock:
            for provider in self.config.providers:
                cache = self.provider_cache.get(provider.id)
                slugs: list[str] = []
                hidden: list[str] = []
                if cache is not None:
                    for entry in cache.models:
                        slug = str(entry.get("slug") or "").strip()
                        if not slug:
                            continue
                        if (
                            str(entry.get("visibility") or "list")
                            == "hide"
                        ):
                            hidden.append(slug)
                        else:
                            slugs.append(slug)
                if not slugs and not hidden:
                    for item in provider.static_models:
                        model_id = str(
                            item.get("id") or item.get("slug") or ""
                        ).strip()
                        if model_id:
                            slugs.append(model_id)
                result[provider.id] = slugs + hidden
        return result

    def refresh_pricing(self, *, manual: bool = False) -> dict[str, object]:
        with self._pricing_lock:
            snapshot = self.pricing_syncer.refresh(
                self._pricing_models(), manual=manual
            )
            self._apply_pricing_table()
            return snapshot

    def pricing_snapshot(self) -> dict[str, object]:
        return self.pricing_syncer.snapshot()

    def _template_path(self) -> Path:
        return Path(self.config.model_cache_path).with_name(
            "codex-catalog-template.json"
        )

    def _cache_ttl(self) -> float:
        return max(30, self.config.catalog_refresh_interval_sec or 300)

    @staticmethod
    def _normalize_provider_model(
        item: dict[str, Any],
        adapter: str = "auto",
        field_map: dict[str, tuple[str, ...]] | None = None,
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
            apply_model_metadata(entry, adapter, field_map)
            return entry

        limit_source = dict(item)
        apply_model_metadata(limit_source, adapter, field_map)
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
            value = limit_source.get(key)
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            ):
                entry[key] = value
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

        for key in (
            "supported_reasoning_levels",
            "default_reasoning_level",
        ):
            value = limit_source.get(key)
            if value:
                entry[key] = copy.deepcopy(value)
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
            apply_model_metadata(
                entry,
                provider.model_metadata_adapter,
                provider.model_metadata_fields,
            )
            seen.add(slug)
            entry["slug"] = slug
            entry["display_name"] = slug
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
            entry = self._normalize_provider_model(
                item,
                provider.model_metadata_adapter,
                provider.model_metadata_fields,
            )
            if entry is not None:
                discovered.append(entry)
        return build_static_provider_catalog_entries(
            provider,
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
            for entry in entries:
                entry["display_name"] = str(entry.get("slug") or "").strip()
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
        self,
        force: bool = False,
        allow_remote: bool = True,
    ) -> list[dict[str, object]]:
        collected: list[dict[str, object]] = []
        seen: set[str] = set()
        for provider in self.config.providers:
            if allow_remote:
                cache = self._refresh_provider_cache(provider, force=force)
            else:
                cache = self.provider_cache.get(provider.id)
                if cache is None:
                    continue
            entries = copy.deepcopy(cache.models)
            apply_provider_model_defaults(provider, entries)
            for entry in entries:
                slug = str(entry.get("slug") or "").strip()
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                collected.append(entry)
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

    def _build_catalog_locked(
        self, provider_models: list[dict[str, object]]
    ) -> dict[str, object]:
        target_path = (
            Path(self.config.codex_catalog_path)
            if self.config.codex_catalog_path
            else None
        )
        existing = self._load_json(target_path) if target_path else None
        catalog = build_codex_catalog(
            provider_models=provider_models,
            existing_catalog=existing,
            default_model=self.config.default_model,
            excluded_models=self.config.excluded_models,
            fallback_template=self.catalog_template,
        )
        codex_catalog = project_codex_catalog(catalog)
        validate_codex_catalog(codex_catalog)
        for entry in codex_catalog.get("models") or []:
            if isinstance(entry, dict) and _has_instruction_template(entry):
                template = _catalog_template(entry)
                if template != self.catalog_template:
                    self.catalog_template = template
                    self._write_json_if_changed(
                        self._template_path(), template
                    )
                break
        if target_path and codex_catalog.get("models"):
            self._write_if_changed(target_path, codex_catalog)
        self.cached_catalog = catalog
        self.cached_codex_catalog = codex_catalog
        self.cached_at = time.time()
        return catalog

    def _sync_locked(self, force: bool = False) -> dict[str, object]:
        ttl = self._cache_ttl()
        if (
            not force
            and self.cached_catalog is not None
            and time.time() - self.cached_at < ttl
        ):
            return self.cached_catalog
        provider_models = self._fetch_provider_catalog_models(force=force)
        return self._build_catalog_locked(provider_models)

    def sync(
        self, force: bool = False, *, manual: bool = False
    ) -> dict[str, object]:
        try:
            with self.lock:
                catalog = self._sync_locked(force)
        finally:
            try:
                self.refresh_pricing(manual=manual)
            except Exception:
                LOG.warning("pricing sync failed", exc_info=True)
        return catalog

    def rebuild_catalog_from_cache(self) -> dict[str, object]:
        with self.lock:
            provider_models = self._fetch_provider_catalog_models(
                force=False, allow_remote=False
            )
            if not provider_models:
                provider_models = self._fetch_provider_catalog_models(
                    force=False
                )
            return self._build_catalog_locked(provider_models)

    def codex_catalog(self, force: bool = False) -> dict[str, object]:
        with self.lock:
            self._sync_locked(force)
            return self.cached_codex_catalog or {"models": []}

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

    def all_provider_models(
        self, force: bool = False, allow_remote: bool = True
    ) -> list[dict[str, Any]]:
        with self.lock:
            return self._fetch_provider_catalog_models(
                force=force, allow_remote=allow_remote
            )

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
