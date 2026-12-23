"""Protocol-neutral helpers shared by Responses compatibility adapters."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .tools import ChatToolBinding


def _content_part_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if isinstance(value, dict):
        text = value.get("text")
        if isinstance(text, str):
            return text
    return ""


def _custom_input_from_arguments(arguments: str) -> str:
    try:
        parsed = json.loads(arguments)
    except Exception:
        return arguments
    if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
        return parsed["input"]
    return arguments


def _response_object(
    *,
    response_id: str,
    created_at: int,
    requested_model: str,
    status: str,
    output_items: list[dict[str, Any]],
    output_text: str,
    usage: dict[str, Any],
    error: dict[str, Any] | None = None,
    incomplete_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": status,
        "model": requested_model,
        "output": output_items,
        "output_text": output_text,
        "usage": usage,
        "error": error,
        "incomplete_details": incomplete_details,
    }


def _int_value(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, number)


def normalize_responses_usage(raw_usage: object) -> dict[str, Any]:
    if not isinstance(raw_usage, dict):
        return {
            "input_tokens": 0,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        }
    input_tokens = _int_value(
        raw_usage.get("input_tokens")
        if raw_usage.get("input_tokens") is not None
        else raw_usage.get("prompt_tokens")
    )
    output_tokens = _int_value(
        raw_usage.get("output_tokens")
        if raw_usage.get("output_tokens") is not None
        else raw_usage.get("completion_tokens")
    )
    input_details = raw_usage.get("input_tokens_details")
    if not isinstance(input_details, dict):
        input_details = raw_usage.get("prompt_tokens_details")
    if not isinstance(input_details, dict):
        input_details = {}
    output_details = raw_usage.get("output_tokens_details")
    if not isinstance(output_details, dict):
        output_details = raw_usage.get("completion_tokens_details")
    if not isinstance(output_details, dict):
        output_details = {}
    total_tokens = _int_value(raw_usage.get("total_tokens"))
    if total_tokens <= 0:
        total_tokens = input_tokens + output_tokens
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {
            "cached_tokens": _int_value(
                input_details.get("cached_tokens")
                if input_details.get("cached_tokens") is not None
                else raw_usage.get("cache_read_input_tokens")
            ),
            "cache_write_tokens": _int_value(
                input_details.get("cache_write_tokens")
                if input_details.get("cache_write_tokens") is not None
                else raw_usage.get("cache_creation_input_tokens")
            ),
        },
        "output_tokens": output_tokens,
        "output_tokens_details": {
            "reasoning_tokens": _int_value(
                output_details.get("reasoning_tokens")
            )
        },
        "total_tokens": total_tokens,
    }


def _output_text_from_items(output_items: object) -> str:
    if not isinstance(output_items, list):
        return ""
    parts: list[str] = []
    for item in output_items:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if str(part.get("type") or "") != "output_text":
                continue
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def normalize_responses_payload(
    payload: dict[str, Any], requested_model: str
) -> dict[str, Any]:
    normalized = dict(payload)
    output_items = normalized.get("output")
    if not isinstance(output_items, list):
        output_items = []
        normalized["output"] = output_items
    if not isinstance(normalized.get("id"), str) or not normalized["id"]:
        normalized["id"] = f"resp_{uuid.uuid4().hex[:24]}"
    normalized["object"] = "response"
    created_at = normalized.get("created_at")
    if not isinstance(created_at, int) or isinstance(created_at, bool):
        normalized["created_at"] = int(time.time())
    status = normalized.get("status")
    normalized["status"] = (
        status if isinstance(status, str) and status else "completed"
    )
    if requested_model:
        normalized["model"] = requested_model
    elif not isinstance(normalized.get("model"), str):
        normalized["model"] = ""
    if not isinstance(normalized.get("output_text"), str):
        normalized["output_text"] = _output_text_from_items(output_items)
    normalized["usage"] = normalize_responses_usage(
        normalized.get("usage")
    )
    normalized.setdefault("error", None)
    normalized.setdefault("incomplete_details", None)
    return normalized


def _response_terminal_state(
    finish_reason: str,
) -> tuple[str, dict[str, Any] | None]:
    if finish_reason == "length":
        return "incomplete", {"reason": "max_output_tokens"}
    if finish_reason == "content_filter":
        return "incomplete", {"reason": "content_filter"}
    return "completed", None


def _resolve_tool_identity(
    name: str,
    tool_bindings: dict[str, ChatToolBinding] | None,
    custom_tool_names: set[str],
) -> tuple[str, str, bool]:
    binding = (tool_bindings or {}).get(name)
    if binding is not None:
        return binding.name, binding.namespace, binding.custom
    return name, "", name in custom_tool_names
