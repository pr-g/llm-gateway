"""Low-traffic pricing sync from models.dev and LiteLLM with disk cache."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .constants import LOG
from .model_sources import (
    LITELLM_MODEL_URL,
    MODELS_DEV_PROVIDER_URL,
    fetch_litellm_markdown_result,
    fetch_models_dev_index,
    fetch_models_dev_provider_shard,
    iter_model_entries,
    model_lookup_keys,
    models_dev_index_providers,
    normalize_litellm_markdown,
    normalize_models_dev_model,
    to_pricing_entry,
)

if TYPE_CHECKING:
    from .config import Config
    from .providers import ProviderSpec


# Mainstream provider aliases supported by the provider-first lookup. The key
# is the base models.dev provider id; aliases cover common gateway ids.
MAIN_PROVIDER_ALIASES: dict[str, tuple[str, ...]] = {
    "deepseek": ("deepseek",),
    "openai": ("openai",),
    "anthropic": ("anthropic", "claude"),
    "google": ("google", "googleaistudio", "google-ai-studio", "gemini"),
    "google-vertex": ("google-vertex", "vertexai", "vertex-ai", "vertex"),
    "xai": ("xai", "grok", "spacexsi"),
    "moonshotai": ("moonshotai", "moonshot", "kimi"),
    "moonshotai-cn": ("moonshotai-cn", "moonshot-cn", "kimi-cn"),
    "zhipuai": ("zhipuai", "zhipu", "bigmodel", "glm"),
    "zai": ("zai", "z-ai", "zai-ai"),
    "minimax": ("minimax", "minimax-io"),
    "minimax-cn": ("minimax-cn",),
    "alibaba": (
        "alibaba",
        "alibabacloud",
        "alibaba-cloud",
        "dashscope",
        "qwen",
    ),
    "alibaba-cn": ("alibaba-cn", "dashscope-cn", "qwen-cn"),
    "openrouter": ("openrouter",),
    "groq": ("groq",),
    "mistral": ("mistral", "mistralai"),
    "cohere": ("cohere",),
    "cerebras": ("cerebras",),
    "deepinfra": ("deepinfra",),
    "perplexity": ("perplexity",),
    "volcengine": ("volcengine", "volcengine-ark", "ark", "doubao"),
    "siliconflow": ("siliconflow",),
    "siliconflow-cn": ("siliconflow-cn",),
    "togetherai": ("togetherai", "together"),
    "fireworks-ai": ("fireworks-ai", "fireworks", "fireworksai"),
    "azure": ("azure", "azure-openai", "azureopenai"),
    "amazon-bedrock": ("amazon-bedrock", "bedrock"),
}


def _compact_label(value: object) -> str:
    text = str(value or "").strip().lower()
    return "".join(char for char in text if char.isalnum())


class PricingSyncer:
    CACHE_VERSION = 2
    INDEX_TTL_SEC = 6 * 3600
    LITELLM_TTL_SEC = 6 * 3600
    LITELLM_NOT_FOUND_TTL_SEC = 24 * 3600
    ERROR_TTL_SEC = 30 * 60
    REQUEST_TIMEOUT_SEC = 6.0
    MAX_ATTEMPTS = 2

    def __init__(self, config: Config):
        self.config = config
        self.cache_path = Path(config.pricing_cache_path)
        self.lock = threading.Lock()
        self.index: dict[str, Any] = {
            "etag": "",
            "last_modified": "",
            "checked_at": 0.0,
            "error_at": 0.0,
            "providers": {},
        }
        self.providers: dict[str, dict[str, Any]] = {}
        self.models: dict[str, dict[str, Any]] = {}
        self.last_error = ""
        self._provider_map_cache: dict[str, str | None] = {}
        self._load()

    def _load(self) -> None:
        try:
            if not self.cache_path.is_file():
                return
            payload = json.loads(
                self.cache_path.read_text(encoding="utf-8")
            )
        except Exception:
            LOG.warning(
                "failed to read pricing cache %s",
                self.cache_path,
                exc_info=True,
            )
            return
        if not isinstance(payload, dict):
            return
        try:
            version = int(payload.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version != self.CACHE_VERSION:
            return
        index = payload.get("index")
        if isinstance(index, dict):
            raw_providers = index.get("providers")
            self.index = {
                "etag": str(index.get("etag") or ""),
                "last_modified": str(index.get("last_modified") or ""),
                "checked_at": _timestamp(index.get("checked_at")),
                "error_at": _timestamp(index.get("error_at")),
                "providers": {
                    str(key): dict(value)
                    for key, value in (
                        raw_providers.items()
                        if isinstance(raw_providers, dict)
                        else []
                    )
                    if isinstance(value, dict)
                },
            }
        providers = payload.get("providers")
        if isinstance(providers, dict):
            self.providers = {
                str(key): dict(value)
                for key, value in providers.items()
                if isinstance(value, dict)
            }
        models = payload.get("models")
        if isinstance(models, dict):
            self.models = {
                str(key).strip().lower(): dict(value)
                for key, value in models.items()
                if isinstance(value, dict) and str(key).strip()
            }

    def _save(self) -> None:
        payload = {
            "version": self.CACHE_VERSION,
            "index": self.index,
            "providers": self.providers,
            "models": self.models,
        }
        self._write_json_if_changed(self.cache_path, payload)

    @staticmethod
    def _write_json_if_changed(
        path: Path, payload: dict[str, Any]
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
            prefix=f".{target.name}.", dir=str(target.parent)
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

    def _index_ttl(self) -> float:
        return float(self.INDEX_TTL_SEC)

    @staticmethod
    def _provider_values(provider: ProviderSpec) -> list[str]:
        values: list[str] = []
        for value in (
            provider.id,
            provider.display_name,
            provider.prefix.rstrip("/"),
            *(prefix.rstrip("/") for prefix in provider.model_prefixes),
            *provider.model_prefix_aliases.keys(),
        ):
            text = str(value or "").strip().lower()
            if text and text not in values:
                values.append(text)
        return values

    @staticmethod
    def _provider_compact_hints(provider: ProviderSpec) -> set[str]:
        return {
            _compact_label(value)
            for value in PricingSyncer._provider_values(provider)
            if _compact_label(value)
        }

    @staticmethod
    def _regional_dev_provider(
        group: str,
        provider: ProviderSpec,
        base_url: str,
        compact_hints: set[str],
    ) -> str:
        provider_id = str(provider.id or "").strip().lower()
        if group in ("moonshotai", "moonshotai-cn"):
            if (
                provider_id.endswith("-cn")
                or ".cn" in base_url
                or "kimi.com" in base_url
                or compact_hints
                & {"moonshotaicn", "moonshotcn", "kimicn"}
            ):
                return "moonshotai-cn"
            return "moonshotai"
        if group in ("zhipuai", "zai"):
            if (
                provider_id in ("zai",)
                or "z.ai" in base_url
                or "zai" in compact_hints
            ):
                return "zai"
            return "zhipuai"
        if group in ("minimax", "minimax-cn"):
            if (
                provider_id.endswith("-cn")
                or "minimax.cn" in base_url
                or "minimaxcn" in compact_hints
            ):
                return "minimax-cn"
            return "minimax"
        if group in ("alibaba", "alibaba-cn"):
            if "dashscope-intl" in base_url or "intl" in base_url:
                return "alibaba"
            if (
                provider_id.endswith("-cn")
                or ".cn" in base_url
                or "dashscope" in base_url
                or compact_hints & {"alibabacn", "dashscopecn", "qwencn"}
            ):
                return "alibaba-cn"
            return "alibaba"
        if group in ("google", "google-vertex"):
            if (
                "aiplatform.googleapis.com" in base_url
                or compact_hints & {"vertex", "vertexai", "googlevertex"}
            ):
                return "google-vertex"
            return "google"
        if group in ("siliconflow", "siliconflow-cn"):
            if (
                provider_id.endswith("-cn")
                or ".cn" in base_url
                or compact_hints & {"siliconflowcn"}
            ):
                return "siliconflow-cn"
            return "siliconflow"
        return group

    def _resolve_dev_provider_id(
        self, provider: ProviderSpec
    ) -> str | None:
        cached = self._provider_map_cache.get(provider.id)
        if cached is not None or provider.id in self._provider_map_cache:
            return cached
        resolved = self._resolve_dev_provider_id_uncached(provider)
        self._provider_map_cache[provider.id] = resolved
        return resolved

    def _resolve_dev_provider_id_uncached(
        self, provider: ProviderSpec
    ) -> str | None:
        index_providers = self.index.get("providers")
        if not isinstance(index_providers, dict) or not index_providers:
            return None
        by_lower = {
            str(key).strip().lower(): str(key)
            for key in index_providers
            if str(key).strip()
        }
        values = self._provider_values(provider)
        for value in (provider.id, provider.display_name):
            mapped = self.config.pricing_provider_map.get(
                str(value or "").strip().lower()
            )
            if mapped and mapped in by_lower:
                return by_lower[mapped]
        compact_hints = self._provider_compact_hints(provider)
        base_url = str(provider.base_url or "").strip().lower()
        matched_groups: list[str] = []
        for group, aliases in MAIN_PROVIDER_ALIASES.items():
            group_labels = {_compact_label(group)}
            group_labels.update(_compact_label(alias) for alias in aliases)
            if compact_hints & group_labels:
                matched_groups.append(group)
        # Prefer region-specific base groups over their localized siblings.
        preferred_groups = sorted(
            matched_groups,
            key=lambda group: (
                0
                if group in ("moonshotai", "zhipuai", "minimax", "alibaba", "google")
                else 1
            ),
        )
        for group in preferred_groups:
            target = self._regional_dev_provider(
                group, provider, base_url, compact_hints
            )
            if target in by_lower:
                return by_lower[target]
            if group in by_lower:
                return by_lower[group]
            for alias in MAIN_PROVIDER_ALIASES.get(group, ()):
                if alias in by_lower:
                    return by_lower[alias]
        exact_id = by_lower.get(str(provider.id or "").strip().lower())
        if exact_id:
            return exact_id
        for value in values:
            found = by_lower.get(value)
            if found:
                return found
        for dev_id, info in index_providers.items():
            name = str(info.get("name") or "").strip().lower()
            if name and name in values:
                return str(dev_id)
        return None

    @staticmethod
    def _normalize_provider_shard(
        payload: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        for model_id, raw in iter_model_entries(payload.get("models")):
            if not isinstance(raw, dict):
                continue
            metadata = normalize_models_dev_model(raw, model_id)
            pricing = to_pricing_entry(metadata)
            if not pricing:
                continue
            entry: dict[str, Any] = {
                "id": str(raw.get("id") or model_id),
                "pricing": pricing,
            }
            canonical_id = str(raw.get("canonical_id") or "").strip()
            if canonical_id and canonical_id != entry["id"]:
                entry["canonical_id"] = canonical_id
            entries[model_id] = entry
        return entries

    @staticmethod
    def _shard_lookup_keys(
        shard: dict[str, Any] | None,
    ) -> set[str]:
        if not isinstance(shard, dict):
            return set()
        result: set[str] = set()
        models = shard.get("models")
        if not isinstance(models, dict):
            return result
        for entry in models.values():
            if not isinstance(entry, dict):
                continue
            for value in (entry.get("id"), entry.get("canonical_id")):
                for key in model_lookup_keys(value):
                    result.add(key.lower())
        return result

    def _refresh_index(self, now: float, *, manual: bool) -> bool:
        error_at = _timestamp(self.index.get("error_at"))
        if (
            not manual
            and error_at > 0
            and now - error_at < self.ERROR_TTL_SEC
        ):
            return False
        result = fetch_models_dev_index(
            etag=str(self.index.get("etag") or ""),
            last_modified=str(self.index.get("last_modified") or ""),
            timeout=self.REQUEST_TIMEOUT_SEC,
            max_attempts=self.MAX_ATTEMPTS,
        )
        if result is None:
            self.index["error_at"] = now
            self.last_error = "models.dev index unavailable"
            return False
        if result.not_modified:
            if not self.index.get("providers"):
                self.index["error_at"] = now
                self.last_error = "models.dev index not modified without cache"
                return False
            self.index["checked_at"] = now
            self.index["error_at"] = 0.0
            if result.etag:
                self.index["etag"] = result.etag
            if result.last_modified:
                self.index["last_modified"] = result.last_modified
            return True
        if not 200 <= result.status < 300:
            self.index["error_at"] = now
            self.last_error = (
                f"models.dev index returned HTTP {result.status}"
            )
            return False
        try:
            payload = json.loads(result.body)
        except json.JSONDecodeError:
            self.last_error = "models.dev index returned invalid JSON"
            return False
        providers = models_dev_index_providers(payload)
        if not providers:
            self.last_error = "models.dev index contained no providers"
            return False
        self.index = {
            "etag": result.etag,
            "last_modified": result.last_modified,
            "checked_at": now,
            "error_at": 0.0,
            "providers": providers,
        }
        self._provider_map_cache.clear()
        return True

    def _refresh_provider_shard(
        self,
        dev_provider_id: str,
        provider_info: dict[str, Any],
        now: float,
        *,
        manual: bool,
    ) -> bool:
        cached = self.providers.get(dev_provider_id)
        expected_hash = str(provider_info.get("hash") or "")
        if (
            cached is not None
            and not manual
            and expected_hash
            and str(cached.get("hash") or "") == expected_hash
        ):
            return False
        if cached is not None and not manual:
            error_at = _timestamp(cached.get("error_at"))
            error_hash = str(cached.get("error_hash") or "")
            if (
                error_at > 0
                and error_hash == expected_hash
                and now - error_at < self.ERROR_TTL_SEC
            ):
                return False
        result = fetch_models_dev_provider_shard(
            dev_provider_id,
            etag=str(cached.get("etag") or "") if cached else "",
            last_modified=(
                str(cached.get("last_modified") or "") if cached else ""
            ),
            timeout=self.REQUEST_TIMEOUT_SEC,
            max_attempts=self.MAX_ATTEMPTS,
        )
        if result is None:
            self.last_error = (
                f"models.dev provider shard unavailable: {dev_provider_id}"
            )
            if cached is not None:
                cached["error_at"] = now
                cached["error_hash"] = expected_hash
            return False
        if result.status == 404:
            self.last_error = (
                f"models.dev provider shard not found: {dev_provider_id}"
            )
            if cached is not None:
                cached["error_at"] = now
                cached["error_hash"] = expected_hash
            return False
        if result.not_modified:
            if cached is None:
                return False
            cached["checked_at"] = now
            cached["error_at"] = 0.0
            cached["error_hash"] = ""
            if expected_hash:
                cached["hash"] = expected_hash
            if result.etag:
                cached["etag"] = result.etag
            if result.last_modified:
                cached["last_modified"] = result.last_modified
            return True
        if not 200 <= result.status < 300:
            self.last_error = (
                f"models.dev provider shard returned HTTP {result.status}: "
                f"{dev_provider_id}"
            )
            if cached is not None:
                cached["error_at"] = now
                cached["error_hash"] = expected_hash
            return False
        try:
            payload = json.loads(result.body)
        except json.JSONDecodeError:
            self.last_error = (
                f"models.dev provider shard returned invalid JSON: "
                f"{dev_provider_id}"
            )
            if cached is not None:
                cached["error_at"] = now
                cached["error_hash"] = expected_hash
            return False
        if not isinstance(payload, dict):
            self.last_error = (
                f"models.dev provider shard was not an object: "
                f"{dev_provider_id}"
            )
            return False
        self.providers[dev_provider_id] = {
            "hash": expected_hash,
            "etag": result.etag,
            "last_modified": result.last_modified,
            "checked_at": now,
            "error_at": 0.0,
            "error_hash": "",
            "models": self._normalize_provider_shard(payload),
        }
        return True

    @staticmethod
    def _litellm_model_slug(
        provider: ProviderSpec, raw_model: object
    ) -> str:
        raw = str(raw_model or "").strip()
        if not raw:
            return ""
        value = provider.rewrite_model(raw)
        prefixes = sorted(
            {
                str(prefix).strip().strip("/")
                for prefix in provider.all_match_prefixes()
                if str(prefix).strip().strip("/")
            },
            key=len,
            reverse=True,
        )
        for prefix in prefixes:
            if value == prefix:
                value = ""
                break
            if value.startswith(f"{prefix}/"):
                value = value[len(prefix) + 1 :]
                break
        if not value:
            value = raw
        if "/" in value:
            value = value.rsplit("/", 1)[-1]
        return value.strip().lower()

    @staticmethod
    def _litellm_provider_hints(
        provider: ProviderSpec, dev_provider_id: str | None
    ) -> tuple[str, ...]:
        hints: list[str] = [provider.id, provider.display_name]
        for prefix in provider.all_match_prefixes():
            cleaned = str(prefix or "").strip().strip("/")
            if cleaned:
                hints.append(cleaned)
        if dev_provider_id:
            hints.append(dev_provider_id)
            base = dev_provider_id
            for suffix in ("-cn",):
                if base.endswith(suffix):
                    base = base[: -len(suffix)]
            hints.append(base)
        return tuple(dict.fromkeys(item for item in hints if item))

    def _refresh_litellm_model(
        self,
        provider: ProviderSpec,
        dev_provider_id: str | None,
        slug: str,
        now: float,
        *,
        manual: bool,
    ) -> bool:
        key = f"{provider.id.strip().lower()}:{slug}"
        cached = self.models.get(key)
        if not manual and cached is not None:
            checked_at = _timestamp(cached.get("checked_at"))
            if cached.get("not_found"):
                ttl = float(self.LITELLM_NOT_FOUND_TTL_SEC)
            elif cached.get("error"):
                ttl = float(self.ERROR_TTL_SEC)
            else:
                ttl = float(self.LITELLM_TTL_SEC)
            if now - checked_at < ttl:
                return False
        result = fetch_litellm_markdown_result(
            slug,
            etag=str(cached.get("etag") or "") if cached else "",
            last_modified=(
                str(cached.get("last_modified") or "") if cached else ""
            ),
            timeout=self.REQUEST_TIMEOUT_SEC,
            max_attempts=self.MAX_ATTEMPTS,
        )
        if result is None:
            self.last_error = (
                f"LiteLLM model page unavailable: {provider.id}/{slug}"
            )
            if cached is not None and isinstance(
                cached.get("pricing"), dict
            ):
                cached["checked_at"] = now
                cached["error"] = True
                cached["error_at"] = now
                return True
            self.models[key] = {
                "provider": provider.id,
                "model": slug,
                "checked_at": now,
                "error": True,
                "error_at": now,
            }
            return True
        if result.not_modified:
            if cached is None:
                return False
            cached["checked_at"] = now
            cached["error"] = False
            cached["error_at"] = 0.0
            if result.etag:
                cached["etag"] = result.etag
            if result.last_modified:
                cached["last_modified"] = result.last_modified
            return True
        if result.status == 404:
            self.models[key] = {
                "provider": provider.id,
                "model": slug,
                "status": 404,
                "checked_at": now,
                "not_found": True,
            }
            return True
        if not 200 <= result.status < 300:
            self.last_error = (
                f"LiteLLM model page returned HTTP {result.status}: "
                f"{provider.id}/{slug}"
            )
            if cached is not None and isinstance(
                cached.get("pricing"), dict
            ):
                cached["checked_at"] = now
                cached["error"] = True
                cached["error_at"] = now
                return True
            self.models[key] = {
                "provider": provider.id,
                "model": slug,
                "status": result.status,
                "checked_at": now,
                "error": True,
                "error_at": now,
            }
            return True
        metadata = normalize_litellm_markdown(
            result.body,
            provider_id=provider.id,
            provider_name=provider.display_name,
            provider_hints=self._litellm_provider_hints(
                provider, dev_provider_id
            ),
        )
        pricing = to_pricing_entry(metadata)
        entry: dict[str, Any] = {
            "provider": provider.id,
            "model": slug,
            "etag": result.etag,
            "last_modified": result.last_modified,
            "checked_at": now,
            "error": False,
            "error_at": 0.0,
        }
        if pricing:
            entry["pricing"] = pricing
        else:
            entry["not_found"] = True
        self.models[key] = entry
        return True

    def _default_provider_models(
        self,
    ) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for provider in self.config.providers:
            models: list[str] = []
            for item in provider.static_models:
                model_id = str(
                    item.get("id") or item.get("slug") or ""
                ).strip()
                if model_id and model_id not in models:
                    models.append(model_id)
            result[provider.id] = models
        return result

    def _known_models(
        self, provider_models: dict[str, list[str]] | None
    ) -> dict[str, list[str]]:
        if provider_models is None:
            return self._default_provider_models()
        result: dict[str, list[str]] = {}
        for provider in self.config.providers:
            raw_models = provider_models.get(provider.id) or []
            models: list[str] = []
            for raw_model in raw_models:
                model_id = str(raw_model or "").strip()
                if model_id and model_id not in models:
                    models.append(model_id)
            result[provider.id] = models
        return result

    @staticmethod
    def _is_mainstream_provider(
        provider: ProviderSpec, dev_provider_id: str | None
    ) -> bool:
        if dev_provider_id:
            return True
        compact_hints = PricingSyncer._provider_compact_hints(provider)
        for group, aliases in MAIN_PROVIDER_ALIASES.items():
            labels = {_compact_label(group)}
            labels.update(_compact_label(alias) for alias in aliases)
            if compact_hints & labels:
                return True
        return False

    def refresh(
        self,
        provider_models: dict[str, list[str]] | None = None,
        *,
        force: bool = False,
        manual: bool = False,
    ) -> dict[str, Any]:
        if not self.config.pricing_remote_enabled:
            return self.snapshot()
        with self.lock:
            now = time.time()
            self.last_error = ""
            touched = False
            index_providers = self.index.get("providers")
            if not isinstance(index_providers, dict):
                index_providers = {}
            index_checked_at = _timestamp(self.index.get("checked_at"))
            index_due = (
                manual
                or not index_providers
                or now - index_checked_at >= self._index_ttl()
            )
            if index_due and self._refresh_index(now, manual=manual):
                touched = True
                index_providers = self.index.get("providers")
                if not isinstance(index_providers, dict):
                    index_providers = {}

            for provider in self.config.providers:
                dev_id = self._resolve_dev_provider_id(provider)
                if not dev_id:
                    continue
                info = index_providers.get(dev_id)
                if not isinstance(info, dict):
                    continue
                if self._refresh_provider_shard(
                    dev_id, info, now, manual=manual
                ):
                    touched = True

            if self.config.pricing_litellm_fallback:
                known_models = self._known_models(provider_models)
                for provider in self.config.providers:
                    dev_id = self._resolve_dev_provider_id(provider)
                    if not self._is_mainstream_provider(provider, dev_id):
                        continue
                    shard = self.providers.get(dev_id) if dev_id else None
                    shard_keys = self._shard_lookup_keys(shard)
                    attempted = 0
                    limit = (
                        None
                        if manual
                        else int(self.config.pricing_litellm_max_models)
                    )
                    for raw_model in known_models.get(provider.id, []):
                        slug = self._litellm_model_slug(
                            provider, raw_model
                        )
                        if not slug:
                            continue
                        lookup_keys = {
                            key.lower()
                            for value in (raw_model, slug)
                            for key in model_lookup_keys(value)
                        }
                        if shard_keys and lookup_keys & shard_keys:
                            continue
                        if limit is not None and attempted >= limit:
                            break
                        if self._refresh_litellm_model(
                            provider,
                            dev_id,
                            slug,
                            now,
                            manual=manual,
                        ):
                            touched = True
                            attempted += 1
            if touched:
                self._save()
            return self._snapshot_locked()

    def pricing_entries(
        self,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        with self.lock:
            result: dict[str, dict[str, dict[str, Any]]] = {}
            for provider in self.config.providers:
                entries: dict[str, dict[str, Any]] = {}
                dev_id = self._resolve_dev_provider_id(provider)
                shard = self.providers.get(dev_id) if dev_id else None
                if isinstance(shard, dict):
                    index_info = (
                        self.index.get("providers", {}).get(dev_id, {})
                    )
                    if not isinstance(index_info, dict):
                        index_info = {}
                    base_source = {
                        "type": "models_dev",
                        "label": "models.dev",
                        "provider": dev_id,
                        "url": MODELS_DEV_PROVIDER_URL.format(
                            provider=urllib.parse.quote(
                                str(dev_id), safe=""
                            )
                        ),
                        "doc": str(index_info.get("doc") or ""),
                        "checked_at": _timestamp(shard.get("checked_at")),
                    }
                    shard_models = shard.get("models")
                    if isinstance(shard_models, dict):
                        priced_entries: list[
                            tuple[dict[str, Any], dict[str, Any]]
                        ] = []
                        for entry in shard_models.values():
                            if not isinstance(entry, dict):
                                continue
                            pricing = entry.get("pricing")
                            if not isinstance(pricing, dict):
                                continue
                            priced = copy.deepcopy(pricing)
                            source = dict(base_source)
                            source["model"] = str(entry.get("id") or "")
                            priced["source"] = source
                            priced_entries.append((entry, priced))
                        for entry, priced in priced_entries:
                            for key in model_lookup_keys(entry.get("id")):
                                entries.setdefault(key.lower(), priced)
                        for entry, priced in priced_entries:
                            for key in model_lookup_keys(
                                entry.get("canonical_id")
                            ):
                                entries.setdefault(key.lower(), priced)
                for cached in self.models.values():
                    if not isinstance(cached, dict):
                        continue
                    if (
                        str(cached.get("provider") or "").strip().lower()
                        != provider.id.strip().lower()
                    ):
                        continue
                    pricing = cached.get("pricing")
                    if not isinstance(pricing, dict):
                        continue
                    priced = copy.deepcopy(pricing)
                    model_key = str(cached.get("model") or "").strip()
                    slug = urllib.parse.quote(model_key, safe="-._")
                    priced["source"] = {
                        "type": "litellm",
                        "label": "LiteLLM",
                        "provider": provider.id,
                        "model": model_key,
                        "url": LITELLM_MODEL_URL.format(slug=slug),
                        "checked_at": _timestamp(
                            cached.get("checked_at")
                        ),
                    }
                    for key in model_lookup_keys(model_key):
                        entries.setdefault(key.lower(), priced)
                if entries:
                    result[provider.id] = entries
            return result

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        providers_payload: dict[str, dict[str, Any]] = {}
        mapped_providers: dict[str, str] = {}
        for provider in self.config.providers:
            dev_id = self._resolve_dev_provider_id(provider)
            if not dev_id:
                if self.index.get("providers") is not None and bool(
                    self.index.get("providers")
                ):
                    mapped_providers[provider.id] = ""
                continue
            mapped_providers[provider.id] = dev_id
            shard = self.providers.get(dev_id)
            if not isinstance(shard, dict):
                continue
            providers_payload[dev_id] = {
                "hash": str(shard.get("hash") or ""),
                "checked_at": _timestamp(shard.get("checked_at")),
                "error_at": _timestamp(shard.get("error_at")),
                "model_count": len(shard.get("models") or {}),
                "source_url": MODELS_DEV_PROVIDER_URL.format(
                    provider=urllib.parse.quote(str(dev_id), safe="")
                ),
            }
        fallbacks: dict[str, dict[str, Any]] = {}
        for model_key, cached in self.models.items():
            if not isinstance(cached, dict):
                continue
            slug = str(cached.get("model") or model_key)
            fallbacks[model_key] = {
                "provider": str(cached.get("provider") or ""),
                "model": slug,
                "checked_at": _timestamp(cached.get("checked_at")),
                "found": isinstance(cached.get("pricing"), dict),
                "not_found": bool(cached.get("not_found")),
                "error": bool(cached.get("error")),
                "source_url": LITELLM_MODEL_URL.format(
                    slug=urllib.parse.quote(slug, safe="-._")
                ),
            }
        timestamps = [
            _timestamp(self.index.get("checked_at")),
            *[
                _timestamp(item.get("checked_at"))
                for item in self.providers.values()
                if isinstance(item, dict)
            ],
            *[
                _timestamp(item.get("checked_at"))
                for item in self.models.values()
                if isinstance(item, dict)
            ],
        ]
        return {
            "enabled": bool(self.config.pricing_remote_enabled),
            "litellm_fallback": bool(
                self.config.pricing_litellm_fallback
            ),
            "updated_at": max(timestamps or [0.0]),
            "index": {
                "checked_at": _timestamp(self.index.get("checked_at")),
                "provider_count": len(self.index.get("providers") or {}),
            },
            "mapped_providers": mapped_providers,
            "providers": providers_payload,
            "model_fallbacks": fallbacks,
            "model_fallback_count": sum(
                1 for item in fallbacks.values() if item.get("found")
            ),
            "error": self.last_error,
        }


def _timestamp(value: Any) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0
