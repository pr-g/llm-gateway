from __future__ import annotations

import http.client
import json
import time
import uuid
from typing import Any, Callable

from .chat import (
    _chat_content_text,
    _extract_chat_reasoning,
    _normalize_chat_usage,
)
from .common import (
    _custom_input_from_arguments,
    _resolve_tool_identity,
    _response_object,
    _response_terminal_state,
)
from .tools import ChatToolBinding


def _sse_event(event_type: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_type}\ndata: {data}\n\n".encode("utf-8")


def stream_chat_completions_as_responses(
    upstream_response: http.client.HTTPResponse,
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
        event_body = {"type": event_type, "sequence_number": next_seq(), **payload}
        emit(_sse_event(event_type, event_body))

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
    send_event("response.created", {"response": {**base_response, "status": "in_progress"}})
    send_event("response.in_progress", {"response": base_response})

    output_items: list[dict[str, Any]] = []
    reasoning_index: int | None = None
    reasoning_item_id = ""
    reasoning_parts: list[str] = []

    message_index: int | None = None
    message_item_id = ""
    message_parts: list[str] = []

    tool_states: dict[int, dict[str, Any]] = {}
    final_usage = _normalize_chat_usage(None)

    def ensure_reasoning_started() -> None:
        nonlocal reasoning_index, reasoning_item_id
        if reasoning_index is not None:
            return
        reasoning_index = len(output_items)
        reasoning_item_id = f"rs_{uuid.uuid4().hex[:20]}"
        item = {
            "id": reasoning_item_id,
            "type": "reasoning",
            "status": "in_progress",
            "summary": [],
            "content": [],
        }
        output_items.append(item)
        send_event(
            "response.output_item.added",
            {"output_index": reasoning_index, "item": item},
        )
        send_event(
            "response.reasoning_summary_part.added",
            {
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": ""},
            },
        )

    def close_reasoning() -> None:
        nonlocal reasoning_index
        if reasoning_index is None:
            return
        full_text = "".join(reasoning_parts)
        send_event(
            "response.reasoning_summary_text.done",
            {
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "summary_index": 0,
                "text": full_text,
            },
        )
        part = {"type": "summary_text", "text": full_text}
        send_event(
            "response.reasoning_summary_part.done",
            {
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "summary_index": 0,
                "part": part,
            },
        )
        send_event(
            "response.reasoning_text.done",
            {
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "content_index": 0,
                "text": full_text,
            },
        )
        completed_item = {
            "id": reasoning_item_id,
            "type": "reasoning",
            "status": "completed",
            "summary": [part],
            "content": [{"type": "reasoning_text", "text": full_text}],
        }
        output_items[reasoning_index] = completed_item
        send_event(
            "response.output_item.done",
            {"output_index": reasoning_index, "item": completed_item},
        )
        reasoning_index = None

    def ensure_message_started() -> None:
        nonlocal message_index, message_item_id
        if message_index is not None:
            return
        close_reasoning()
        message_index = len(output_items)
        message_item_id = f"msg_{uuid.uuid4().hex[:20]}"
        item = {
            "id": message_item_id,
            "type": "message",
            "role": "assistant",
            "status": "in_progress",
            "content": [],
        }
        output_items.append(item)
        send_event(
            "response.output_item.added",
            {"output_index": message_index, "item": item},
        )
        send_event(
            "response.content_part.added",
            {
                "item_id": message_item_id,
                "output_index": message_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
        )

    def close_message() -> None:
        nonlocal message_index
        if message_index is None:
            return
        full_text = "".join(message_parts)
        send_event(
            "response.output_text.done",
            {
                "item_id": message_item_id,
                "output_index": message_index,
                "content_index": 0,
                "text": full_text,
            },
        )
        part = {"type": "output_text", "text": full_text, "annotations": []}
        send_event(
            "response.content_part.done",
            {
                "item_id": message_item_id,
                "output_index": message_index,
                "content_index": 0,
                "part": part,
            },
        )
        completed_item = {
            "id": message_item_id,
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [part],
        }
        output_items[message_index] = completed_item
        send_event(
            "response.output_item.done",
            {"output_index": message_index, "item": completed_item},
        )
        message_index = None

    def publish_tool(state: dict[str, Any]) -> None:
        if state["published"]:
            return
        original_name, namespace, is_custom = _resolve_tool_identity(
            state["name"], tool_bindings, custom_names
        )
        state["name"] = original_name
        state["namespace"] = namespace
        state["custom"] = is_custom
        if state["custom"] and not state["item_id"].startswith("ctc_"):
            state["item_id"] = f"ctc_{uuid.uuid4().hex[:20]}"
        if not state["call_id"]:
            state["call_id"] = f"call_{uuid.uuid4().hex[:12]}"
        state["output_index"] = len(output_items)
        if state["custom"]:
            item = {
                "id": state["item_id"],
                "type": "custom_tool_call",
                "call_id": state["call_id"],
                "name": state["name"],
                "input": "",
            }
        else:
            item = {
                "id": state["item_id"],
                "type": "function_call",
                "status": "in_progress",
                "call_id": state["call_id"],
                "name": state["name"],
                "arguments": "",
            }
        if state.get("namespace"):
            item["namespace"] = state["namespace"]
        output_items.append(item)
        state["published"] = True
        send_event(
            "response.output_item.added",
            {"output_index": state["output_index"], "item": item},
        )
        buffered = "".join(state["arguments"])
        if buffered and not state["custom"]:
            send_event(
                "response.function_call_arguments.delta",
                {
                    "item_id": state["item_id"],
                    "output_index": state["output_index"],
                    "delta": buffered,
                },
            )
            state["published_argument_count"] = len(state["arguments"])

    def close_tools() -> None:
        for idx in sorted(tool_states.keys()):
            state = tool_states[idx]
            if state["closed"]:
                continue
            publish_tool(state)
            full_args = "".join(state["arguments"])
            if state["custom"]:
                custom_input = _custom_input_from_arguments(full_args)
                if custom_input:
                    send_event(
                        "response.custom_tool_call_input.delta",
                        {
                            "item_id": state["item_id"],
                            "output_index": state["output_index"],
                            "delta": custom_input,
                        },
                    )
                send_event(
                    "response.custom_tool_call_input.done",
                    {
                        "item_id": state["item_id"],
                        "output_index": state["output_index"],
                        "input": custom_input,
                    },
                )
                completed_item = {
                    "id": state["item_id"],
                    "type": "custom_tool_call",
                    "call_id": state["call_id"],
                    "name": state["name"],
                    "input": custom_input,
                }
                if state.get("namespace"):
                    completed_item["namespace"] = state["namespace"]
            else:
                send_event(
                    "response.function_call_arguments.done",
                    {
                        "item_id": state["item_id"],
                        "output_index": state["output_index"],
                        "arguments": full_args,
                    },
                )
                completed_item = {
                    "id": state["item_id"],
                    "type": "function_call",
                    "status": "completed",
                    "call_id": state["call_id"],
                    "name": state["name"],
                    "arguments": full_args,
                }
                if state.get("namespace"):
                    completed_item["namespace"] = state["namespace"]
            output_items[state["output_index"]] = completed_item
            send_event(
                "response.output_item.done",
                {"output_index": state["output_index"], "item": completed_item},
            )
            state["closed"] = True

    buffer = b""
    finished = False
    saw_done = False
    finish_reason = ""
    stream_error: dict[str, str] | None = None

    while not finished:
        try:
            chunk = upstream_response.read1(65536)
        except (BrokenPipeError, ConnectionResetError):
            raise
        except (OSError, http.client.HTTPException) as exc:
            stream_error = {
                "code": "upstream_disconnect",
                "message": str(exc) or "upstream stream disconnected",
            }
            break
        if not chunk:
            if not saw_done and not finish_reason and stream_error is None:
                stream_error = {
                    "code": "upstream_disconnect",
                    "message": "upstream stream ended before a terminal event",
                }
            break
        buffer += chunk
        while b"\n" in buffer:
            raw_line, buffer = buffer.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data_text = line[5:].strip()
            if not data_text:
                continue
            if data_text == "[DONE]":
                saw_done = True
                finished = True
                break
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

            raw_error = event.get("error")
            if raw_error or event.get("type") == "error":
                error_obj = raw_error if isinstance(raw_error, dict) else {}
                stream_error = {
                    "code": str(
                        error_obj.get("code")
                        or error_obj.get("type")
                        or "upstream_error"
                    ),
                    "message": str(
                        error_obj.get("message")
                        or raw_error
                        or event.get("message")
                        or "upstream stream error"
                    ),
                }
                finished = True
                break

            if event.get("usage"):
                final_usage = _normalize_chat_usage(event.get("usage"))

            choices = event.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue

            reasoning_delta = _extract_chat_reasoning(delta)
            if isinstance(reasoning_delta, str) and reasoning_delta:
                ensure_reasoning_started()
                reasoning_parts.append(reasoning_delta)
                send_event(
                    "response.reasoning_summary_text.delta",
                    {
                        "item_id": reasoning_item_id,
                        "output_index": reasoning_index,
                        "summary_index": 0,
                        "delta": reasoning_delta,
                    },
                )
                send_event(
                    "response.reasoning_text.delta",
                    {
                        "item_id": reasoning_item_id,
                        "output_index": reasoning_index,
                        "content_index": 0,
                        "delta": reasoning_delta,
                    },
                )

            content_delta = _chat_content_text(delta.get("content"))
            if isinstance(content_delta, str) and content_delta:
                ensure_message_started()
                message_parts.append(content_delta)
                send_event(
                    "response.output_text.delta",
                    {
                        "item_id": message_item_id,
                        "output_index": message_index,
                        "content_index": 0,
                        "delta": content_delta,
                    },
                )

            delta_tools = delta.get("tool_calls")
            if isinstance(delta_tools, list):
                close_reasoning()
                close_message()
                for tool_delta in delta_tools:
                    if not isinstance(tool_delta, dict):
                        continue
                    tc_index = int(tool_delta.get("index", 0) or 0)
                    func = tool_delta.get("function") or {}
                    if tc_index not in tool_states:
                        item_id = f"fc_{uuid.uuid4().hex[:20]}"
                        call_id = str(tool_delta.get("id") or "")
                        tool_states[tc_index] = {
                            "item_id": item_id,
                            "call_id": call_id,
                            "name": "",
                            "output_index": None,
                            "arguments": [],
                            "closed": False,
                            "published": False,
                            "custom": False,
                            "namespace": "",
                            "published_argument_count": 0,
                        }
                    state = tool_states[tc_index]
                    if tool_delta.get("id") and not state["call_id"]:
                        state["call_id"] = str(tool_delta["id"])
                    if func.get("name") and not state["name"]:
                        state["name"] = str(func["name"])
                    if state["name"] and not state["published"]:
                        publish_tool(state)
                    arg_delta = func.get("arguments")
                    if isinstance(arg_delta, str) and arg_delta:
                        state["arguments"].append(arg_delta)
                        if state["published"] and not state["custom"]:
                            send_event(
                                "response.function_call_arguments.delta",
                                {
                                    "item_id": state["item_id"],
                                    "output_index": state["output_index"],
                                    "delta": arg_delta,
                                },
                            )

    if stream_error is not None:
        failed_response = _response_object(
            response_id=response_id,
            created_at=created_at,
            requested_model=requested_model,
            status="failed",
            output_items=output_items,
            output_text="".join(message_parts),
            usage=final_usage,
            error=stream_error,
        )
        send_event("response.failed", {"response": failed_response})
        return "failed"

    status, incomplete_details = _response_terminal_state(finish_reason)
    close_reasoning()
    close_message()
    close_reasoning()
    if status == "completed":
        close_tools()

    response = _response_object(
        response_id=response_id,
        created_at=created_at,
        requested_model=requested_model,
        status=status,
        output_items=output_items,
        output_text="".join(message_parts),
        usage=final_usage,
        incomplete_details=incomplete_details,
    )
    if status == "incomplete":
        send_event("response.incomplete", {"response": response})
    else:
        send_event("response.completed", {"response": response})
    return status
