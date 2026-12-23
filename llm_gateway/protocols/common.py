"""Protocol-neutral helpers shared by Responses compatibility adapters."""

from __future__ import annotations

import json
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
