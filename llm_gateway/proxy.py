from __future__ import annotations

import http.client
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .constants import LOG
from .errors import UnsupportedFeatureError
from .http_utils import parse_upstream_url
from .protocols import (
    anthropic_messages_to_responses_json,
    build_chat_tool_bindings,
    chat_completions_to_responses_json,
    normalize_responses_payload,
    responses_to_anthropic_messages,
    responses_to_chat_completions,
    stream_anthropic_messages_as_responses,
    stream_chat_completions_as_responses,
)
from .providers import ProviderSpec
from .reasoning import extract_reasoning_effort
from .routing import (
    RouteDecision,
    native_protocol_label,
    protocol_for_route,
    resolve_provider_protocol,
)
from .stats import QuotaEvaluation, UsageMetrics, UsageTap


@dataclass
class _ProxyResult:
    status: int
    error_type: str
    metrics: UsageMetrics
    upstream_request_body: str = ""
    upstream_response_body: str = ""
    response_body: str = ""
    forwarded: bool = False


class _PayloadBuffer:
    def __init__(self, limit: int):
        self.limit = max(0, int(limit or 0))
        self._chunks: list[bytes] = []
        self._size = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self.limit > 0:
            remaining = self.limit - self._size
            if remaining <= 0:
                return
            if len(chunk) > remaining:
                chunk = chunk[:remaining]
        self._chunks.append(chunk)
        self._size += len(chunk)

    def text(self) -> str:
        return b"".join(self._chunks).decode("utf-8", errors="replace")


class _CaptureReader:
    def __init__(
        self, response: Any, buffer: _PayloadBuffer | None
    ) -> None:
        self._response = response
        self._buffer = buffer

    def read1(self, size: int = -1) -> bytes:
        chunk = self._response.read1(size)
        if chunk and self._buffer is not None:
            self._buffer.feed(chunk)
        return chunk

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)


class ProxyMixin:
    _quota_log_lock = threading.Lock()
    _quota_log_times: dict[tuple[str, str, str], float] = {}
    _quota_log_interval_sec = 600.0

    def _payload_capture_enabled(self) -> bool:
        return bool(
            getattr(self.stats, "enabled", False)
            and getattr(self.stats, "record_content", False)
        )

    def _payload_limit(self) -> int:
        return max(0, int(getattr(self.stats, "content_max_bytes", 0) or 0))

    def _new_payload_buffer(self) -> _PayloadBuffer | None:
        if not self._payload_capture_enabled():
            return None
        limit = self._payload_limit()
        return _PayloadBuffer(limit + 1 if limit > 0 else 0)


    def _upstream_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": self.headers.get("Accept", "*/*"),
            "Accept-Encoding": "identity",
        }
        for name in (
            "anthropic-version",
            "anthropic-beta",
            "openai-beta",
            "user-agent",
        ):
            value = self.headers.get(name)
            if value:
                headers[name] = value
        return headers

    def _provider_auth_headers(
        self,
        provider: ProviderSpec,
        route: str,
        upstream_protocol: str = "",
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        token = provider.resolve_token()
        protocol = upstream_protocol or protocol_for_route(route)
        auth_mode = provider.protocol_auth.get(protocol, "")
        if token:
            if auth_mode == "x-api-key" or (
                not auth_mode
                and route == "/v1/messages"
                and provider.anthropic_auth_header == "x-api-key"
            ):
                headers["x-api-key"] = token
            elif auth_mode in ("Authorization", "authorization"):
                headers["Authorization"] = f"Bearer {token}"
            elif auth_mode == "both":
                headers["Authorization"] = f"Bearer {token}"
                headers["x-api-key"] = token
            elif (
                not auth_mode
                and provider.anthropic_auth_header == "Authorization"
            ):
                headers["Authorization"] = f"Bearer {token}"
            else:
                headers["Authorization"] = f"Bearer {token}"
                if route == "/v1/messages":
                    headers["x-api-key"] = token
        for key, value in provider.extra_headers.items():
            headers[key] = value
        return headers

    def _relay(
        self,
        url: str,
        headers: dict[str, str],
        body: bytes,
        route: str,
        extra_response_headers: dict[str, str] | None = None,
        json_transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> _ProxyResult:
        scheme, host, port, path = parse_upstream_url(url)
        started = time.time()
        if scheme == "https":
            conn: http.client.HTTPConnection = (
                http.client.HTTPSConnection(host, port, timeout=300)
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=300)
        error_type = ""
        tap: UsageTap | None = None
        buffer = self._new_payload_buffer()
        response_started = False
        forwarded = False
        try:
            conn.request("POST", path, body=body, headers=headers)
            forwarded = True
            response = conn.getresponse()
            status = response.status
            content_type = response.getheader("Content-Type", "")
            tap = UsageTap(route, content_type, started)
            response_started = True
            if json_transform is not None and status < 400:
                raw = response.read()
                conn.close()
                transformed: bytes | None = None
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except Exception:
                    parsed = None
                if isinstance(parsed, dict):
                    try:
                        normalized = json_transform(parsed)
                    except Exception:
                        LOG.warning(
                            "response normalization failed", exc_info=True
                        )
                    else:
                        transformed = json.dumps(
                            normalized, ensure_ascii=False
                        ).encode("utf-8")
                out = transformed if transformed is not None else raw
                upstream_text = (
                    raw.decode("utf-8", errors="replace")
                    if buffer is not None
                    else ""
                )
                self.send_response(status)
                for key, value in response.getheaders():
                    if key.lower() in (
                        "transfer-encoding",
                        "connection",
                        "content-length",
                        "content-type",
                        "server",
                        "date",
                        "x-request-id",
                    ):
                        continue
                    self.send_header(key, value)
                self.send_header(
                    "Content-Type", "application/json; charset=utf-8"
                )
                self.send_header("Content-Length", str(len(out)))
                for key, value in (extra_response_headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(out)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    error_type = "client_disconnect"
                tap.feed(out)
                if buffer is not None:
                    buffer.feed(out)
                metrics = tap.finish()
                return _ProxyResult(
                    status,
                    error_type,
                    metrics,
                    upstream_response_body=upstream_text,
                    response_body=(
                        buffer.text() if buffer is not None else ""
                    ),
                    forwarded=forwarded,
                )
            self.send_response(status)
            for key, value in response.getheaders():
                if key.lower() in (
                    "transfer-encoding",
                    "connection",
                    "content-length",
                    "server",
                    "date",
                    "x-request-id",
                ):
                    continue
                self.send_header(key, value)
            for key, value in (extra_response_headers or {}).items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            client_open = True
            try:
                while True:
                    try:
                        chunk = response.read1(65536)
                    except (
                        ConnectionResetError,
                        OSError,
                        http.client.HTTPException,
                    ):
                        error_type = "upstream_disconnect"
                        break
                    if not chunk:
                        break
                    if client_open:
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            client_open = False
                            error_type = "client_disconnect"
                    tap.feed(chunk)
                    if buffer is not None:
                        buffer.feed(chunk)
            finally:
                conn.close()
            if status >= 400 and not error_type:
                error_type = f"http_{status}"
            metrics = tap.finish()
            return _ProxyResult(
                status,
                error_type,
                metrics,
                response_body=buffer.text() if buffer is not None else "",
                forwarded=forwarded,
            )
        except (BrokenPipeError, ConnectionResetError):
            return _ProxyResult(
                499, "client_disconnect", UsageMetrics(), forwarded=forwarded
            )
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            LOG.exception("relay request failed")
            if not response_started:
                try:
                    self._send_protocol_error(
                        route,
                        502,
                        str(exc),
                        error_type="api_error",
                        code="upstream_error",
                    )
                except Exception:
                    pass
            return _ProxyResult(
                502,
                "upstream_error",
                UsageMetrics(),
                response_body=str(exc),
                forwarded=forwarded,
            )

    def _proxy_responses_via_chat_completions(
        self,
        provider: ProviderSpec,
        payload: dict[str, Any],
        upstream_model: str,
        display_model: str,
        extra_response_headers: dict[str, str] | None = None,
        adapter_config: dict[str, Any] | None = None,
    ) -> _ProxyResult:
        profile = provider.reasoning_profile_for(
            (adapter_config or {}).get("profile")
        )
        tool_bindings = build_chat_tool_bindings(payload)
        try:
            chat_payload = responses_to_chat_completions(
                payload,
                upstream_model,
                profile=profile,
                tool_bindings=tool_bindings,
            )
        except UnsupportedFeatureError as exc:
            self._send_protocol_error(
                "/v1/responses",
                400,
                str(exc),
                error_type="invalid_request_error",
                code="unsupported_feature",
            )
            return _ProxyResult(
                400,
                "unsupported_feature",
                UsageMetrics(),
                response_body=str(exc),
            )
        custom_names = {
            binding.name
            for binding in tool_bindings.values()
            if binding.custom
        }
        url = provider.endpoint_url("/v1/chat/completions")
        scheme, host, port, path = parse_upstream_url(url)
        headers = self._upstream_headers()
        headers.update(
            self._provider_auth_headers(
                provider, "/v1/chat/completions", "chat_completions"
            )
        )
        body = json.dumps(chat_payload, ensure_ascii=False).encode("utf-8")
        upstream_text = (
            body.decode("utf-8", errors="replace")
            if self._payload_capture_enabled()
            else ""
        )
        started = time.time()
        if scheme == "https":
            conn: http.client.HTTPConnection = (
                http.client.HTTPSConnection(host, port, timeout=300)
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=300)
        response_started = False
        forwarded = False
        try:
            conn.request("POST", path, body=body, headers=headers)
            forwarded = True
            response = conn.getresponse()
            status = response.status
            if status != 200:
                raw = response.read()
                content_type = response.getheader(
                    "Content-Type", "application/json"
                )
                response_started = True
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                for key, value in (extra_response_headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                conn.close()
                return _ProxyResult(
                    status,
                    f"http_{status}",
                    UsageMetrics(),
                    upstream_request_body=upstream_text,
                    response_body=raw.decode("utf-8", errors="replace"),
                    forwarded=forwarded,
                )

            if chat_payload["stream"]:
                response_started = True
                self.send_response(200)
                self.send_header(
                    "Content-Type", "text/event-stream; charset=utf-8"
                )
                self.send_header("Cache-Control", "no-cache")
                for key, value in (extra_response_headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                tap = UsageTap("/v1/responses", "text/event-stream", started)
                buffer = self._new_payload_buffer()
                upstream_buffer = self._new_payload_buffer()
                error_type = ""
                client_open = True

                def emit(data: bytes) -> None:
                    nonlocal client_open, error_type
                    if client_open:
                        try:
                            self.wfile.write(data)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            client_open = False
                            error_type = "client_disconnect"
                    tap.feed(data)
                    if buffer is not None:
                        buffer.feed(data)

                try:
                    outcome = stream_chat_completions_as_responses(
                        _CaptureReader(response, upstream_buffer),
                        display_model,
                        emit,
                        custom_tool_names=custom_names,
                        tool_bindings=tool_bindings,
                    )
                    if outcome == "failed" and not error_type:
                        error_type = "upstream_stream_failed"
                except (BrokenPipeError, ConnectionResetError):
                    error_type = "client_disconnect"
                except Exception:
                    error_type = "upstream_disconnect"
                finally:
                    conn.close()
                return _ProxyResult(
                    200,
                    error_type,
                    tap.finish(),
                    upstream_request_body=upstream_text,
                    upstream_response_body=(
                        upstream_buffer.text()
                        if upstream_buffer is not None
                        else ""
                    ),
                    response_body=buffer.text() if buffer is not None else "",
                    forwarded=forwarded,
                )

            raw = response.read()
            conn.close()
            upstream_raw_text = (
                raw.decode("utf-8", errors="replace")
                if self._payload_capture_enabled()
                else ""
            )
            try:
                chat_json = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send_json(
                    502,
                    {
                        "error": {
                            "message": "invalid JSON from upstream chat endpoint",
                            "type": "api_error",
                        }
                    },
                    extra_headers=extra_response_headers,
                )
                return _ProxyResult(
                    502,
                    "upstream_invalid_json",
                    UsageMetrics(),
                    upstream_request_body=upstream_text,
                    upstream_response_body=upstream_raw_text,
                    response_body="invalid JSON from upstream chat endpoint",
                    forwarded=forwarded,
                )

            responses_json = chat_completions_to_responses_json(
                chat_json,
                display_model,
                custom_tool_names=custom_names,
                tool_bindings=tool_bindings,
            )
            body_bytes = json.dumps(
                responses_json, ensure_ascii=False
            ).encode("utf-8")
            response_started = True
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/json; charset=utf-8"
            )
            self.send_header("Content-Length", str(len(body_bytes)))
            for key, value in (extra_response_headers or {}).items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body_bytes)
            tap = UsageTap("/v1/responses", "application/json", started)
            tap.feed(body_bytes)
            return _ProxyResult(
                200,
                "",
                tap.finish(),
                upstream_request_body=upstream_text,
                upstream_response_body=upstream_raw_text,
                response_body=body_bytes.decode("utf-8", errors="replace"),
                forwarded=forwarded,
            )
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            LOG.exception("responses->chat translation failed")
            if not response_started:
                try:
                    self._send_protocol_error(
                        "/v1/responses",
                        502,
                        str(exc),
                        error_type="api_error",
                        code="upstream_error",
                    )
                except Exception:
                    pass
            return _ProxyResult(
                502,
                "upstream_error",
                UsageMetrics(),
                upstream_request_body=upstream_text,
                response_body=str(exc),
                forwarded=forwarded,
            )

    def _proxy_responses_to_anthropic_messages(
        self,
        provider: ProviderSpec,
        payload: dict[str, Any],
        upstream_model: str,
        display_model: str,
        extra_response_headers: dict[str, str] | None = None,
        adapter_config: dict[str, Any] | None = None,
    ) -> _ProxyResult:
        profile = provider.reasoning_profile_for(
            (adapter_config or {}).get("profile")
        )
        tool_bindings = build_chat_tool_bindings(payload)
        try:
            messages_payload = responses_to_anthropic_messages(
                payload,
                upstream_model,
                profile=profile,
                tool_bindings=tool_bindings,
                default_max_tokens=int(
                    (adapter_config or {}).get("default_max_tokens") or 32000
                ),
            )
        except UnsupportedFeatureError as exc:
            self._send_protocol_error(
                "/v1/responses",
                400,
                str(exc),
                error_type="invalid_request_error",
                code="unsupported_feature",
            )
            return _ProxyResult(
                400,
                "unsupported_feature",
                UsageMetrics(),
                response_body=str(exc),
            )
        custom_names = {
            binding.name
            for binding in tool_bindings.values()
            if binding.custom
        }
        url = provider.endpoint_url("/v1/messages")
        scheme, host, port, path = parse_upstream_url(url)
        headers = self._upstream_headers()
        headers.setdefault("anthropic-version", "2023-06-01")
        headers.update(
            self._provider_auth_headers(provider, "/v1/messages", "messages")
        )
        body = json.dumps(messages_payload, ensure_ascii=False).encode("utf-8")
        upstream_text = (
            body.decode("utf-8", errors="replace")
            if self._payload_capture_enabled()
            else ""
        )
        started = time.time()
        if scheme == "https":
            conn: http.client.HTTPConnection = (
                http.client.HTTPSConnection(host, port, timeout=300)
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=300)
        response_started = False
        forwarded = False
        try:
            conn.request("POST", path, body=body, headers=headers)
            forwarded = True
            response = conn.getresponse()
            status = response.status
            if status != 200:
                raw = response.read()
                content_type = response.getheader(
                    "Content-Type", "application/json"
                )
                response_started = True
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                for key, value in (extra_response_headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                conn.close()
                return _ProxyResult(
                    status,
                    f"http_{status}",
                    UsageMetrics(),
                    upstream_request_body=upstream_text,
                    response_body=raw.decode("utf-8", errors="replace"),
                    forwarded=forwarded,
                )

            if messages_payload["stream"]:
                response_started = True
                self.send_response(200)
                self.send_header(
                    "Content-Type", "text/event-stream; charset=utf-8"
                )
                self.send_header("Cache-Control", "no-cache")
                for key, value in (extra_response_headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                tap = UsageTap("/v1/responses", "text/event-stream", started)
                buffer = self._new_payload_buffer()
                upstream_buffer = self._new_payload_buffer()
                error_type = ""
                client_open = True

                def emit(data: bytes) -> None:
                    nonlocal client_open, error_type
                    if client_open:
                        try:
                            self.wfile.write(data)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            client_open = False
                            error_type = "client_disconnect"
                    tap.feed(data)
                    if buffer is not None:
                        buffer.feed(data)

                try:
                    outcome = stream_anthropic_messages_as_responses(
                        _CaptureReader(response, upstream_buffer),
                        display_model,
                        emit,
                        custom_tool_names=custom_names,
                        tool_bindings=tool_bindings,
                    )
                    if outcome == "failed" and not error_type:
                        error_type = "upstream_stream_failed"
                except (BrokenPipeError, ConnectionResetError):
                    error_type = "client_disconnect"
                except Exception:
                    error_type = "upstream_disconnect"
                finally:
                    conn.close()
                return _ProxyResult(
                    200,
                    error_type,
                    tap.finish(),
                    upstream_request_body=upstream_text,
                    upstream_response_body=(
                        upstream_buffer.text()
                        if upstream_buffer is not None
                        else ""
                    ),
                    response_body=buffer.text() if buffer is not None else "",
                    forwarded=forwarded,
                )

            raw = response.read()
            conn.close()
            upstream_raw_text = (
                raw.decode("utf-8", errors="replace")
                if self._payload_capture_enabled()
                else ""
            )
            try:
                messages_json = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send_json(
                    502,
                    {
                        "error": {
                            "message": "invalid JSON from upstream messages endpoint",
                            "type": "api_error",
                        }
                    },
                    extra_headers=extra_response_headers,
                )
                return _ProxyResult(
                    502,
                    "upstream_invalid_json",
                    UsageMetrics(),
                    upstream_request_body=upstream_text,
                    upstream_response_body=upstream_raw_text,
                    response_body="invalid JSON from upstream messages endpoint",
                    forwarded=forwarded,
                )

            responses_json = anthropic_messages_to_responses_json(
                messages_json,
                display_model,
                custom_tool_names=custom_names,
                tool_bindings=tool_bindings,
            )
            body_bytes = json.dumps(
                responses_json, ensure_ascii=False
            ).encode("utf-8")
            response_started = True
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/json; charset=utf-8"
            )
            self.send_header("Content-Length", str(len(body_bytes)))
            for key, value in (extra_response_headers or {}).items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body_bytes)
            tap = UsageTap("/v1/responses", "application/json", started)
            tap.feed(body_bytes)
            return _ProxyResult(
                200,
                "",
                tap.finish(),
                upstream_request_body=upstream_text,
                upstream_response_body=upstream_raw_text,
                response_body=body_bytes.decode("utf-8", errors="replace"),
                forwarded=forwarded,
            )
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            LOG.exception("responses->messages translation failed")
            if not response_started:
                try:
                    self._send_protocol_error(
                        "/v1/responses",
                        502,
                        str(exc),
                        error_type="api_error",
                        code="upstream_error",
                    )
                except Exception:
                    pass
            return _ProxyResult(
                502,
                "upstream_error",
                UsageMetrics(),
                upstream_request_body=upstream_text,
                response_body=str(exc),
                forwarded=forwarded,
            )

    def _quota_headers(
        self, quota: QuotaEvaluation
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if quota.status != "ok":
            headers["X-LLM-Quota-Status"] = quota.status
            rule_id = quota.primary_rule_id()
            if rule_id:
                headers["X-LLM-Quota-Rule"] = rule_id
        return headers

    def _log_quota_warning(
        self, decision: RouteDecision, quota: QuotaEvaluation
    ) -> None:
        if quota.status == "ok":
            return
        key = (
            decision.canonical_model,
            quota.status,
            quota.primary_rule_id(),
        )
        now = time.time()
        with self._quota_log_lock:
            log_times = self._quota_log_times
            previous = log_times.get(key)
            if (
                previous is not None
                and now - previous < self._quota_log_interval_sec
            ):
                return
            if len(log_times) >= 256 and key not in log_times:
                cutoff = now - self._quota_log_interval_sec
                for expired_key in [
                    item_key
                    for item_key, seen_at in log_times.items()
                    if seen_at < cutoff
                ]:
                    log_times.pop(expired_key, None)
                while len(log_times) >= 256:
                    oldest_key = min(
                        log_times, key=lambda item_key: log_times[item_key]
                    )
                    log_times.pop(oldest_key, None)
            log_times[key] = now
        LOG.warning(
            "quota %s for %s: %s",
            quota.status,
            decision.canonical_model,
            quota.summary_message(),
        )

    def _send_quota_blocked(
        self,
        route: str,
        decision: RouteDecision,
        quota: QuotaEvaluation,
        client: str,
        started: float,
        token_label: str = "legacy",
        request_id: str = "",
        request_body: str = "",
        reasoning_effort: str = "",
    ) -> None:
        message = f"Usage quota exceeded: {quota.summary_message()}".strip()
        if route == "/v1/messages":
            payload = {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": message},
            }
        else:
            payload = {
                "error": {
                    "message": message,
                    "type": "quota_exceeded",
                    "code": "quota_exceeded",
                }
            }
        headers = self._quota_headers(quota)
        headers["Retry-After"] = "60"
        self._send_json(429, payload, extra_headers=headers)
        response_body = (
            json.dumps(payload, ensure_ascii=False)
            if self._payload_capture_enabled()
            else ""
        )
        self.stats.record(
            provider=decision.provider.id,
            canonical_model=decision.canonical_model,
            upstream_model=decision.upstream_model,
            route=route,
            client=client,
            status=429,
            forwarded=False,
            duration_ms=int((time.time() - started) * 1000),
            error_type="quota_exceeded",
            quota_status="blocked",
            quota_rule=quota.primary_rule_id(),
            token_label=token_label,
            ts=started,
            request_id=request_id,
            reasoning_effort=reasoning_effort,
            request_body=request_body,
            response_body=response_body,
        )

    def _record_usage(
        self,
        decision: RouteDecision,
        route: str,
        client: str,
        status: int,
        error_type: str,
        metrics: UsageMetrics,
        started: float,
        quota: QuotaEvaluation | None = None,
        token_label: str = "legacy",
        request_id: str = "",
        reasoning_effort: str = "",
        request_body: str = "",
        upstream_request_body: str = "",
        upstream_response_body: str = "",
        response_body: str = "",
        forwarded: bool = False,
    ) -> None:
        quota_status = quota.status if quota is not None else "ok"
        quota_rule = quota.primary_rule_id() if quota is not None else ""
        duration_ms = int((time.time() - started) * 1000)
        recorded = self.stats.record(
            provider=decision.provider.id,
            canonical_model=decision.canonical_model,
            upstream_model=decision.upstream_model,
            route=route,
            client=client,
            status=status,
            forwarded=forwarded,
            duration_ms=duration_ms,
            metrics=metrics,
            upstream_protocol=decision.upstream_protocol,
            adapter=decision.adapter,
            outcome=metrics.outcome,
            error_type=error_type,
            quota_status=quota_status,
            quota_rule=quota_rule,
            token_label=token_label,
            ts=started,
            request_id=request_id,
            reasoning_effort=reasoning_effort,
            request_body=request_body,
            upstream_request_body=upstream_request_body,
            upstream_response_body=upstream_response_body,
            response_body=response_body,
        )
        if isinstance(recorded, dict):
            recorded_cost = float(recorded.get("cost") or 0.0)
        else:
            recorded_cost = self.stats.pricing.calculate(
                decision.provider.id,
                decision.canonical_model,
                decision.canonical_model.split("/", 1)[1]
                if "/" in decision.canonical_model
                else decision.canonical_model,
                metrics,
                ts=started,
            )[0]
        LOG.info(
            "%s request_id=%s provider=%s model=%s upstream=%s protocol=%s adapter=%s "
            "outcome=%s token_label=%s status=%s %.2fs tokens=%d cost=%.8f quota=%s",
            route,
            request_id or "-",
            decision.provider.id,
            decision.canonical_model,
            decision.upstream_model,
            decision.upstream_protocol or native_protocol_label(route),
            decision.adapter or "native",
            metrics.outcome or "unknown",
            token_label,
            status,
            duration_ms / 1000.0,
            metrics.total_tokens,
            recorded_cost,
            quota_status,
        )

    def _proxy_provider(
        self,
        decision: RouteDecision,
        route: str,
        payload: dict[str, Any],
        extra_response_headers: dict[str, str] | None = None,
    ) -> _ProxyResult:
        provider = decision.provider
        forwarded = dict(payload)
        forwarded["model"] = decision.upstream_model
        headers = self._upstream_headers()
        headers.update(
            self._provider_auth_headers(
                provider, route, decision.upstream_protocol
            )
        )
        if route == "/v1/messages":
            headers.setdefault("anthropic-version", "2023-06-01")
        body = json.dumps(forwarded, ensure_ascii=False).encode("utf-8")
        upstream_text = (
            body.decode("utf-8", errors="replace")
            if self._payload_capture_enabled()
            else ""
        )
        url = provider.endpoint_url(route)
        if not url:
            raise ValueError(
                f"provider {provider.id} has no endpoint for {route}"
            )
        transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        if (
            route == "/v1/responses"
            and decision.upstream_protocol == "responses"
            and not payload.get("stream")
        ):
            transform = lambda data: normalize_responses_payload(
                data, decision.canonical_model
            )
        result = self._relay(
            url,
            headers,
            body,
            route,
            extra_response_headers,
            json_transform=transform,
        )
        result.upstream_request_body = upstream_text
        return result

    def _handle_proxy_route(
        self,
        route: str,
        payload: dict[str, Any],
        kind: str,
        client: str,
        token_label: str = "legacy",
    ) -> None:
        started = time.time()
        request_id = self._ensure_request_id()
        capture = self._payload_capture_enabled()
        request_body = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if capture
            else ""
        )
        reasoning_effort = extract_reasoning_effort(payload)
        decision = self.config.route_model(payload.get("model"), kind)
        if decision is None:
            self._send_protocol_error(
                route,
                404,
                "no provider matched model or model is disabled; "
                "use <provider>/<model>",
                error_type="invalid_request_error",
                code="model_not_found",
            )
            return
        provider = decision.provider
        resolved = resolve_provider_protocol(
            provider, decision.canonical_model, route
        )
        if resolved is None:
            inbound_protocol = protocol_for_route(route) or route
            message = (
                f"model {decision.canonical_model} does not support "
                f"{inbound_protocol} natively and has no enabled adapter"
            )
            self._send_protocol_error(
                route,
                400,
                message,
                error_type="invalid_request_error",
                code="unsupported_protocol",
            )
            self._record_usage(
                decision,
                route,
                client,
                400,
                "unsupported_protocol",
                UsageMetrics(),
                started,
                token_label=token_label,
                request_id=request_id,
                reasoning_effort=reasoning_effort,
                request_body=request_body,
                response_body=message,
            )
            return
        (
            decision.upstream_protocol,
            decision.adapter,
            decision.adapter_config,
        ) = resolved

        quota = self.stats.evaluate_quota(
            provider.id,
            decision.canonical_model,
            decision.canonical_model.split("/", 1)[1]
            if "/" in decision.canonical_model
            else decision.canonical_model,
        )
        if quota.blocked:
            self._send_quota_blocked(
                route,
                decision,
                quota,
                client,
                started,
                token_label,
                request_id,
                request_body=request_body,
                reasoning_effort=reasoning_effort,
            )
            return
        self._log_quota_warning(decision, quota)
        extra_headers = self._quota_headers(quota)
        extra_headers["X-Request-ID"] = request_id

        if (
            route == "/v1/responses"
            and provider.kind == "http"
            and decision.adapter == "responses_via_chat_v1"
        ):
            result = self._proxy_responses_via_chat_completions(
                provider,
                payload,
                decision.upstream_model,
                decision.canonical_model,
                extra_headers,
                adapter_config=decision.adapter_config,
            )
        elif (
            route == "/v1/responses"
            and provider.kind == "http"
            and decision.adapter == "responses_to_anthropic_messages_v1"
        ):
            result = self._proxy_responses_to_anthropic_messages(
                provider,
                payload,
                decision.upstream_model,
                decision.canonical_model,
                extra_headers,
                adapter_config=decision.adapter_config,
            )
        else:
            result = self._proxy_provider(
                decision, route, payload, extra_headers
            )

        self._record_usage(
            decision,
            route,
            client,
            result.status,
            result.error_type,
            result.metrics,
            started,
            quota,
            token_label,
            request_id,
            reasoning_effort=reasoning_effort,
            request_body=request_body,
            upstream_request_body=result.upstream_request_body,
            upstream_response_body=result.upstream_response_body,
            response_body=result.response_body,
            forwarded=result.forwarded,
        )
