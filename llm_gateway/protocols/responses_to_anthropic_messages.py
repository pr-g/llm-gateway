"""Responses API to Anthropic Messages compatibility adapter (v1)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable

from ..errors import UnsupportedFeatureError
from ..reasoning import (
    ReasoningProfile,
    extract_reasoning_effort,
    normalize_reasoning_effort,
    resolve_reasoning_profile,
)
from .common import (
    _content_part_text,
    _custom_input_from_arguments,
    _resolve_tool_identity,
    _response_object,
)
from .tools import (
    ChatToolBinding,
    _iter_response_tool_entries,
    _namespace_description,
    _tool_definition_name,
    build_chat_tool_bindings,
    find_chat_tool_binding,
    chat_tool_alias_for,
)


def _int_value(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, number)


def _responses_usage_from_anthropic(usage: Any) -> dict[str, Any]:
    if not isinstance(usage, dict):
        return {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        }
    input_tokens = _int_value(usage.get("input_tokens"))
    cache_read = _int_value(usage.get("cache_read_input_tokens"))
    cache_write = _int_value(usage.get("cache_creation_input_tokens"))
    if not cache_write:
        cache_creation = usage.get("cache_creation")
        if isinstance(cache_creation, dict):
            cache_write = sum(_int_value(value) for value in cache_creation.values())
    output_tokens = _int_value(usage.get("output_tokens"))
    thinking = 0
    details = usage.get("output_tokens_details")
    if isinstance(details, dict):
        thinking = _int_value(details.get("thinking_tokens"))
    total_input = input_tokens + cache_read + cache_write
    return {
        "input_tokens": total_input,
        "input_tokens_details": {
            "cached_tokens": cache_read,
            "cache_write_tokens": cache_write,
        },
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": thinking},
        "total_tokens": total_input + output_tokens,
    }


def _responses_status_from_stop_reason(
    stop_reason: object,
) -> tuple[str, dict[str, Any] | None]:
    reason = str(stop_reason or "")
    if reason in ("max_tokens", "model_context_window_exceeded"):
        return "incomplete", {"reason": "max_output_tokens"}
    if reason in ("content_filter", "refusal"):
        return "incomplete", {"reason": "content_filter"}
    return "completed", None


def _validate_responses_for_messages(payload: dict[str, Any]) -> None:
    for key in ("previous_response_id", "conversation"):
        if payload.get(key):
            raise UnsupportedFeatureError(
                f"{key} requires server-side response state and is not supported "
                "for messages providers"
            )
    if payload.get("store") is True:
        raise UnsupportedFeatureError(
            "store=true is not supported for messages providers"
        )
    if payload.get("background") is True:
        raise UnsupportedFeatureError(
            "background responses are not supported for messages providers"
        )
    if payload.get("max_tool_calls") is not None:
        raise UnsupportedFeatureError(
            "max_tool_calls is not supported for messages providers"
        )
    truncation = payload.get("truncation")
    if truncation not in (None, "", "disabled"):
        raise UnsupportedFeatureError(
            f"truncation={truncation!r} is not supported for messages providers"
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
                    raise UnsupportedFeatureError("namespace tool requires a name")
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


def _image_block(part: dict[str, Any]) -> dict[str, Any] | None:
    image_url = part.get("image_url")
    if isinstance(image_url, dict):
        image_url = image_url.get("url")
    if not isinstance(image_url, str) or not image_url:
        if part.get("file_id"):
            raise UnsupportedFeatureError(
                "input_image.file_id is not supported; provide image_url"
            )
        return None
    if image_url.startswith("data:"):
        header, _, data = image_url.partition(",")
        meta = header[5:]
        media_type = meta.split(";", 1)[0] or "image/png"
        if not data:
            return None
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": data,
            },
        }
    return {"type": "image", "source": {"type": "url", "url": image_url}}


def _convert_content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        blocks: list[dict[str, Any]] = []
        for part in content:
            if isinstance(part, str):
                if part:
                    blocks.append({"type": "text", "text": part})
                continue
            if not isinstance(part, dict):
                continue
            part_type = str(part.get("type") or "")
            if part_type in ("input_text", "output_text", "text"):
                text = part.get("text")
                if isinstance(text, str) and text:
                    blocks.append({"type": "text", "text": text})
            elif part_type in ("input_image", "image_url"):
                block = _image_block(part)
                if block is not None:
                    blocks.append(block)
            elif part_type in ("input_file", "input_audio"):
                raise UnsupportedFeatureError(
                    f"content part type {part_type!r} is not supported"
                )
        return blocks
    if content is None:
        return []
    text = _content_part_text(content)
    return [{"type": "text", "text": text}] if text else []


def _append_blocks(
    messages: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]
) -> None:
    if not blocks:
        return
    if messages and messages[-1].get("role") == role:
        previous = messages[-1].get("content")
        if isinstance(previous, list):
            previous.extend(blocks)
        elif isinstance(previous, str):
            messages[-1]["content"] = (
                ([{"type": "text", "text": previous}] if previous else []) + blocks
            )
        else:
            messages[-1]["content"] = blocks
        return
    messages.append({"role": role, "content": blocks})


def _reasoning_text(item: dict[str, Any]) -> str:
    text = _content_part_text(item.get("content"))
    if text:
        return text
    text = _content_part_text(item.get("summary"))
    if text:
        return text
    direct = item.get("text")
    return direct if isinstance(direct, str) else ""


def _tool_arguments_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _convert_tool_definitions(
    payload: dict[str, Any],
    bindings: dict[str, ChatToolBinding],
) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for namespace, tool in _iter_response_tool_entries(payload):
        binding = find_chat_tool_binding(
            bindings, namespace, _tool_definition_name(tool)
        )
        if binding is None:
            continue
        description = _namespace_description(tool.get("description"), namespace)
        if binding.custom:
            input_schema: dict[str, Any] = {
                "type": "object",
                "properties": {
                    "input": {
                        "type": "string",
                        "description": "Freeform input payload",
                    }
                },
                "required": ["input"],
            }
        else:
            nested = tool.get("function")
            source = nested if isinstance(nested, dict) else tool
            if nested is None:
                description = _namespace_description(
                    source.get("description"), namespace
                )
            parameters = source.get("parameters")
            input_schema = (
                parameters
                if isinstance(parameters, dict)
                else {"type": "object", "properties": {}}
            )
        converted: dict[str, Any] = {
            "name": binding.alias,
            "input_schema": input_schema,
        }
        if description:
            converted["description"] = description
        strict = source.get("strict") if not binding.custom else None
        if isinstance(strict, bool):
            converted["strict"] = strict
        tools.append(converted)
    return tools


def _convert_tool_choice(
    tool_choice: Any,
    bindings: dict[str, ChatToolBinding],
    parallel_tool_calls: Any,
) -> Any:
    value: Any = None
    if isinstance(tool_choice, str):
        if tool_choice == "auto":
            value = {"type": "auto"}
        elif tool_choice == "none":
            value = {"type": "none"}
        elif tool_choice == "required":
            value = {"type": "any"}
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
            value = {
                "type": "tool",
                "name": chat_tool_alias_for(
                    bindings,
                    str(tool_choice.get("namespace") or ""),
                    name,
                ),
            }
    if parallel_tool_calls is False:
        if value is None:
            value = {"type": "auto"}
        if isinstance(value, dict):
            value["disable_parallel_tool_use"] = True
    return value


def responses_to_anthropic_messages(
    payload: dict[str, Any],
    model: str,
    profile: ReasoningProfile | str | dict[str, Any] = "generic",
    tool_bindings: dict[str, ChatToolBinding] | None = None,
    default_max_tokens: int = 32000,
) -> dict[str, Any]:
    _validate_responses_for_messages(payload)
    resolved_profile = resolve_reasoning_profile(profile)
    bindings = (
        tool_bindings
        if tool_bindings is not None
        else build_chat_tool_bindings(payload)
    )
    messages: list[dict[str, Any]] = []
    system_parts: list[str] = []

    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_parts.append(instructions)
    elif instructions is not None:
        instruction_text = _content_part_text(instructions)
        if instruction_text.strip():
            system_parts.append(instruction_text)

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        _append_blocks(
            messages,
            "user",
            [{"type": "text", "text": raw_input}],
        )
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                _append_blocks(messages, "user", [{"type": "text", "text": item}])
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
                name = str(item.get("name") or "")
                alias = chat_tool_alias_for(
                    bindings, str(item.get("namespace") or ""), name
                )
                if item_type == "custom_tool_call":
                    raw_input_value = item.get("input")
                    if isinstance(raw_input_value, str):
                        arguments = {"input": raw_input_value}
                    else:
                        arguments = {"input": str(raw_input_value or "")}
                else:
                    arguments = _tool_arguments_object(item.get("arguments"))
                _append_blocks(
                    messages,
                    "assistant",
                    [
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": alias,
                            "input": arguments,
                        }
                    ],
                )
            elif item_type in ("function_call_output", "custom_tool_call_output"):
                call_id = str(item.get("call_id") or item.get("id") or "")
                output_val = item.get("output")
                if isinstance(output_val, str):
                    content: Any = output_val
                else:
                    content = _convert_content_blocks(output_val)
                    if len(content) == 1 and content[0].get("type") == "text":
                        content = content[0].get("text", "")
                _append_blocks(
                    messages,
                    "user",
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": content,
                        }
                    ],
                )
            elif item_type == "reasoning":
                text = _reasoning_text(item)
                signature = str(item.get("encrypted_content") or "")
                if text:
                    block: dict[str, Any] = {
                        "type": "thinking",
                        "thinking": text,
                        "signature": signature,
                    }
                    _append_blocks(messages, "assistant", [block])
                elif signature:
                    _append_blocks(
                        messages,
                        "assistant",
                        [{"type": "redacted_thinking", "data": signature}],
                    )
            else:
                role = str(item.get("role") or "user").strip().lower()
                if role == "developer":
                    role = "system"
                if role == "system":
                    text = _content_part_text(item.get("content"))
                    if text.strip():
                        system_parts.append(text)
                    continue
                if role not in ("user", "assistant"):
                    role = "user"
                blocks = _convert_content_blocks(item.get("content"))
                _append_blocks(messages, role, blocks)

    if not messages:
        messages.append(
            {"role": "user", "content": [{"type": "text", "text": ""}]}
        )

    converted: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": bool(payload.get("stream", False)),
    }
    if system_parts:
        converted["system"] = "\n\n".join(system_parts)

    max_output_tokens = payload.get("max_output_tokens")
    if isinstance(max_output_tokens, int) and max_output_tokens > 0:
        converted["max_tokens"] = max_output_tokens
    elif isinstance(payload.get("max_tokens"), int) and payload["max_tokens"] > 0:
        converted["max_tokens"] = payload["max_tokens"]
    else:
        converted["max_tokens"] = default_max_tokens

    if isinstance(payload.get("temperature"), (int, float)):
        converted["temperature"] = payload["temperature"]
    if isinstance(payload.get("top_p"), (int, float)):
        converted["top_p"] = payload["top_p"]
    stop = payload.get("stop")
    if isinstance(stop, str) and stop:
        converted["stop_sequences"] = [stop]
    elif isinstance(stop, list) and stop:
        converted["stop_sequences"] = [str(item) for item in stop]

    effort = extract_reasoning_effort(payload)
    if not effort:
        effort = resolved_profile.default_effort
    mapped_effort = normalize_reasoning_effort(effort, resolved_profile)
    if mapped_effort and mapped_effort != "none":
        converted["output_config"] = {"effort": mapped_effort}

    tools = _convert_tool_definitions(payload, bindings)
    if tools:
        converted["tools"] = tools
    tool_choice = _convert_tool_choice(
        payload.get("tool_choice"), bindings, payload.get("parallel_tool_calls")
    )
    if tool_choice is not None:
        converted["tool_choice"] = tool_choice

    return converted


def _response_message_item(blocks: list[dict[str, Any]], content: list[dict[str, Any]]):
    return {
        "id": f"msg_{uuid.uuid4().hex[:20]}",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": content,
    }


def anthropic_messages_to_responses_json(
    response: dict[str, Any],
    requested_model: str,
    custom_tool_names: set[str] | None = None,
    tool_bindings: dict[str, ChatToolBinding] | None = None,
) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise ValueError("anthropic message response must be a JSON object")
    if response.get("error") or response.get("type") == "error":
        error_obj = response.get("error")
        if isinstance(error_obj, dict):
            message = str(
                error_obj.get("message")
                or error_obj.get("type")
                or error_obj
            )
        else:
            message = str(error_obj or response.get("message") or "upstream error")
        raise ValueError(f"upstream anthropic error: {message}")

    custom_names = custom_tool_names or set()
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    output_items: list[dict[str, Any]] = []
    output_text_parts: list[str] = []
    message_content: list[dict[str, Any]] = []

    def flush_message() -> None:
        if not message_content:
            return
        output_items.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:20]}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": list(message_content),
            }
        )
        message_content.clear()

    content = response.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "")
            if block_type == "thinking":
                flush_message()
                text = str(block.get("thinking") or "")
                signature = str(block.get("signature") or "")
                if text or signature:
                    item: dict[str, Any] = {
                        "id": f"rs_{uuid.uuid4().hex[:20]}",
                        "type": "reasoning",
                        "status": "completed",
                        "summary": (
                            [{"type": "summary_text", "text": text}] if text else []
                        ),
                        "content": [{"type": "reasoning_text", "text": text}],
                    }
                    if signature:
                        item["encrypted_content"] = signature
                    output_items.append(item)
            elif block_type == "redacted_thinking":
                flush_message()
                output_items.append(
                    {
                        "id": f"rs_{uuid.uuid4().hex[:20]}",
                        "type": "reasoning",
                        "status": "completed",
                        "summary": [],
                        "content": [],
                        "encrypted_content": str(block.get("data") or ""),
                    }
                )
            elif block_type == "text":
                text = str(block.get("text") or "")
                if text:
                    output_text_parts.append(text)
                    message_content.append(
                        {"type": "output_text", "text": text, "annotations": []}
                    )
            elif block_type == "tool_use":
                flush_message()
                alias = str(block.get("name") or "")
                name, namespace, is_custom = _resolve_tool_identity(
                    alias, tool_bindings, custom_names
                )
                call_id = str(block.get("id") or f"call_{uuid.uuid4().hex[:12]}")
                raw_input = block.get("input")
                if is_custom:
                    if isinstance(raw_input, dict) and isinstance(
                        raw_input.get("input"), str
                    ):
                        custom_input = raw_input["input"]
                    else:
                        custom_input = _custom_input_from_arguments(
                            json.dumps(raw_input or {}, ensure_ascii=False)
                        )
                    item = {
                        "id": f"ctc_{uuid.uuid4().hex[:20]}",
                        "type": "custom_tool_call",
                        "call_id": call_id,
                        "name": name,
                        "input": custom_input,
                    }
                else:
                    arguments = json.dumps(
                        raw_input if isinstance(raw_input, dict) else {},
                        ensure_ascii=False,
                    )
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

    flush_message()
    status, incomplete_details = _responses_status_from_stop_reason(
        response.get("stop_reason")
    )
    return _response_object(
        response_id=response_id,
        created_at=created_at,
        requested_model=requested_model,
        status=status,
        output_items=output_items,
        output_text="".join(output_text_parts),
        usage=_responses_usage_from_anthropic(response.get("usage")),
        incomplete_details=incomplete_details,
    )


def _sse_event(event_type: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_type}\ndata: {data}\n\n".encode("utf-8")


def stream_anthropic_messages_as_responses(
    upstream_response: Any,
    requested_model: str,
    emit: Callable[[bytes], None],
    custom_tool_names: set[str] | None = None,
    tool_bindings: dict[str, ChatToolBinding] | None = None,
) -> str:
    custom_names = custom_tool_names or set()
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    sequence = 0

    def next_seq() -> int:
        nonlocal sequence
        current = sequence
        sequence += 1
        return current

    def send_event(event_type: str, payload: dict[str, Any]) -> None:
        body = {"type": event_type, "sequence_number": next_seq(), **payload}
        emit(_sse_event(event_type, body))

    base_response = {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": "in_progress",
        "model": requested_model,
        "output": [],
        "error": None,
        "incomplete_details": None,
    }
    send_event("response.created", {"response": base_response})
    send_event("response.in_progress", {"response": base_response})

    output_items: list[dict[str, Any]] = []
    blocks: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    stop_reason = ""
    stream_error: dict[str, str] | None = None
    saw_message_stop = False

    def apply_usage(raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "cache_creation",
            "output_tokens_details",
        ):
            if key in raw and raw[key] is not None:
                usage[key] = raw[key]

    def close_block(index: int) -> None:
        state = blocks.get(index)
        if state is None or state.get("closed"):
            return
        state["closed"] = True
        item_id = state["item_id"]
        output_index = state["output_index"]
        kind = state["kind"]
        if kind == "thinking":
            text = "".join(state["text_parts"])
            summary_part = {"type": "summary_text", "text": text}
            item: dict[str, Any] = {
                "id": item_id,
                "type": "reasoning",
                "status": "completed",
                "summary": [summary_part],
                "content": [{"type": "reasoning_text", "text": text}],
            }
            signature = state.get("signature") or ""
            if signature:
                item["encrypted_content"] = signature
            output_items[output_index] = item
            send_event(
                "response.reasoning_text.done",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "content_index": 0,
                    "text": text,
                },
            )
            send_event(
                "response.reasoning_summary_text.done",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "summary_index": 0,
                    "text": text,
                },
            )
            send_event(
                "response.reasoning_summary_part.done",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "summary_index": 0,
                    "part": summary_part,
                },
            )
            send_event(
                "response.output_item.done",
                {"output_index": output_index, "item": item},
            )
        elif kind == "message":
            text = "".join(state["text_parts"])
            part = {"type": "output_text", "text": text, "annotations": []}
            send_event(
                "response.output_text.done",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "content_index": 0,
                    "text": text,
                },
            )
            send_event(
                "response.content_part.done",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "content_index": 0,
                    "part": part,
                },
            )
            item = {
                "id": item_id,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [part],
            }
            output_items[output_index] = item
            send_event(
                "response.output_item.done",
                {"output_index": output_index, "item": item},
            )
        elif kind == "tool_use":
            full_args = "".join(state["argument_parts"])
            is_custom = state["custom"]
            if is_custom:
                custom_input = _custom_input_from_arguments(full_args)
                if custom_input:
                    send_event(
                        "response.custom_tool_call_input.delta",
                        {
                            "item_id": item_id,
                            "output_index": output_index,
                            "delta": custom_input,
                        },
                    )
                send_event(
                    "response.custom_tool_call_input.done",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "input": custom_input,
                    },
                )
                item = {
                    "id": item_id,
                    "type": "custom_tool_call",
                    "call_id": state["call_id"],
                    "name": state["name"],
                    "input": custom_input,
                }
            else:
                send_event(
                    "response.function_call_arguments.done",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "arguments": full_args,
                    },
                )
                item = {
                    "id": item_id,
                    "type": "function_call",
                    "status": "completed",
                    "call_id": state["call_id"],
                    "name": state["name"],
                    "arguments": full_args,
                }
            if state.get("namespace"):
                item["namespace"] = state["namespace"]
            output_items[output_index] = item
            send_event(
                "response.output_item.done",
                {"output_index": output_index, "item": item},
            )

    def close_all() -> None:
        for index in sorted(blocks):
            close_block(index)

    def start_block(index: int, block: dict[str, Any]) -> None:
        block_type = str(block.get("type") or "")
        output_index = len(output_items)
        if block_type == "thinking":
            item_id = f"rs_{uuid.uuid4().hex[:20]}"
            item = {
                "id": item_id,
                "type": "reasoning",
                "status": "in_progress",
                "summary": [],
                "content": [],
            }
            output_items.append(item)
            send_event(
                "response.output_item.added",
                {"output_index": output_index, "item": item},
            )
            send_event(
                "response.reasoning_summary_part.added",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": ""},
                },
            )
            state = {
                "kind": "thinking",
                "item_id": item_id,
                "output_index": output_index,
                "text_parts": [],
                "signature": "",
                "closed": False,
            }
            initial = block.get("thinking")
            if isinstance(initial, str) and initial:
                state["text_parts"].append(initial)
                send_event(
                    "response.reasoning_summary_text.delta",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "summary_index": 0,
                        "delta": initial,
                    },
                )
                send_event(
                    "response.reasoning_text.delta",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": 0,
                        "delta": initial,
                    },
                )
            blocks[index] = state
        elif block_type == "redacted_thinking":
            item_id = f"rs_{uuid.uuid4().hex[:20]}"
            item = {
                "id": item_id,
                "type": "reasoning",
                "status": "completed",
                "summary": [],
                "content": [],
                "encrypted_content": str(block.get("data") or ""),
            }
            output_items.append(item)
            send_event(
                "response.output_item.added",
                {"output_index": output_index, "item": item},
            )
            send_event(
                "response.output_item.done",
                {"output_index": output_index, "item": item},
            )
        elif block_type == "text":
            item_id = f"msg_{uuid.uuid4().hex[:20]}"
            item = {
                "id": item_id,
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
            }
            output_items.append(item)
            send_event(
                "response.output_item.added",
                {"output_index": output_index, "item": item},
            )
            send_event(
                "response.content_part.added",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            )
            state = {
                "kind": "message",
                "item_id": item_id,
                "output_index": output_index,
                "text_parts": [],
                "closed": False,
            }
            initial = block.get("text")
            if isinstance(initial, str) and initial:
                state["text_parts"].append(initial)
                send_event(
                    "response.output_text.delta",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": 0,
                        "delta": initial,
                    },
                )
            blocks[index] = state
        elif block_type == "tool_use":
            alias = str(block.get("name") or "")
            name, namespace, is_custom = _resolve_tool_identity(
                alias, tool_bindings, custom_names
            )
            item_id = (
                f"ctc_{uuid.uuid4().hex[:20]}"
                if is_custom
                else f"fc_{uuid.uuid4().hex[:20]}"
            )
            call_id = str(block.get("id") or f"call_{uuid.uuid4().hex[:12]}")
            if is_custom:
                item = {
                    "id": item_id,
                    "type": "custom_tool_call",
                    "call_id": call_id,
                    "name": name,
                    "input": "",
                }
            else:
                item = {
                    "id": item_id,
                    "type": "function_call",
                    "status": "in_progress",
                    "call_id": call_id,
                    "name": name,
                    "arguments": "",
                }
            if namespace:
                item["namespace"] = namespace
            output_items.append(item)
            send_event(
                "response.output_item.added",
                {"output_index": output_index, "item": item},
            )
            state = {
                "kind": "tool_use",
                "item_id": item_id,
                "output_index": output_index,
                "call_id": call_id,
                "name": name,
                "namespace": namespace,
                "custom": is_custom,
                "argument_parts": [],
                "closed": False,
            }
            initial = block.get("input")
            if isinstance(initial, dict) and initial:
                state["argument_parts"].append(
                    json.dumps(initial, ensure_ascii=False)
                )
            blocks[index] = state

    buffer = b""
    finished = False
    while not finished:
        try:
            chunk = upstream_response.read1(65536)
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception as exc:
            stream_error = {
                "code": "upstream_disconnect",
                "message": str(exc) or "upstream stream disconnected",
            }
            break
        if not chunk:
            if not saw_message_stop and stream_error is None:
                stream_error = {
                    "code": "upstream_disconnect",
                    "message": "upstream stream ended before message_stop",
                }
            break
        buffer += chunk
        while b"\n" in buffer:
            raw_line, buffer = buffer.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_text = line[5:].strip()
            if not data_text:
                continue
            try:
                event = json.loads(data_text)
            except Exception as exc:
                stream_error = {
                    "code": "upstream_invalid_json",
                    "message": f"invalid JSON from upstream stream: {exc}",
                }
                finished = True
                break
            if not isinstance(event, dict):
                stream_error = {
                    "code": "upstream_invalid_json",
                    "message": "upstream stream event must be a JSON object",
                }
                finished = True
                break
            event_type = str(event.get("type") or "")
            if event.get("error") or event_type == "error":
                error_obj = event.get("error")
                if isinstance(error_obj, dict):
                    message = str(error_obj.get("message") or "upstream stream error")
                    code = str(error_obj.get("code") or error_obj.get("type") or "upstream_error")
                else:
                    message = str(error_obj or event.get("message") or "upstream stream error")
                    code = "upstream_error"
                stream_error = {"code": code, "message": message}
                finished = True
                break
            if event_type == "message_start":
                message = event.get("message")
                if isinstance(message, dict):
                    apply_usage(message.get("usage"))
                continue
            if event_type == "content_block_start":
                index = _int_value(event.get("index"))
                block = event.get("content_block")
                if isinstance(block, dict):
                    start_block(index, block)
                continue
            if event_type == "content_block_delta":
                index = _int_value(event.get("index"))
                state = blocks.get(index)
                delta = event.get("delta")
                if state is None or not isinstance(delta, dict):
                    continue
                delta_type = str(delta.get("type") or "")
                if state["kind"] == "thinking":
                    if delta_type == "thinking_delta":
                        text = str(delta.get("thinking") or "")
                        if text:
                            state["text_parts"].append(text)
                            send_event(
                                "response.reasoning_text.delta",
                                {
                                    "item_id": state["item_id"],
                                    "output_index": state["output_index"],
                                    "content_index": 0,
                                    "delta": text,
                                },
                            )
                            send_event(
                                "response.reasoning_summary_text.delta",
                                {
                                    "item_id": state["item_id"],
                                    "output_index": state["output_index"],
                                    "summary_index": 0,
                                    "delta": text,
                                },
                            )
                    elif delta_type == "signature_delta":
                        state["signature"] += str(delta.get("signature") or "")
                elif state["kind"] == "message":
                    if delta_type == "text_delta":
                        text = str(delta.get("text") or "")
                        if text:
                            state["text_parts"].append(text)
                            send_event(
                                "response.output_text.delta",
                                {
                                    "item_id": state["item_id"],
                                    "output_index": state["output_index"],
                                    "content_index": 0,
                                    "delta": text,
                                },
                            )
                elif state["kind"] == "tool_use":
                    if delta_type == "input_json_delta":
                        partial = str(delta.get("partial_json") or "")
                        if partial:
                            state["argument_parts"].append(partial)
                            if not state["custom"]:
                                send_event(
                                    "response.function_call_arguments.delta",
                                    {
                                        "item_id": state["item_id"],
                                        "output_index": state["output_index"],
                                        "delta": partial,
                                    },
                                )
                continue
            if event_type == "content_block_stop":
                close_block(_int_value(event.get("index")))
                continue
            if event_type == "message_delta":
                delta = event.get("delta")
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    stop_reason = str(delta["stop_reason"])
                apply_usage(event.get("usage"))
                continue
            if event_type == "message_stop":
                saw_message_stop = True
                finished = True
                break

    if not saw_message_stop and stream_error is None:
        stream_error = {
            "code": "upstream_disconnect",
            "message": "upstream stream ended before message_stop",
        }
    if stream_error is not None:
        failed = _response_object(
            response_id=response_id,
            created_at=created_at,
            requested_model=requested_model,
            status="failed",
            output_items=output_items,
            output_text="",
            usage=_responses_usage_from_anthropic(usage),
            error=stream_error,
        )
        send_event("response.failed", {"response": failed})
        return "failed"

    close_all()
    status, incomplete_details = _responses_status_from_stop_reason(stop_reason)
    response = _response_object(
        response_id=response_id,
        created_at=created_at,
        requested_model=requested_model,
        status=status,
        output_items=output_items,
        output_text="".join(
            part.get("text", "")
            for item in output_items
            if item.get("type") == "message"
            for part in item.get("content", [])
            if part.get("type") == "output_text"
        ),
        usage=_responses_usage_from_anthropic(usage),
        incomplete_details=incomplete_details,
    )
    if status == "incomplete":
        send_event("response.incomplete", {"response": response})
    else:
        send_event("response.completed", {"response": response})
    return status
