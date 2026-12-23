from __future__ import annotations

import datetime
import json
import time
from dataclasses import dataclass
from typing import Any


def local_day_month(ts: float | None = None) -> tuple[str, str]:
    dt = datetime.datetime.fromtimestamp(
        ts if ts is not None else time.time()
    ).astimezone()
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m")


def detect_client(user_agent: str) -> str:
    ua = (user_agent or "").lower()
    if "codex" in ua:
        return "codex"
    if "claude" in ua or "anthropic" in ua:
        return "claude-code"
    if "curl" in ua:
        return "curl"
    if "python" in ua:
        return "python"
    if "node" in ua or "undici" in ua or "openai" in ua:
        return "sdk"
    return "other"


@dataclass
class UsageMetrics:
    input_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    ttft_ms: int = 0
    has_usage: bool = False
    outcome: str = ""


class UsageTap:
    """Non-blocking parser that extracts token usage from SSE or JSON responses."""

    MAX_JSON_BUFFER = 512 * 1024

    def __init__(self, route: str, content_type: str, started_at: float):
        self.route = route
        self.content_type = (content_type or "").lower()
        self.is_sse = "text/event-stream" in self.content_type
        self.started_at = started_at
        self.metrics = UsageMetrics()
        self._first_token_seen = False
        self._sse_buffer = b""
        self._json_chunks: list[bytes] = []
        self._json_size = 0
        self._anthropic_input = 0
        self._anthropic_cache_read = 0
        self._anthropic_cache_write = 0
        self._anthropic_output = 0

    def _mark_first_token(self) -> None:
        if not self._first_token_seen:
            self._first_token_seen = True
            self.metrics.ttft_ms = max(
                0, int((time.time() - self.started_at) * 1000)
            )

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if not self.is_sse:
            self._mark_first_token()
        if self.is_sse:
            self._feed_sse(chunk)
        elif self._json_size < self.MAX_JSON_BUFFER:
            take = min(len(chunk), self.MAX_JSON_BUFFER - self._json_size)
            self._json_chunks.append(chunk[:take])
            self._json_size += take

    def _feed_sse(self, chunk: bytes) -> None:
        self._sse_buffer += chunk
        while b"\n" in self._sse_buffer:
            raw_line, self._sse_buffer = self._sse_buffer.split(b"\n", 1)
            self._process_sse_line(raw_line)

    def _process_sse_line(self, raw_line: bytes) -> None:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            return
        data_text = line[5:].strip()
        if not data_text:
            return
        if data_text == "[DONE]":
            if not self.metrics.outcome:
                self.metrics.outcome = "completed"
            return
        try:
            event = json.loads(data_text)
        except Exception:
            return
        if isinstance(event, dict):
            self._consume_event(event)

    def _set_finish_reason(self, reason: object) -> None:
        value = str(reason or "").strip().lower()
        if not value:
            return
        if value in ("length", "max_tokens", "model_context_window_exceeded", "content_filter", "refusal"):
            self.metrics.outcome = "incomplete"
        elif value in ("cancelled", "canceled"):
            self.metrics.outcome = "cancelled"
        else:
            self.metrics.outcome = "completed"

    def _consume_event(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type") or "")
        if event.get("error") or event_type == "error":
            self.metrics.outcome = "failed"
            return
        if event_type == "message_stop":
            if not self.metrics.outcome:
                self.metrics.outcome = "completed"
            return
        if event_type == "message_delta":
            delta = event.get("delta")
            if isinstance(delta, dict) and delta.get("stop_reason"):
                self._set_finish_reason(delta.get("stop_reason"))
        if event_type == "message_start":
            message = event.get("message")
            if isinstance(message, dict) and isinstance(
                message.get("usage"), dict
            ):
                self._apply_anthropic_usage(message["usage"])
            return
        if event_type == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self._apply_anthropic_usage(usage)
            return
        if event_type == "ping":
            return
        if event_type in ("response.created", "response.in_progress"):
            return
        if event_type:
            self._mark_first_token()
        if event_type in (
            "response.completed",
            "response.done",
            "response.incomplete",
            "response.failed",
            "response.cancelled",
        ):
            response_obj = event.get("response")
            if isinstance(response_obj, dict) and isinstance(
                response_obj.get("usage"), dict
            ):
                self._apply_openai_usage(response_obj["usage"])
            self.metrics.outcome = {
                "response.completed": "completed",
                "response.done": "completed",
                "response.incomplete": "incomplete",
                "response.failed": "failed",
                "response.cancelled": "cancelled",
            }[event_type]
            return
        choices = event.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if isinstance(choice, dict) and choice.get("finish_reason"):
                    self._set_finish_reason(choice.get("finish_reason"))
        usage = event.get("usage")
        if isinstance(usage, dict):
            self._mark_first_token()
            if (
                self.route == "/v1/messages"
                or "cache_creation_input_tokens" in usage
                or "cache_read_input_tokens" in usage
            ):
                self._apply_anthropic_usage(usage)
            else:
                self._apply_openai_usage(usage)
            return
        if event.get("choices") or event.get("delta") or event.get("content_block"):
            self._mark_first_token()

    def _apply_anthropic_usage(self, usage: dict[str, Any]) -> None:
        if usage.get("input_tokens") is not None:
            self._anthropic_input = int(usage.get("input_tokens") or 0)
        if usage.get("cache_read_input_tokens") is not None:
            self._anthropic_cache_read = int(
                usage.get("cache_read_input_tokens") or 0
            )
        if usage.get("cache_creation_input_tokens") is not None:
            self._anthropic_cache_write = int(
                usage.get("cache_creation_input_tokens") or 0
            )
        if usage.get("output_tokens") is not None:
            self._anthropic_output = int(usage.get("output_tokens") or 0)

        total_input = (
            self._anthropic_input
            + self._anthropic_cache_read
            + self._anthropic_cache_write
        )
        self.metrics.uncached_input_tokens = max(0, self._anthropic_input)
        self.metrics.cache_read_tokens = max(0, self._anthropic_cache_read)
        self.metrics.cache_write_tokens = max(0, self._anthropic_cache_write)
        self.metrics.input_tokens = max(0, total_input)
        self.metrics.output_tokens = max(0, self._anthropic_output)
        self.metrics.total_tokens = (
            self.metrics.input_tokens + self.metrics.output_tokens
        )
        self.metrics.has_usage = True

    def _apply_openai_usage(self, usage: dict[str, Any]) -> None:
        input_tokens = int(
            usage.get("input_tokens")
            if usage.get("input_tokens") is not None
            else (usage.get("prompt_tokens") or 0)
        )
        output_tokens = int(
            usage.get("output_tokens")
            if usage.get("output_tokens") is not None
            else (usage.get("completion_tokens") or 0)
        )

        cache_read = 0
        cache_write = 0
        input_details = usage.get("input_tokens_details") or usage.get(
            "prompt_tokens_details"
        )
        if isinstance(input_details, dict):
            if input_details.get("cached_tokens") is not None:
                cache_read = int(input_details.get("cached_tokens") or 0)
            if input_details.get("cache_write_tokens") is not None:
                cache_write = int(input_details.get("cache_write_tokens") or 0)
        elif usage.get("prompt_cache_hit_tokens") is not None:
            cache_read = int(usage.get("prompt_cache_hit_tokens") or 0)

        reasoning = 0
        output_details = usage.get("output_tokens_details") or usage.get(
            "completion_tokens_details"
        )
        if isinstance(output_details, dict) and output_details.get(
            "reasoning_tokens"
        ) is not None:
            reasoning = int(output_details.get("reasoning_tokens") or 0)

        uncached_input = max(0, input_tokens - cache_read - cache_write)
        total_tokens = int(
            usage.get("total_tokens") or (input_tokens + output_tokens)
        )

        self.metrics.input_tokens = max(0, input_tokens)
        self.metrics.uncached_input_tokens = uncached_input
        self.metrics.cache_read_tokens = max(0, cache_read)
        self.metrics.cache_write_tokens = max(0, cache_write)
        self.metrics.output_tokens = max(0, output_tokens)
        self.metrics.reasoning_tokens = max(0, reasoning)
        self.metrics.total_tokens = max(0, total_tokens)
        self.metrics.has_usage = True

    def finish(self) -> UsageMetrics:
        if self.is_sse:
            if self._sse_buffer.strip():
                self._process_sse_line(self._sse_buffer)
                self._sse_buffer = b""
        elif self._json_chunks:
            raw = b"".join(self._json_chunks)
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                payload = None
            if isinstance(payload, dict):
                if payload.get("error") or payload.get("type") == "error":
                    self.metrics.outcome = "failed"
                elif payload.get("object") == "response" and payload.get("status"):
                    status = str(payload.get("status"))
                    self.metrics.outcome = {
                        "completed": "completed",
                        "incomplete": "incomplete",
                        "failed": "failed",
                        "cancelled": "cancelled",
                    }.get(status, "")
                elif isinstance(payload.get("stop_reason"), str):
                    self._set_finish_reason(payload.get("stop_reason"))
                elif isinstance(payload.get("choices"), list):
                    for choice in payload.get("choices") or []:
                        if isinstance(choice, dict) and choice.get("finish_reason"):
                            self._set_finish_reason(choice.get("finish_reason"))
                            break
                usage = payload.get("usage")
                if isinstance(usage, dict):
                    if (
                        self.route == "/v1/messages"
                        or "cache_creation_input_tokens" in usage
                        or "cache_read_input_tokens" in usage
                    ):
                        self._apply_anthropic_usage(usage)
                    else:
                        self._apply_openai_usage(usage)
                elif isinstance(payload.get("response"), dict) and isinstance(
                    payload["response"].get("usage"), dict
                ):
                    self._apply_openai_usage(payload["response"]["usage"])
        return self.metrics
