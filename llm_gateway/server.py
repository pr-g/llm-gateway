from __future__ import annotations

import json
import re
import secrets
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from .api.admin import build_admin_overview
from .api.models import build_health_payload, build_models_payload
from .api.stats import query_stats_api
from .catalog import CatalogSyncer
from .config import Config
from .constants import LOG
from .proxy import ProxyMixin
from .runtime import is_ip_allowed, redact_sensitive_text
from .stats import StatsStore, detect_client
from .web_assets import (
    page_path,
    render_page,
    resolve_static_asset,
    resolve_vendor_asset,
)


class GatewayHandler(ProxyMixin, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "llm-gateway/1.0"
    disable_nagle_algorithm = True

    config: Config
    syncer: CatalogSyncer
    stats: StatsStore

    def log_message(self, fmt: str, *args: object) -> None:
        message = redact_sensitive_text(fmt % args)
        request_id = getattr(self, "_request_id", "")
        if request_id:
            LOG.info(
                "request_id=%s %s - %s",
                request_id,
                self.address_string(),
                message,
            )
        else:
            LOG.info("%s - %s", self.address_string(), message)

    def _ensure_request_id(self) -> str:
        existing = getattr(self, "_request_id", "")
        if existing:
            return str(existing)
        raw = str(self.headers.get("X-Request-ID", "") or "").strip()
        if raw and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", raw):
            request_id = raw
        else:
            request_id = f"req_{secrets.token_hex(16)}"
        self._request_id = request_id
        return request_id

    def _send_json(
        self,
        status: int,
        payload: object,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        extra = extra_headers or {}
        request_id = getattr(self, "_request_id", "")
        if request_id and not any(
            str(key).lower() == "x-request-id" for key in extra
        ):
            self.send_header("X-Request-ID", request_id)
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_protocol_error(
        self,
        route: str,
        status: int,
        message: str,
        error_type: str = "invalid_request_error",
        code: str = "",
    ) -> None:
        if route == "/v1/messages":
            anthropic_types = {
                400: "invalid_request_error",
                401: "authentication_error",
                403: "permission_error",
                404: "not_found_error",
                429: "rate_limit_error",
                503: "overloaded_error",
            }
            payload = {
                "type": "error",
                "error": {
                    "type": anthropic_types.get(status, "api_error"),
                    "message": message,
                },
            }
        else:
            error: dict[str, object] = {
                "message": message,
                "type": error_type,
            }
            if code:
                error["code"] = code
            payload = {"error": error}
        self._send_json(status, payload)

    def _send_html(
        self,
        path: Path,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = render_page(
            path, str(getattr(self.config, "ui_language", "en"))
        )
        if body is None:
            self._send_json(
                404,
                {
                    "error": {
                        "message": f"{path.name} not found",
                        "type": "not_found",
                    }
                },
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_static_asset(
        self,
        resolved: tuple[Path, str] | None,
        missing_message: str,
    ) -> None:
        if resolved is None:
            self._send_json(
                404,
                {
                    "error": {
                        "message": missing_message,
                        "type": "not_found",
                    }
                },
            )
            return
        asset_path, content_type = resolved
        body = asset_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _client_ip(self) -> str:
        raw = str(self.client_address[0] if self.client_address else "")
        if raw.startswith("::ffff:"):
            return raw[7:]
        return raw

    def _extract_access_token(self) -> str:
        auth = self.headers.get("Authorization", "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        api_key = self.headers.get("x-api-key", "").strip()
        if api_key:
            return api_key
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        values = query.get("token")
        if values and str(values[0]).strip():
            return str(values[0]).strip()
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            if key.strip() == "llm_gateway_token" and value.strip():
                return value.strip()
        return ""

    def _match_access_token(self, token: str) -> str | None:
        return self.config.match_access_token(token)

    def _resolve_token_label(self) -> str:
        matched = self._match_access_token(self._extract_access_token())
        if matched is not None:
            return matched
        if not self.config.has_access_tokens():
            return "anonymous"
        return "unknown"

    def _send_unauthorized(self, route: str) -> None:
        accept = self.headers.get("Accept", "")
        if route in (
            "/",
            "/dashboard",
            "/dashboard.html",
            "/admin",
            "/admin/providers",
            "/admin/models",
            "/admin/system",
            "/admin/api-keys",
        ) and ("text/html" in accept.lower() or "*/*" in accept):
            body = (
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<title>LLM Gateway - Unauthorized</title></head><body "
                "style=\"font-family:sans-serif;padding:32px;max-width:640px;margin:auto\">"
                "<h2>需要 API Key</h2>"
                "<p>请使用带 API Key 的地址访问看板：<code>/?token=你的 API Key</code>，"
                "或配置反向代理认证。</p></body></html>"
            ).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if route == "/v1/messages":
            payload = {
                "type": "error",
                "error": {
                    "type": "authentication_error",
                    "message": "invalid gateway API key",
                },
            }
        else:
            payload = {
                "error": {
                    "message": "invalid gateway API key",
                    "type": "authentication_error",
                }
            }
        self._send_json(
            401,
            payload,
            extra_headers={"WWW-Authenticate": "Bearer"},
        )

    def _check_access(self, route: str, method: str) -> bool:
        client_ip = self._client_ip()
        if not is_ip_allowed(client_ip, self.config.access_allowed_ips):
            self._send_protocol_error(
                route,
                403,
                "forbidden: client IP not allowed",
                error_type="forbidden",
                code="forbidden",
            )
            return False

        if method == "POST" and route.startswith("/api/"):
            return True

        if method == "GET" and (
            route in (
                "/",
                "/dashboard",
                "/dashboard.html",
                "/token",
                "/token.html",
                "/admin",
                "/admin/providers",
                "/admin/models",
                "/admin/system",
                "/admin/api-keys",
                "/health",
                "/healthz",
                "/v1/models",
                "/v1/model_catalog.json",
            )
            or route.startswith("/api/")
            or route.startswith("/static/")
            or route.startswith("/vendor/")
        ):
            return True
        if not self.config.has_access_tokens():
            return True
        if self._match_access_token(self._extract_access_token()) is not None:
            return True
        self._send_unauthorized(route)
        return False

    def _read_body(self) -> bytes:
        transfer_encoding = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in transfer_encoding:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    continue
                size = int(line.split(b";", 1)[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length else b""

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, x-api-key, Content-Type, anthropic-version, anthropic-beta, X-Request-ID",
        )
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        if not self._check_access(route, "GET"):
            return

        def q(name: str, default: str = "") -> str:
            values = query.get(name)
            return str(values[0]) if values else default

        if route == "/api/hello":
            self._send_json(200, {"status": "ok"})
            return
        if route in ("/health", "/healthz"):
            self._send_json(200, build_health_payload(self.config))
            return
        if route == "/api/admin/overview":
            self._send_json(
                200,
                build_admin_overview(self.config, self.syncer, self.stats),
            )
            return
        if route in (
            "/",
            "/dashboard",
            "/dashboard.html",
            "/admin",
            "/admin/providers",
            "/admin/models",
            "/admin/system",
            "/admin/api-keys",
            "/token",
            "/token.html",
        ):
            page_name = (
                "admin.html"
                if route.startswith("/admin")
                or route in ("/token", "/token.html")
                else "dashboard.html"
            )
            cookie_headers: dict[str, str] = {}
            query_token = q("token")
            if (
                query_token
                and self._match_access_token(query_token) is not None
            ):
                cookie_headers["Set-Cookie"] = (
                    f"llm_gateway_token={query_token}; Path=/; HttpOnly; "
                    "SameSite=Strict; Max-Age=2592000"
                )
            self._send_html(page_path(page_name), extra_headers=cookie_headers)
            return
        if route.startswith("/static/"):
            self._send_static_asset(
                resolve_static_asset(route), "static asset not found"
            )
            return
        if route.startswith("/vendor/"):
            self._send_static_asset(
                resolve_vendor_asset(route), "vendor asset not found"
            )
            return
        if route == "/v1/model_catalog.json":
            try:
                catalog = self.syncer.codex_catalog(force=False)
            except Exception as exc:
                LOG.warning("model catalog request failed", exc_info=True)
                self._send_json(
                    502,
                    {
                        "error": {
                            "message": str(exc),
                            "type": "api_error",
                        }
                    },
                )
                return
            self._send_json(200, catalog)
            return
        if route == "/v1/models":
            self._send_json(
                200, build_models_payload(self.config, self.syncer)
            )
            return
        stats_payload = query_stats_api(self.stats, route, q)
        if stats_payload is not None:
            self._send_json(200, stats_payload)
            return
        self._send_json(
            404,
            {
                "error": {
                    "message": "not found",
                    "type": "invalid_request_error",
                }
            },
        )

    def do_HEAD(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        self._ensure_request_id()
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/")
        if not self._check_access(route, "POST"):
            return
        try:
            body = self._read_body()
            payload = json.loads(body or b"{}")
        except Exception as exc:
            self._send_protocol_error(
                route,
                400,
                f"invalid JSON: {exc}",
                error_type="invalid_request_error",
                code="invalid_json",
            )
            return
        if not isinstance(payload, dict):
            self._send_protocol_error(
                route,
                400,
                "request body must be a JSON object",
                error_type="invalid_request_error",
                code="invalid_request",
            )
            return

        if route == "/api/access/apply":
            if not self.config.access_apply_enabled:
                self._send_protocol_error(
                    route,
                    403,
                    "token application is disabled",
                    error_type="forbidden",
                    code="forbidden",
                )
                return
            try:
                issued = self.config.apply_access_token(
                    payload.get("label") or payload.get("name")
                )
            except ValueError as exc:
                self._send_protocol_error(
                    route,
                    400,
                    str(exc),
                    error_type="invalid_request_error",
                    code="invalid_label",
                )
                return
            except Exception:
                LOG.exception("access token application failed")
                self._send_protocol_error(
                    route,
                    500,
                    "failed to issue access token",
                    error_type="api_error",
                    code="token_store_error",
                )
                return
            LOG.info(
                "issued access token label=%s client=%s",
                issued["label"],
                self._client_ip(),
            )
            issued["default_model"] = self.config.default_model
            self._send_json(201, issued)
            return

        if route == "/api/access/revoke":
            try:
                revoked = self.config.revoke_access_token(
                    payload.get("id")
                )
            except ValueError as exc:
                self._send_protocol_error(
                    route,
                    400,
                    str(exc),
                    error_type="invalid_request_error",
                    code="invalid_token_id",
                )
                return
            except LookupError as exc:
                self._send_protocol_error(
                    route,
                    404,
                    str(exc),
                    error_type="invalid_request_error",
                    code="token_not_found",
                )
                return
            except Exception:
                LOG.exception("access token revocation failed")
                self._send_protocol_error(
                    route,
                    500,
                    "failed to revoke access token",
                    error_type="api_error",
                    code="token_store_error",
                )
                return
            LOG.info(
                "revoked access token label=%s client=%s",
                revoked["label"],
                self._client_ip(),
            )
            self._send_json(
                200,
                {
                    "token": revoked,
                    "tokens": self.config.list_access_tokens(),
                },
            )
            return

        if route == "/api/models/refresh":
            try:
                catalog = self.syncer.sync(force=True, manual=True)
            except Exception as exc:
                LOG.warning("manual model catalog refresh failed", exc_info=True)
                self._send_json(
                    502,
                    {
                        "error": {
                            "message": str(exc),
                            "type": "api_error",
                        }
                    },
                )
                return
            slugs = [
                str(item.get("slug"))
                for item in (catalog.get("models") or [])
                if isinstance(item, dict)
                and item.get("slug")
                and str(item.get("visibility") or "list") != "hide"
            ]
            self._send_json(
                200,
                {
                    "count": len(slugs),
                    "models": slugs,
                    "pricing": self.syncer.pricing_snapshot(),
                },
            )
            return

        if route == "/api/admin/models/visibility":
            model_id = str(payload.get("model") or "").strip()
            enabled = payload.get("enabled")
            if not model_id or not isinstance(enabled, bool):
                self._send_json(
                    400,
                    {
                        "error": {
                            "message": "model and boolean enabled are required",
                            "type": "invalid_request_error",
                        }
                    },
                )
                return
            try:
                known = {
                    str(item.get("slug") or "").strip()
                    for item in self.syncer.all_provider_models(
                        force=False, allow_remote=False
                    )
                    if isinstance(item, dict)
                }
            except Exception:
                known = set()
            if not known:
                try:
                    known = {
                        str(item.get("slug") or "").strip()
                        for item in self.syncer.all_provider_models(
                            force=False
                        )
                        if isinstance(item, dict)
                    }
                except Exception:
                    known = set()
            if model_id not in known:
                self._send_json(
                    404,
                    {
                        "error": {
                            "message": f"model not found: {model_id}",
                            "type": "invalid_request_error",
                        }
                    },
                )
                return
            try:
                is_enabled = self.config.set_model_excluded(
                    model_id, not enabled
                )
                catalog = self.syncer.rebuild_catalog_from_cache()
            except Exception as exc:
                LOG.warning("model visibility update failed", exc_info=True)
                self._send_json(
                    500,
                    {
                        "error": {
                            "message": str(exc),
                            "type": "api_error",
                        }
                    },
                )
                return
            count = sum(
                1
                for item in (catalog.get("models") or [])
                if isinstance(item, dict)
                and str(item.get("visibility") or "list") != "hide"
            )
            self._send_json(
                200,
                {
                    "model": model_id,
                    "enabled": is_enabled,
                    "excluded": not is_enabled,
                    "count": count,
                },
            )
            return

        client = detect_client(self.headers.get("User-Agent", ""))
        token_label = self._resolve_token_label()
        try:
            if route == "/v1/responses":
                self._handle_proxy_route(
                    route, payload, "chat", client, token_label
                )
            elif route == "/v1/messages":
                self._handle_proxy_route(
                    route, payload, "messages", client, token_label
                )
            elif route == "/v1/chat/completions":
                self._handle_proxy_route(
                    route, payload, "chat", client, token_label
                )
            else:
                self._send_json(
                    404,
                    {
                        "error": {
                            "message": "not found",
                            "type": "invalid_request_error",
                        }
                    },
                )
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            LOG.exception("proxy request failed")
            try:
                self._send_json(
                    502,
                    {"error": {"message": str(exc), "type": "api_error"}},
                )
            except Exception:
                pass
