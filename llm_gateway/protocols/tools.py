from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ChatToolBinding:
    alias: str
    namespace: str
    name: str
    custom: bool


def _safe_chat_tool_alias(
    namespace: str,
    name: str,
    used: set[str] | None = None,
) -> str:
    raw_name = f"{namespace}__{name}" if namespace else name
    safe_name = "".join(
        char
        if char.isascii() and (char.isalnum() or char in ("_", "-"))
        else "_"
        for char in raw_name
    ).strip("_")
    if not safe_name:
        safe_name = "tool"
    digest = hashlib.sha1(
        f"{namespace}\x00{name}".encode("utf-8")
    ).hexdigest()[:10]
    if len(safe_name) > 64:
        safe_name = f"{safe_name[:53]}_{digest}"
    reserved = used or set()
    if safe_name in reserved:
        suffix = f"_{digest}"
        safe_name = f"{safe_name[: 64 - len(suffix)]}{suffix}"
    return safe_name


def _tool_definition_name(tool: dict[str, Any]) -> str:
    nested = tool.get("function")
    if isinstance(nested, dict):
        return str(nested.get("name") or "")
    return str(tool.get("name") or "")


def _iter_response_tool_entries(
    payload: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list):
        return entries
    for tool in raw_tools:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type") or "")
        if tool_type == "namespace":
            namespace = str(tool.get("name") or "").strip()
            children = tool.get("tools")
            if not namespace or not isinstance(children, list):
                continue
            for child in children:
                if isinstance(child, dict) and str(
                    child.get("type") or ""
                ) in ("function", "custom"):
                    entries.append((namespace, child))
        elif tool_type in ("function", "custom"):
            entries.append(("", tool))
    return entries


def build_chat_tool_bindings(
    payload: dict[str, Any],
) -> dict[str, ChatToolBinding]:
    entries = _iter_response_tool_entries(payload)
    unnamespaced = [
        (namespace, tool)
        for namespace, tool in entries
        if not namespace
    ]
    namespaced = [
        (namespace, tool)
        for namespace, tool in entries
        if namespace
    ]
    bindings: dict[str, ChatToolBinding] = {}
    by_key: dict[tuple[str, str], ChatToolBinding] = {}
    used: set[str] = set()

    for namespace, tool in [*unnamespaced, *namespaced]:
        original_name = _tool_definition_name(tool)
        if not original_name:
            continue
        key = (namespace, original_name)
        if key in by_key:
            continue
        alias = _safe_chat_tool_alias(namespace, original_name, used)
        used.add(alias)
        binding = ChatToolBinding(
            alias=alias,
            namespace=namespace,
            name=original_name,
            custom=str(tool.get("type") or "") == "custom",
        )
        by_key[key] = binding
        bindings[alias] = binding
    return bindings


def find_chat_tool_binding(
    bindings: dict[str, ChatToolBinding],
    namespace: str,
    name: str,
) -> ChatToolBinding | None:
    for binding in bindings.values():
        if binding.namespace == namespace and binding.name == name:
            return binding
    for binding in bindings.values():
        if binding.alias == name and not namespace:
            return binding
    return None


def chat_tool_alias_for(
    bindings: dict[str, ChatToolBinding],
    namespace: str,
    name: str,
) -> str:
    binding = find_chat_tool_binding(bindings, namespace, name)
    if binding is not None:
        return binding.alias
    return _safe_chat_tool_alias(namespace, name, set(bindings))


def _namespace_description(
    description: object,
    namespace: str,
) -> str:
    text = str(description or "")
    if not namespace:
        return text
    prefix = f"Tool namespace: {namespace}"
    return f"{prefix}\n{text}" if text else prefix


def _convert_chat_tool_definition(
    tool: dict[str, Any],
    binding: ChatToolBinding,
) -> dict[str, Any] | None:
    if binding.custom:
        func_def = {
            "name": binding.alias,
            "description": _namespace_description(
                tool.get("description"), binding.namespace
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {
                        "type": "string",
                        "description": "Freeform input payload",
                    }
                },
                "required": ["input"],
            },
        }
        return {"type": "function", "function": func_def}

    nested = tool.get("function")
    if isinstance(nested, dict):
        func_def = copy.deepcopy(nested)
        func_def["name"] = binding.alias
        func_def["description"] = _namespace_description(
            func_def.get("description"), binding.namespace
        )
        return {"type": "function", "function": func_def}

    func_def: dict[str, Any] = {"name": binding.alias}
    description = _namespace_description(
        tool.get("description"), binding.namespace
    )
    if description:
        func_def["description"] = description
    if isinstance(tool.get("parameters"), dict):
        func_def["parameters"] = tool["parameters"]
    if isinstance(tool.get("strict"), bool):
        func_def["strict"] = tool["strict"]
    return {"type": "function", "function": func_def}
