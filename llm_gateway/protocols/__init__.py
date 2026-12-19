"""Protocol translation helpers for compatibility adapters."""

from ..errors import UnsupportedFeatureError
from .chat import chat_completions_to_responses_json, responses_to_chat_completions
from .streaming import stream_chat_completions_as_responses
from .tools import (
    ChatToolBinding,
    build_chat_tool_bindings,
    chat_tool_alias_for,
    find_chat_tool_binding,
)

__all__ = [
    "ChatToolBinding",
    "UnsupportedFeatureError",
    "build_chat_tool_bindings",
    "chat_completions_to_responses_json",
    "chat_tool_alias_for",
    "find_chat_tool_binding",
    "responses_to_chat_completions",
    "stream_chat_completions_as_responses",
]
