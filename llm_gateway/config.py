from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

from .constants import (
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_MAX_BYTES,
    LOG,
    MAX_DYNAMIC_ACCESS_TOKEN_RECORDS,
    MAX_DYNAMIC_ACCESS_TOKENS,
    STATE_DIR,
)
from .pricing import PricingTable
from .providers import ProviderSpec, parse_provider_dict
from .routing import RouteDecision, is_model_excluded
from .runtime import expand_path
from .stats.quota import parse_quota_rules


def _optional_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return None


def _resolve_bool_option(
    *values: object,
    default: bool,
) -> bool:
    for value in values:
        parsed = _optional_bool(value)
        if parsed is not None:
            return parsed
    return default


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _warn_legacy_model_endpoint(provider: ProviderSpec) -> None:
    legacy_models_url = provider.endpoints.get("models")
    if not legacy_models_url:
        return
    if provider.models_url and provider.models_url != legacy_models_url:
        LOG.warning(
            "provider %s sets both models_url and legacy endpoints.models "
            "with different URLs; models_url takes precedence (%s)",
            provider.id,
            provider.models_url,
        )
    elif provider.models_url:
        LOG.warning(
            "provider %s duplicates models_url as legacy endpoints.models; "
            "remove endpoints.models",
            provider.id,
        )
    else:
        LOG.warning(
            "provider %s uses legacy endpoints.models; configure models_url "
            "instead",
            provider.id,
        )


class Config:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.raw = raw
        self._config_write_lock = threading.Lock()

        listen = raw.get("listen", {})
        self.listen_host = str(listen.get("host", "127.0.0.1"))
        self.listen_port = int(listen.get("port", 8787))
        self.codex_catalog_path = expand_path(
            str(raw.get("codex_catalog_path", "") or "")
        )
        raw_model_cache_path = str(raw.get("model_cache_path") or "").strip()
        if raw_model_cache_path:
            self.model_cache_path = expand_path(raw_model_cache_path)
        elif self.codex_catalog_path:
            catalog_path = Path(self.codex_catalog_path)
            self.model_cache_path = str(
                catalog_path.with_name(f"{catalog_path.stem}.cache.json")
            )
        else:
            self.model_cache_path = str(STATE_DIR / "models-cache.json")
        raw_stats = raw.get("stats")
        pricing_cfg = (
            raw_stats.get("pricing", {})
            if isinstance(raw_stats, dict)
            else {}
        )
        if not isinstance(pricing_cfg, dict):
            pricing_cfg = {}
        self.pricing_config = copy.deepcopy(pricing_cfg)
        remote_cfg = pricing_cfg.get("remote")
        if not isinstance(remote_cfg, dict):
            remote_cfg = {}
        self.pricing_remote_enabled = _resolve_bool_option(
            remote_cfg.get("enabled"),
            raw.get("pricing_remote_enabled"),
            os.environ.get("LLM_GATEWAY_PRICING_REMOTE"),
            default=True,
        )
        self.pricing_litellm_fallback = _resolve_bool_option(
            remote_cfg.get("litellm_fallback"),
            raw.get("pricing_litellm_fallback"),
            os.environ.get("LLM_GATEWAY_PRICING_LITELLM"),
            default=True,
        )
        pricing_cache_path = str(
            remote_cfg.get("cache_path")
            or raw.get("pricing_cache_path")
            or ""
        ).strip()
        if not pricing_cache_path:
            pricing_cache_path = str(
                Path(self.model_cache_path).with_name("pricing-cache.json")
            )
        self.pricing_cache_path = expand_path(pricing_cache_path)
        self.pricing_litellm_max_models = max(
            1,
            min(
                50,
                _optional_int(remote_cfg.get("litellm_max_models"))
                or _optional_int(raw.get("pricing_litellm_max_models"))
                or 8,
            ),
        )
        raw_provider_map = remote_cfg.get("providers")
        if not isinstance(raw_provider_map, dict):
            raw_provider_map = raw.get("pricing_providers")
        self.pricing_provider_map = {
            str(key).strip().lower(): str(value).strip().lower()
            for key, value in (
                raw_provider_map.items()
                if isinstance(raw_provider_map, dict)
                else []
            )
            if str(key).strip() and str(value).strip()
        }

        self.default_model = str(raw.get("default_model") or "")
        self.default_provider = str(
            raw.get("default_provider") or ""
        ).strip()
        self.model_aliases = {
            str(k): str(v)
            for k, v in (raw.get("model_aliases") or {}).items()
        }
        self.excluded_models = {
            str(x) for x in (raw.get("excluded_models") or []) if str(x)
        }
        self.hide_legacy_model_names = bool(
            raw.get("hide_legacy_model_names", False)
        )
        self.catalog_refresh_interval_sec = max(
            0, int(raw.get("catalog_refresh_interval_sec", 300) or 0)
        )
        raw_language = str(
            raw.get("language") or raw.get("ui_language") or "en"
        ).strip().lower()
        if raw_language.startswith("zh"):
            self.ui_language = "zh"
        elif raw_language.startswith("en"):
            self.ui_language = "en"
        else:
            LOG.warning(
                "invalid language %r in config; falling back to en",
                raw_language,
            )
            self.ui_language = "en"

        self.providers: list[ProviderSpec] = []
        raw_reasoning_profiles = raw.get("reasoning_profiles")
        raw_providers = raw.get("providers")
        if isinstance(raw_providers, list):
            for item in raw_providers:
                if isinstance(item, dict):
                    spec = parse_provider_dict(
                        item,
                        reasoning_profiles=raw_reasoning_profiles,
                    )
                    if spec is not None:
                        self.providers.append(spec)

        existing_ids = {p.id for p in self.providers}
        for item in raw.get("extra_upstreams") or []:
            if isinstance(item, dict):
                spec = parse_provider_dict(
                    item,
                    reasoning_profiles=raw_reasoning_profiles,
                )
                if spec is not None and spec.id not in existing_ids:
                    self.providers.append(spec)
                    existing_ids.add(spec.id)

        for provider in self.providers:
            _warn_legacy_model_endpoint(provider)

        stats_cfg = raw.get("stats") if isinstance(raw.get("stats"), dict) else {}
        self.stats_enabled = bool(stats_cfg.get("enabled", True))
        db_default = str(STATE_DIR / "usage.db")
        self.stats_db_path = expand_path(
            str(stats_cfg.get("db_path") or db_default)
        )
        self.stats_retention_days = max(
            1, int(stats_cfg.get("retention_days", 180) or 180)
        )
        records_cfg = (
            stats_cfg.get("records")
            if isinstance(stats_cfg.get("records"), dict)
            else {}
        )
        self.stats_record_content = bool(
            records_cfg.get(
                "enabled",
                stats_cfg.get("record_content", True),
            )
        )
        self.stats_content_retention_days = max(
            1,
            int(
                records_cfg.get("retention_days")
                or stats_cfg.get("content_retention_days")
                or 30
            ),
        )
        try:
            self.stats_content_max_bytes = max(
                0,
                int(
                    records_cfg.get("max_bytes")
                    if records_cfg.get("max_bytes") is not None
                    else 2 * 1024 * 1024
                ),
            )
        except (TypeError, ValueError):
            self.stats_content_max_bytes = 2 * 1024 * 1024
        try:
            self.stats_content_max_rows = max(
                0,
                int(
                    records_cfg.get("max_rows")
                    if records_cfg.get("max_rows") is not None
                    else 2000
                ),
            )
        except (TypeError, ValueError):
            self.stats_content_max_rows = 2000
        try:
            self.stats_content_max_total_bytes = max(
                0,
                int(
                    records_cfg.get("max_total_bytes")
                    if records_cfg.get("max_total_bytes") is not None
                    else 5 * 1024 * 1024 * 1024
                ),
            )
        except (TypeError, ValueError):
            self.stats_content_max_total_bytes = 5 * 1024 * 1024 * 1024
        logging_cfg = (
            raw.get("logging") if isinstance(raw.get("logging"), dict) else {}
        )
        default_log_path = Path(self.stats_db_path).parent / "gateway.log"
        self.log_path = expand_path(
            str(logging_cfg.get("file") or default_log_path)
        )
        try:
            self.log_max_bytes = max(
                1024 * 1024,
                int(
                    logging_cfg.get("max_bytes")
                    or DEFAULT_LOG_MAX_BYTES
                ),
            )
        except (TypeError, ValueError):
            self.log_max_bytes = DEFAULT_LOG_MAX_BYTES
        try:
            self.log_backup_count = max(
                1,
                int(
                    logging_cfg.get("backup_count")
                    or DEFAULT_LOG_BACKUP_COUNT
                ),
            )
        except (TypeError, ValueError):
            self.log_backup_count = DEFAULT_LOG_BACKUP_COUNT
        self.pricing = PricingTable(self.pricing_config)
        quota_raw = stats_cfg.get("quota")
        if quota_raw is None:
            quota_raw = stats_cfg.get("limits")
        if quota_raw is None:
            quota_raw = raw.get("quota") or raw.get("limits")
        _, self.quota_rules = parse_quota_rules(quota_raw)

        access_cfg = raw.get("access") if isinstance(raw.get("access"), dict) else {}
        self.access_allowed_ips = [
            str(item).strip()
            for item in (access_cfg.get("allowed_ips") or [])
            if str(item).strip()
        ]
        legacy_access_token = str(access_cfg.get("token") or "").strip()
        legacy_access_token_label = (
            str(access_cfg.get("token_label") or "default").strip()
            or "default"
        )
        self.access_tokens: dict[str, str] = {}
        if legacy_access_token:
            self.access_tokens[legacy_access_token] = (
                legacy_access_token_label
            )
        raw_user_tokens = access_cfg.get("user_tokens")
        if isinstance(raw_user_tokens, dict):
            for label, token in raw_user_tokens.items():
                self._register_access_token(label, token)
        elif isinstance(raw_user_tokens, list):
            for item in raw_user_tokens:
                if isinstance(item, dict):
                    label = (
                        item.get("label")
                        or item.get("name")
                        or item.get("user")
                    )
                    token = item.get("token") or item.get("value")
                    self._register_access_token(label, token)
        self.access_apply_enabled = bool(
            access_cfg.get("apply_enabled", True)
        )
        raw_token_store = str(
            access_cfg.get("token_store_path") or ""
        ).strip()
        if raw_token_store:
            self.access_token_store_path = expand_path(raw_token_store)
        else:
            self.access_token_store_path = str(
                Path(self.stats_db_path).parent / "access-tokens.json"
            )
        self.access_dynamic_records: list[dict[str, str]] = []
        self.access_dynamic_tokens: dict[str, str] = {}
        self._access_token_lock = threading.Lock()
        self._load_dynamic_access_tokens()

    def _register_access_token(self, label: object, token: object) -> None:
        label_text = str(label or "").strip()
        token_text = str(token or "").strip()
        if label_text and token_text and token_text not in self.access_tokens:
            self.access_tokens[token_text] = label_text

    def _load_dynamic_access_tokens(self) -> None:
        path = Path(self.access_token_store_path)
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            LOG.warning(
                "failed to read access token store %s", path, exc_info=True
            )
            return
        records = raw.get("tokens") if isinstance(raw, dict) else raw
        if not isinstance(records, list):
            return
        seen_digests: set[str] = set()
        for item in records:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            digest = str(item.get("token_sha256") or "").strip().lower()
            created_at = str(item.get("created_at") or "")
            if not label or len(digest) != 64:
                continue
            try:
                int(digest, 16)
            except ValueError:
                continue
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
            record = {
                "label": label,
                "token_sha256": digest,
                "created_at": created_at,
            }
            revoked_at = str(item.get("revoked_at") or "").strip()
            if revoked_at:
                record["revoked_at"] = revoked_at
            self.access_dynamic_records.append(record)
            if not revoked_at:
                self.access_dynamic_tokens[digest] = label

    def _save_dynamic_access_tokens(
        self, records: list[dict[str, str]]
    ) -> None:
        path = Path(self.access_token_store_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps({"tokens": records}, ensure_ascii=False, indent=2)
            + "\n"
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", dir=str(path.parent)
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def has_access_tokens(self) -> bool:
        return bool(self.access_tokens or self.access_dynamic_records)

    def local_access_token(self) -> str:
        for token, label in self.access_tokens.items():
            if label.casefold() == "local":
                return token
        return next(iter(self.access_tokens), "")

    def match_access_token(self, token: object) -> str | None:
        presented = str(token or "").strip()
        if not presented:
            return None
        presented_bytes = presented.encode("utf-8")
        for configured, label in self.access_tokens.items():
            if hmac.compare_digest(
                presented_bytes, configured.encode("utf-8")
            ):
                return label
        digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        with self._access_token_lock:
            return self.access_dynamic_tokens.get(digest)

    @staticmethod
    def _dynamic_access_token_id(digest: str) -> str:
        return digest[:16]

    def _dynamic_access_token_payload(
        self, record: dict[str, str]
    ) -> dict[str, object]:
        revoked_at = str(record.get("revoked_at") or "")
        digest = str(record.get("token_sha256") or "")
        return {
            "id": self._dynamic_access_token_id(digest),
            "label": str(record.get("label") or ""),
            "created_at": str(record.get("created_at") or ""),
            "revoked_at": revoked_at,
            "status": "revoked" if revoked_at else "active",
        }

    def list_access_tokens(self) -> list[dict[str, object]]:
        with self._access_token_lock:
            records = list(self.access_dynamic_records)
        return [
            self._dynamic_access_token_payload(record)
            for record in reversed(records)
        ]

    def apply_access_token(self, label: object) -> dict[str, str]:
        label_text = str(label or "").strip()
        if not label_text:
            raise ValueError("请填写名称或用途")
        if len(label_text) > 40:
            raise ValueError("名称最多 40 个字符")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in label_text):
            raise ValueError("名称包含非法字符")
        reserved = {"local", "anonymous", "legacy"} | {
            value.casefold() for value in self.access_tokens.values()
        }
        if label_text.casefold() in reserved:
            raise ValueError("该名称已被占用，请更换名称")
        with self._access_token_lock:
            active_count = sum(
                1
                for record in self.access_dynamic_records
                if not record.get("revoked_at")
            )
            if active_count >= MAX_DYNAMIC_ACCESS_TOKENS:
                raise ValueError("API Key 数量已达上限，请联系管理员")
            for _ in range(5):
                token = secrets.token_urlsafe(32)
                digest = hashlib.sha256(
                    token.encode("utf-8")
                ).hexdigest()
                if (
                    digest not in self.access_dynamic_tokens
                    and token not in self.access_tokens
                ):
                    break
            else:
                raise ValueError("生成 API Key 失败，请重试")
            created_at = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
            record = {
                "label": label_text,
                "token_sha256": digest,
                "created_at": created_at,
            }
            records = [*self.access_dynamic_records, record]
            while len(records) > MAX_DYNAMIC_ACCESS_TOKEN_RECORDS:
                revoked_index = next(
                    (
                        index
                        for index, item in enumerate(records)
                        if item.get("revoked_at")
                    ),
                    None,
                )
                if revoked_index is None:
                    break
                records.pop(revoked_index)
            self._save_dynamic_access_tokens(records)
            self.access_dynamic_records = records
            self.access_dynamic_tokens[digest] = label_text
        return {
            "id": self._dynamic_access_token_id(digest),
            "label": label_text,
            "token": token,
            "created_at": created_at,
        }

    def revoke_access_token(self, token_id: object) -> dict[str, object]:
        normalized = str(token_id or "").strip().lower()
        if len(normalized) != 16:
            raise ValueError("无效的 API Key 记录")
        try:
            int(normalized, 16)
        except ValueError as exc:
            raise ValueError("无效的 API Key 记录") from exc
        with self._access_token_lock:
            for index, record in enumerate(self.access_dynamic_records):
                digest = str(record.get("token_sha256") or "")
                if self._dynamic_access_token_id(digest) != normalized:
                    continue
                if record.get("revoked_at"):
                    return self._dynamic_access_token_payload(record)
                revoked_at = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                )
                updated = {**record, "revoked_at": revoked_at}
                records = list(self.access_dynamic_records)
                records[index] = updated
                self._save_dynamic_access_tokens(records)
                self.access_dynamic_records = records
                self.access_dynamic_tokens.pop(digest, None)
                return self._dynamic_access_token_payload(updated)
        raise LookupError("API Key 记录不存在")

    def provider_by_id(self, provider_id: str) -> ProviderSpec | None:
        for provider in self.providers:
            if provider.id == provider_id:
                return provider
        return None

    def _write_config(self, raw: dict[str, object]) -> None:
        rendered = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
        try:
            mode = self.path.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=str(self.path.parent)
        )
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as handle:
                handle.write(rendered.encode("utf-8"))
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def set_model_excluded(self, model_id: object, excluded: bool) -> bool:
        value = str(model_id or "").strip()
        if not value:
            raise ValueError("model is required")
        with self._config_write_lock:
            current = [
                str(item).strip()
                for item in (self.raw.get("excluded_models") or [])
                if str(item).strip()
            ]
            if excluded:
                if value not in current:
                    current.append(value)
            else:
                current = [item for item in current if item != value]
            updated = copy.deepcopy(self.raw)
            updated["excluded_models"] = current
            self._write_config(updated)
            self.raw = updated
            self.excluded_models = set(current)
            return not is_model_excluded(value, self.excluded_models)

    def match_provider(self, model: object) -> ProviderSpec | None:
        value = str(model or "").strip()
        if not value:
            return None
        best_match: tuple[int, ProviderSpec] | None = None
        for provider in self.providers:
            for prefix in provider.all_match_prefixes():
                if prefix and value.startswith(prefix):
                    if best_match is None or len(prefix) > best_match[0]:
                        best_match = (len(prefix), provider)
        return best_match[1] if best_match is not None else None

    def route_model(
        self, model: object, kind: str = "chat"
    ) -> RouteDecision | None:
        value = str(model or "").strip()
        if not value:
            value = self.default_model
        if value in self.model_aliases:
            value = self.model_aliases[value]
        if is_model_excluded(value, self.excluded_models):
            return None

        provider = self.match_provider(value)
        if (
            provider is None
            and self.default_provider
            and "/" not in value
        ):
            provider = self.provider_by_id(self.default_provider)
        if provider is None:
            return None

        upstream_model = provider.rewrite_model(value)
        canonical = provider.canonical_model_name(value, upstream_model)
        if is_model_excluded(canonical, self.excluded_models):
            return None
        return RouteDecision(
            provider=provider,
            requested_model=value,
            upstream_model=upstream_model,
            canonical_model=canonical,
        )
