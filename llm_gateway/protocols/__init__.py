"""Protocol translation helpers for compatibility adapters."""

from ..errors import UnsupportedFeatureError
from .chat import chat_completions_to_responses_json, responses_to_chat_completions
from .common import normalize_responses_payload
from .responses_to_anthropic_messages import (
    anthropic_messages_to_responses_json,
    responses_to_anthropic_messages,
    stream_anthropic_messages_as_responses,
)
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
    "anthropic_messages_to_responses_json",
    "build_chat_tool_bindings",
    "chat_completions_to_responses_json",
    "chat_tool_alias_for",
    "find_chat_tool_binding",
    "normalize_responses_payload",
    "responses_to_chat_completions",
    "responses_to_anthropic_messages",
    "stream_chat_completions_as_responses",
    "stream_anthropic_messages_as_responses",
]
