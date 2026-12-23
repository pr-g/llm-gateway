"""Declarative registry of Responses compatibility adapters."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AdapterSpec:
    name: str
    inbound_protocol: str
    upstream_protocol: str


RESPONSE_ADAPTERS: tuple[AdapterSpec, ...] = (
    AdapterSpec(
        name="responses_via_chat_v1",
        inbound_protocol="responses",
        upstream_protocol="chat_completions",
    ),
    AdapterSpec(
        name="responses_to_anthropic_messages_v1",
        inbound_protocol="responses",
        upstream_protocol="messages",
    ),
)


def adapters_for_inbound(inbound_protocol: str) -> tuple[AdapterSpec, ...]:
    return tuple(
        adapter
        for adapter in RESPONSE_ADAPTERS
        if adapter.inbound_protocol == inbound_protocol
    )
