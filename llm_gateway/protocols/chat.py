from __future__ import annotations

import copy
import json
import time
import uuid
from typing import Any

from ..errors import UnsupportedFeatureError
from .tools import (
    ChatToolBinding,
    _convert_chat_tool_definition,
    _iter_response_tool_entries,
    _tool_definition_name,
    build_chat_tool_bindings,
    chat_tool_alias_for,
    find_chat_tool_binding,
)


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif item.get("type") == "output_text" and isinstance(
                    item.get("output_text"), str
                ):
                    parts.append(item["output_text"])
        return "".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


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


def _validate_responses_for_chat(payload: dict[str, Any]) -> None:
    for key in ("previous_response_id", "conversation"):
        if payload.get(key):
            raise UnsupportedFeatureError(
                f"{key} requires server-side response state and is not supported "
                "for chat_completions providers"
            )
    if payload.get("store") is True:
        raise UnsupportedFeatureError(
            "store=true is not supported for chat_completions providers"
        )
    if payload.get("background") is True:
        raise UnsupportedFeatureError(
            "background responses are not supported for chat_completions providers"
        )
    if payload.get("max_tool_calls") is not None:
        raise UnsupportedFeatureError(
            "max_tool_calls is not supported for chat_completions providers"
        )
    truncation = payload.get("truncation")
    if truncation not in (None, "", "disabled"):
        raise UnsupportedFeatureError(
            f"truncation={truncation!r} is not supported for chat_completions providers"
        )
    text = payload.get("text")
    if isinstance(text, dict):
        output_format = text.get("format")
        if isinstance(output_format, dict):
            format_type = str(output_format.get("type") or "text")
            if format_type != "text":
                raise UnsupportedFeatureError(
                    f"text.format.type={format_type!r} is not supported"
                )

    tool_choice = payload.get("tool_choice")
    if isinstance(tool_choice, dict):
        choice_type = str(tool_choice.get("type") or "")
        if choice_type and choice_type not in ("function", "custom"):
            raise UnsupportedFeatureError(
                f"tool_choice type {choice_type!r} is not supported"
            )

    raw_tools = payload.get("tools")
    if isinstance(raw_tools, list):
        for tool in raw_tools:
            if not isinstance(tool, dict):
                continue
            tool_type = str(tool.get("type") or "")
            if tool_type == "namespace":
                if not str(tool.get("name") or "").strip():
                    raise UnsupportedFeatureError(
                        "namespace tool requires a name"
                    )
                children = tool.get("tools")
                if not isinstance(children, list) or not children:
                    raise UnsupportedFeatureError(
                        "namespace tool requires at least one nested tool"
                    )
                for child in children:
                    if not isinstance(child, dict):
                        continue
                    child_type = str(child.get("type") or "")
                    if child_type not in ("function", "custom"):
                        raise UnsupportedFeatureError(
                            f"tool type {child_type!r} inside namespace is not supported"
                        )
            elif tool_type and tool_type not in ("function", "custom"):
                raise UnsupportedFeatureError(
                    f"tool type {tool_type!r} is not supported"
                )

    raw_input = payload.get("input")
    if isinstance(raw_input, list):
        supported_types = {
            "message",
            "function_call",
            "function_call_output",
            "reasoning",
            "custom_tool_call",
            "custom_tool_call_output",
        }
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "")
            if item_type and item_type not in supported_types:
                raise UnsupportedFeatureError(
                    f"input item type {item_type!r} is not supported"
                )
            content = item.get("content")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    part_type = str(part.get("type") or "")
                    if part_type in ("input_file", "input_audio"):
                        raise UnsupportedFeatureError(
                            f"content part type {part_type!r} is not supported"
                        )


def _convert_message_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return _extract_text_from_content(content)

    has_image = any(
        isinstance(part, dict)
        and part.get("type") in ("input_image", "image_url")
        for part in content
    )
    if not has_image:
        return _extract_text_from_content(content)

    converted: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            converted.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        part_type = str(part.get("type") or "")
        if part_type in ("input_text", "output_text", "text"):
            converted.append({"type": "text", "text": str(part.get("text") or "")})
        elif part_type == "input_image":
            image_url = part.get("image_url")
            image_payload: dict[str, Any] = {}
            if isinstance(image_url, str) and image_url:
                image_payload["url"] = image_url
            elif isinstance(image_url, dict):
                image_payload = copy.deepcopy(image_url)
            if image_payload:
                if part.get("detail"):
                    image_payload["detail"] = str(part["detail"])
                converted.append(
                    {"type": "image_url", "image_url": image_payload}
                )
            elif part.get("file_id"):
                raise UnsupportedFeatureError(
                    "input_image.file_id is not supported; provide image_url"
                )
        elif part_type == "image_url" and part.get("image_url"):
            converted.append({"type": "image_url", "image_url": part["image_url"]})
        elif part_type in ("input_file", "input_audio"):
            raise UnsupportedFeatureError(
                f"content part type {part_type!r} is not supported"
            )
    return converted or ""


def _extract_reasoning_text(item: dict[str, Any]) -> str:
    content_text = _content_part_text(item.get("content"))
    if content_text:
        return content_text
    summary_text = _content_part_text(item.get("summary"))
    if summary_text:
        return summary_text
    direct = item.get("text")
    return direct if isinstance(direct, str) else ""


def responses_to_chat_completions(
    payload: dict[str, Any],
    model: str,
    profile: str = "deepseek",
    tool_bindings: dict[str, ChatToolBinding] | None = None,
) -> dict[str, Any]:
    _validate_responses_for_chat(payload)
    bindings = (
        tool_bindings
        if tool_bindings is not None
        else build_chat_tool_bindings(payload)
    )
    messages: list[dict[str, Any]] = []
    pending_reasoning: list[str] = []
    last_assistant_index: int | None = None

    def set_reasoning(message: dict[str, Any]) -> None:
        if (
            profile == "deepseek"
            and pending_reasoning
            and not message.get("reasoning_content")
        ):
            message["reasoning_content"] = "".join(pending_reasoning)
            pending_reasoning.clear()

    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    elif isinstance(instructions, list):
        instruction_text = _content_part_text(instructions)
        if instruction_text.strip():
            messages.append({"role": "system", "content": instruction_text})

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                last_assistant_index = None
                pending_reasoning.clear()
                continue
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "")
            if item_type in ("function_call", "custom_tool_call"):
                call_id = str(
                    item.get("call_id")
                    or item.get("id")
                    or f"call_{uuid.uuid4().hex[:12]}"
                )
                arguments = item.get("arguments")
                if item_type == "custom_tool_call":
                    raw_input_value = item.get("input")
                    if isinstance(raw_input_value, str):
                        arguments = json.dumps(
                            {"input": raw_input_value}, ensure_ascii=False
                        )
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments or {}, ensure_ascii=False)
                tool_call = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": chat_tool_alias_for(
                            bindings,
                            str(item.get("namespace") or ""),
                            str(item.get("name") or ""),
                        ),
                        "arguments": arguments,
                    },
                }
                if (
                    last_assistant_index is not None
                    and last_assistant_index == len(messages) - 1
                ):
                    assistant_msg = messages[last_assistant_index]
                    set_reasoning(assistant_msg)
                    if not isinstance(assistant_msg.get("tool_calls"), list):
                        assistant_msg["tool_calls"] = []
                    assistant_msg["tool_calls"].append(tool_call)
                else:
                    assistant_msg = {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [tool_call],
                    }
                    set_reasoning(assistant_msg)
                    messages.append(assistant_msg)
                    last_assistant_index = len(messages) - 1
            elif item_type in ("function_call_output", "custom_tool_call_output"):
                call_id = str(item.get("call_id") or item.get("id") or "")
                output_val = item.get("output")
                if isinstance(output_val, str):
                    output_text = output_val
                else:
                    output_text = _extract_text_from_content(output_val)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": output_text,
                    }
                )
                last_assistant_index = None
                pending_reasoning.clear()
            elif item_type == "reasoning":
                reasoning_text = _extract_reasoning_text(item)
                if reasoning_text:
                    pending_reasoning.append(reasoning_text)
                last_assistant_index = None
                continue
            else:
                role = str(item.get("role") or "user").strip().lower()
                if role == "developer":
                    role = "system"
                if role not in ("system", "user", "assistant", "tool"):
                    role = "user"
                content = _convert_message_content(item.get("content"))
                if role == "assistant":
                    if (
                        last_assistant_index is not None
                        and last_assistant_index == len(messages) - 1
                    ):
                        assistant_msg = messages[last_assistant_index]
                        previous_content = assistant_msg.get("content")
                        if content:
                            if isinstance(previous_content, str) and isinstance(
                                content, str
                            ):
                                assistant_msg["content"] = (
                                    f"{previous_content}\n{content}"
                                    if previous_content
                                    else content
                                )
                            elif isinstance(previous_content, list) and isinstance(
                                content, list
                            ):
                                assistant_msg["content"] = previous_content + content
                            elif not previous_content:
                                assistant_msg["content"] = content
                        set_reasoning(assistant_msg)
                    else:
                        assistant_msg = {"role": "assistant", "content": content}
                        set_reasoning(assistant_msg)
                        messages.append(assistant_msg)
                        last_assistant_index = len(messages) - 1
                else:
                    messages.append({"role": role, "content": content})
                    last_assistant_index = None
                    pending_reasoning.clear()

    if not messages:
        messages.append({"role": "user", "content": ""})

    chat_payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": bool(payload.get("stream", False)),
    }
    if chat_payload["stream"]:
        chat_payload["stream_options"] = {"include_usage": True}

    max_output_tokens = payload.get("max_output_tokens")
    if isinstance(max_output_tokens, int) and max_output_tokens > 0:
        chat_payload["max_tokens"] = max_output_tokens
    elif isinstance(payload.get("max_tokens"), int) and payload["max_tokens"] > 0:
        chat_payload["max_tokens"] = payload["max_tokens"]

    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = str(reasoning.get("effort") or "").strip().lower()
        if profile == "deepseek":
            mapped_effort = {
                "none": "none",
                "minimal": "low",
                "low": "low",
                "medium": "high",
                "high": "high",
                "xhigh": "high",
                "max": "max",
                "ultra": "max",
            }.get(effort)
        else:
            mapped_effort = effort if effort in (
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
            ) else ""
        if mapped_effort:
            chat_payload["reasoning_effort"] = mapped_effort

    for field_name in ("temperature", "top_p", "stop", "seed", "parallel_tool_calls"):
        if payload.get(field_name) is not None:
            chat_payload[field_name] = payload[field_name]

    converted_tools: list[dict[str, Any]] = []
    for namespace, tool in _iter_response_tool_entries(payload):
        binding = find_chat_tool_binding(
            bindings, namespace, _tool_definition_name(tool)
        )
        if binding is None:
            continue
        converted = _convert_chat_tool_definition(tool, binding)
        if converted is not None:
            converted_tools.append(converted)
    if converted_tools:
        chat_payload["tools"] = converted_tools

    tool_choice = payload.get("tool_choice")
    if isinstance(tool_choice, str) and tool_choice in ("auto", "none", "required"):
        chat_payload["tool_choice"] = tool_choice
    elif isinstance(tool_choice, dict) and tool_choice.get("type") in (
        "function",
        "custom",
    ):
        name = str(
            tool_choice.get("name")
            or (tool_choice.get("function") or {}).get("name")
            or ""
        )
        if name:
            alias = chat_tool_alias_for(
                bindings,
                str(tool_choice.get("namespace") or ""),
                name,
            )
            chat_payload["tool_choice"] = {
                "type": "function",
                "function": {"name": alias},
            }

    return chat_payload

def _normalize_chat_usage(raw_usage: Any) -> dict[str, Any]:
    if not isinstance(raw_usage, dict):
        return {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        }
    prompt_tokens = int(
        raw_usage.get("prompt_tokens") or raw_usage.get("input_tokens") or 0
    )
    completion_tokens = int(
        raw_usage.get("completion_tokens") or raw_usage.get("output_tokens") or 0
    )
    total_tokens = int(
        raw_usage.get("total_tokens") or (prompt_tokens + completion_tokens)
    )

    cached_tokens = 0
    prompt_details = raw_usage.get("prompt_tokens_details") or raw_usage.get(
        "input_tokens_details"
    )
    if isinstance(prompt_details, dict) and prompt_details.get("cached_tokens") is not None:
        cached_tokens = int(prompt_details.get("cached_tokens") or 0)
    elif raw_usage.get("prompt_cache_hit_tokens") is not None:
        cached_tokens = int(raw_usage.get("prompt_cache_hit_tokens") or 0)

    reasoning_tokens = 0
    comp_details = raw_usage.get("completion_tokens_details") or raw_usage.get(
        "output_tokens_details"
    )
    if (
        isinstance(comp_details, dict)
        and comp_details.get("reasoning_tokens") is not None
    ):
        reasoning_tokens = int(comp_details.get("reasoning_tokens") or 0)

    return {
        "input_tokens": prompt_tokens,
        "input_tokens_details": {"cached_tokens": cached_tokens},
        "output_tokens": completion_tokens,
        "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
        "total_tokens": total_tokens,
    }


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


def _resolve_chat_tool_identity(
    chat_name: str,
    tool_bindings: dict[str, ChatToolBinding] | None,
    custom_tool_names: set[str],
) -> tuple[str, str, bool]:
    binding = (tool_bindings or {}).get(chat_name)
    if binding is not None:
        return binding.name, binding.namespace, binding.custom
    return chat_name, "", chat_name in custom_tool_names


def chat_completions_to_responses_json(
    chat_response: dict[str, Any],
    requested_model: str,
    custom_tool_names: set[str] | None = None,
    tool_bindings: dict[str, ChatToolBinding] | None = None,
) -> dict[str, Any]:
    if not isinstance(chat_response, dict):
        raise ValueError("chat completion response must be a JSON object")
    if chat_response.get("error"):
        error_obj = chat_response.get("error")
        if isinstance(error_obj, dict):
            message = str(error_obj.get("message") or error_obj.get("code") or error_obj)
        else:
            message = str(error_obj)
        raise ValueError(f"upstream chat error: {message}")

    custom_names = custom_tool_names or set()
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(chat_response.get("created") or time.time())
    output_items: list[dict[str, Any]] = []
    output_text_parts: list[str] = []

    choices = chat_response.get("choices")
    first_choice = choices[0] if isinstance(choices, list) and choices else {}
    message = first_choice.get("message") if isinstance(first_choice, dict) else {}
    if not isinstance(message, dict):
        message = {}
    finish_reason = (
        str(first_choice.get("finish_reason") or "")
        if isinstance(first_choice, dict)
        else ""
    )

    reasoning_content = message.get("reasoning_content")
    if isinstance(reasoning_content, str) and reasoning_content:
        output_items.append(
            {
                "id": f"rs_{uuid.uuid4().hex[:20]}",
                "type": "reasoning",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": reasoning_content}],
            }
        )

    content = message.get("content")
    if isinstance(content, str) and content:
        output_text_parts.append(content)
        output_items.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:20]}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": content,
                        "annotations": [],
                    }
                ],
            }
        )

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            func = tool_call.get("function") or {}
            chat_name = str(func.get("name") or "")
            name, namespace, is_custom = _resolve_chat_tool_identity(
                chat_name, tool_bindings, custom_names
            )
            call_id = str(tool_call.get("id") or f"call_{uuid.uuid4().hex[:12]}")
            arguments = func.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments or {}, ensure_ascii=False)
            item: dict[str, Any]
            if is_custom:
                item = {
                    "id": f"ctc_{uuid.uuid4().hex[:20]}",
                    "type": "custom_tool_call",
                    "call_id": call_id,
                    "name": name,
                    "input": _custom_input_from_arguments(arguments),
                }
            else:
                item = {
                    "id": f"fc_{uuid.uuid4().hex[:20]}",
                    "type": "function_call",
                    "status": "completed",
                    "call_id": call_id,
                    "name": name,
                    "arguments": arguments,
                }
            if namespace:
                item["namespace"] = namespace
            output_items.append(item)

    status, incomplete_details = _response_terminal_state(finish_reason)
    usage = _normalize_chat_usage(chat_response.get("usage"))
    return _response_object(
        response_id=response_id,
        created_at=created_at,
        requested_model=requested_model or str(chat_response.get("model") or ""),
        status=status,
        output_items=output_items,
        output_text="".join(output_text_parts),
        usage=usage,
        incomplete_details=incomplete_details,
    )
