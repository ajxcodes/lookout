"""Offline parity tests for the documented (unimplemented) Ring push path."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from lookout.adapters.ring_evm import RingEvmEvent, event_from_push_body
from lookout.adapters.ring_native import RingNativeAdapter
from lookout.adapters.ring_webrtc import ServerPushEvent, parse_server_message
from lookout.config.schema import RingConfig

_FIXTURES = Path(__file__).parent / "fixtures" / "ring_signaling" / "server"
_DOCS = Path(__file__).parent.parent / "docs" / "reverse-engineering"

_FORBIDDEN = (
    "sig=",
    "http://",
    "https://",
    "Bearer ",
    "refresh_token=",
    "eyJ",
    "synthetic-access-token",
)


def _fixture(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _body() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_fixture("push_event.json"))["message"]["body"]
    return data


def test_push_event_fixture_parses_into_signaling_message() -> None:
    """TR-16: the enriched fixture still parses as a server signaling message."""
    message = json.loads(_fixture("push_event.json"))["message"]

    parsed = parse_server_message(json.dumps(message))

    assert isinstance(parsed, ServerPushEvent)


def test_push_event_maps_to_the_evm_payload_shape() -> None:
    """TR-17: the inert mapper produces the same payload as the history lane."""
    body = _body()
    adapter = RingNativeAdapter(config=RingConfig())

    push_event = event_from_push_body(body)
    assert push_event is not None
    push_payload = adapter._map_evm_event("front_door", push_event)

    history_payload = adapter._map_evm_event(
        "front_door", RingEvmEvent.model_validate(body["event"])
    )

    assert push_payload is not None
    assert history_payload is not None
    assert set(push_payload) == set(history_payload)
    assert push_payload["metadata"]["cv_properties"] == history_payload["metadata"]["cv_properties"]


def test_push_fixture_contains_no_tokens_or_signed_urls() -> None:
    """TR-18: the push fixture stays synthetic, URL-free and token-free."""
    text = _fixture("push_event.json")

    offending = [token for token in _FORBIDDEN if token in text]

    assert offending == []


def test_push_event_documentation_records_mapping_and_deferral() -> None:
    """TR-19: the status record states the deferral and the mapping fields."""
    doc = (_DOCS / "ring-push-event-status.md").read_text(encoding="utf-8")

    assert "no push transport is implemented" in doc.lower()
    for literal in (
        "push_event",
        "push_subscribe",
        "doorbotids",
        "requested_notifications",
        "ingestion_time_ms",
        "feature-flagged",
        "open questions",
    ):
        assert literal in doc.lower(), literal
