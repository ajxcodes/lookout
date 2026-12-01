"""Offline tests for the typed Ring EVM history/media client."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from lookout.adapters.ring_evm import (
    MediaKind,
    MediaProbe,
    RingCloudMedia,
    RingEvmAuthError,
    RingEvmClient,
    RingEvmError,
    RingEvmEvent,
    RingEvmResponseError,
    _extract_event_dicts,
    media_kind_for,
    redact_url,
)
from lookout.config.schema import RingConfig

_FIXTURES = Path(__file__).parent / "fixtures" / "ring_evm"
_TOKEN = "synthetic-access-token"
_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
_REPO_ROOT = Path(__file__).parent.parent


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
    return data


def _mock_client(
    handler: Any, *, token: str | None = _TOKEN
) -> tuple[RingEvmClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return RingEvmClient(RingConfig(), access_token=token, client=http), http


def _json_body(request: httpx.Request) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(request.content)
    return value


def test_ring_config_exposes_evm_history_default_off() -> None:
    """TR-7: the EVM lane is opt-in and typos still fail validation."""
    assert RingConfig().evm_history is False
    assert RingConfig(evm_history=True).evm_history is True
    with pytest.raises(ValidationError):
        RingConfig(not_a_real_field=True)


async def test_evm_client_parses_synthetic_golden_history_response() -> None:
    """TR-8: the golden history envelope parses into typed models."""
    fixture = _fixture("history_events.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture)

    client, _ = _mock_client(handler)
    page = await client.get_events("100000001", since=datetime(2025, 12, 31, 23, 55, tzinfo=UTC))

    assert len(page.events) == 3
    event = page.events[0]
    assert event.event_id == "synthetic-event-0001"
    assert event.source_id == "100000001"
    assert event.event_type == "motion"
    assert event.cv is not None
    assert event.cv.detection_type == "human"
    media = event.media[0]
    assert media.manifest_id == "synthetic-manifest-0001"
    assert media.file_type == "video/mp4"
    assert media.is_e2ee is False
    assert event.primary_media() is not None
    assert event.primary_media().media_kind() is MediaKind.MP4  # type: ignore[union-attr]


async def test_evm_client_history_request_body_is_pinned_for_open_question(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-9: the candidate request body is pinned, and no token leaks."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"events": [], "total": 0})

    client, _ = _mock_client(handler)
    caplog.set_level(logging.DEBUG)
    await client.get_events("100000001", since=datetime(2025, 12, 31, 23, 55, tzinfo=UTC))

    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert request.url.path == "/evm/v3/history/events"
    assert _json_body(request) == {
        "sourceId": "100000001",
        "startTime": "2025-12-31T23:55:00Z",
        "limit": 50,
        "offset": 0,
    }
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert request.headers["accept"] == "application/json"
    assert request.headers["content-type"] == "application/json"
    assert _TOKEN not in repr(client)
    assert _TOKEN not in caplog.text


async def test_evm_client_accepts_list_and_envelope_response_shapes() -> None:
    """TR-10: array and events/items/data envelopes parse; bad rows are skipped."""
    event = {"eventId": "synthetic-event-0001", "sourceId": "100000001"}
    shapes: list[Any] = [
        [event],
        {"events": [event]},
        {"items": [event]},
        {"data": [event]},
    ]
    responses = iter(shapes)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    client, _ = _mock_client(handler)
    parsed: list[list[str | None]] = []
    for _ in shapes:
        page = await client.get_events("100000001")
        parsed.append([item.event_id for item in page.events])

    assert parsed == [["synthetic-event-0001"]] * 4

    def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": []})

    client, _ = _mock_client(malformed)
    with pytest.raises(RingEvmResponseError):
        await client.get_events("100000001")

    def partly_malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"events": [event, {"eventId": {"nested": True}}]},
        )

    client, _ = _mock_client(partly_malformed)
    page = await client.get_events("100000001")
    assert [item.event_id for item in page.events] == ["synthetic-event-0001"]


async def test_evm_client_get_event_parses_single_event() -> None:
    """TR-11: single-event fetch accepts bare/event/data shapes and 404 is None."""
    fixture = _fixture("event_single.json")
    bare = fixture["event"]
    responses: list[Any] = [fixture, bare, {"data": bare}]
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=responses[len(calls) - 1])

    client, _ = _mock_client(handler)
    for _ in responses:
        event = await client.get_event("synthetic-event-0001")
        assert event is not None
        assert event.event_id == "synthetic-event-0001"
        assert event.media[0].manifest_id == "synthetic-manifest-0001"
    assert calls[0].url.path == "/evm/v2/history/events/synthetic-event-0001"

    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "synthetic"})

    client, _ = _mock_client(not_found)
    assert await client.get_event("synthetic-event-0001") is None


async def test_evm_client_paginates_by_offset_and_cursor() -> None:
    """TR-12: offsets advance and hasMore/total/nextPageToken drive next_page."""
    bodies: list[dict[str, Any]] = []
    responses: list[Any] = [
        {"events": [], "hasMore": True},
        {"events": [], "total": 50},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(_json_body(request))
        return httpx.Response(200, json=responses[len(bodies) - 1])

    client, _ = _mock_client(handler)
    first = await client.get_events("100000001", page=0)
    assert first.next_page == 1
    assert bodies[0]["offset"] == 0
    second = await client.get_events("100000001", page=1)
    assert second.next_page is None
    assert bodies[1]["offset"] == 50

    def total_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"events": [], "total": 50})

    client, _ = _mock_client(total_handler)
    assert (await client.get_events("100000001", page=0)).next_page is None

    def cursor_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"events": [], "nextPageToken": "synthetic-token"})

    client, _ = _mock_client(cursor_handler)
    assert (await client.get_events("100000001", page=0)).next_page == 1


async def test_evm_fetch_media_accepts_only_validated_mp4() -> None:
    """TR-13: only content-typed MP4 with ftyp bytes is usable."""
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(httpx.Headers(request.headers))
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=_MP4)

    client, _ = _mock_client(handler)
    media = RingCloudMedia(url="https://media.example.invalid/clip.mp4?sig=synthetic")
    probe = await client.fetch_media(media)

    assert probe == MediaProbe(kind=MediaKind.MP4, content_type="video/mp4", content=_MP4)
    assert probe.usable is True
    assert "authorization" not in seen_headers[0]

    def html_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"<html>")

    client, _ = _mock_client(html_handler)
    probe = await client.fetch_media(media)
    assert probe.reason == "invalid_mp4_payload"
    assert probe.content is None

    client, _ = _mock_client(handler)
    probe = await client.fetch_media(media, max_bytes=8)
    assert probe.reason == "media_too_large"
    assert probe.content is None

    def octet_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/octet-stream"})

    client, _ = _mock_client(octet_handler)
    probe = await client.fetch_media(media)
    assert probe.reason == "unsupported_content_type"
    assert probe.content is None


async def test_evm_fetch_media_recognises_hls_dash_and_webm_without_downloading() -> None:
    """TR-14: HLS/DASH/WEBM are classified and never returned as clip bytes."""
    cases = [
        ("application/x-mpegURL", MediaKind.HLS, "hls_not_downloadable"),
        ("application/dash+xml", MediaKind.DASH, "dash_not_downloadable"),
        ("video/webm", MediaKind.WEBM, "webm_not_mp4"),
    ]
    for content_type, kind, reason in cases:

        def handler(
            request: httpx.Request,
            content_type: str = content_type,
        ) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": content_type}, content=b"x")

        client, _ = _mock_client(handler)
        media = RingCloudMedia(url="https://media.example.invalid/clip", file_type=content_type)
        probe = await client.fetch_media(media)
        assert probe.kind is kind
        assert probe.reason == reason
        assert probe.content is None
        assert probe.usable is False


async def test_evm_fetch_media_skips_e2ee_without_an_http_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-15: E2EE media is skipped before any network call or log leak."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("E2EE media must not trigger an HTTP request")

    client, _ = _mock_client(handler)
    media = RingCloudMedia(url="https://media.example.invalid/clip.mp4?sig=synthetic", is_e2ee=True)
    caplog.set_level(logging.DEBUG)
    probe = await client.fetch_media(media)

    assert probe.reason == "e2ee_unsupported"
    assert probe.usable is False
    assert calls == []
    assert "sig=" not in caplog.text
    assert "media.example.invalid" not in caplog.text


async def test_evm_client_repr_and_errors_never_leak_token_or_url() -> None:
    """TR-16: fixed error text and reprs never echo tokens, URLs or credentials."""

    def status_handler(status: int) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"error": "synthetic"})

        return handler

    expectations = {
        401: RingEvmAuthError,
        403: RingEvmAuthError,
        429: RingEvmResponseError,
        500: RingEvmResponseError,
    }
    for status, error_type in expectations.items():
        client, _ = _mock_client(status_handler(status))
        with pytest.raises(error_type) as excinfo:
            await client.get_events("100000001")
        message = str(excinfo.value)
        assert _TOKEN not in message
        assert "sig=" not in message

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{_TOKEN} https://media.example.invalid/clip.mp4?sig=synthetic")

    client, _ = _mock_client(connect_handler)
    with pytest.raises(RingEvmError) as excinfo:
        await client.get_events("100000001")
    message = str(excinfo.value)
    assert _TOKEN not in message
    assert "sig=" not in message
    assert _TOKEN not in repr(client)

    media_repr = repr(RingCloudMedia(url="https://media.example.invalid/clip.mp4?sig=synthetic"))
    assert "media.example.invalid" not in media_repr
    assert "sig=" not in media_repr

    event_repr = repr(RingEvmEvent(credentials={"token": _TOKEN}))
    assert _TOKEN not in event_repr

    visualization_repr = repr(
        RingEvmEvent(
            visualizations=[{"url": "https://media.example.invalid/thumb.jpg?sig=synthetic"}]
        )
    )
    assert "media.example.invalid" not in visualization_repr
    assert "sig=" not in visualization_repr


def test_redact_url_strips_query_and_userinfo() -> None:
    """TR-17: redact_url keeps scheme/host/path and drops the rest."""
    assert (
        redact_url("https://user:pass@media.example.invalid/clip.mp4?sig=SECRET#frag")
        == "https://media.example.invalid/clip.mp4"
    )
    assert redact_url("not a url") == "not a url"
    assert redact_url("") == ""


def test_media_kind_for_normalises_parameters() -> None:
    """The content-type classifier tolerates case and parameters."""
    assert media_kind_for("VIDEO/MP4; charset=binary") is MediaKind.MP4
    assert media_kind_for("application/vnd.apple.mpegurl") is MediaKind.HLS
    assert media_kind_for(None) is MediaKind.UNKNOWN


async def test_evm_client_activity_feed_request_is_pinned_for_open_question() -> None:
    """TR-1: the activity feed is a pinned GET candidate with query params."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"events": [], "total": 0})

    client, _ = _mock_client(handler)
    await client.get_activity_feed("100000001", since=datetime(2025, 12, 31, 23, 55, tzinfo=UTC))

    assert len(calls) == 1
    request = calls[0]
    assert request.method == "GET"
    assert request.url.path == "/evm/v2/activity_feed/events"
    assert dict(request.url.params) == {
        "limit": "50",
        "offset": "0",
        "sourceId": "100000001",
        "startTime": "2025-12-31T23:55:00Z",
    }


async def test_evm_client_activity_feed_parses_events_and_drops_foreign_sources() -> None:
    """TR-2: the feed drops rows whose ``sourceId`` names another device."""
    payload = {
        "events": [
            {"eventId": "synthetic-event-0001", "sourceId": "100000001"},
            {"eventId": "foreign-event-0002", "sourceId": "100000002"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client, _ = _mock_client(handler)
    page = await client.get_activity_feed("100000001")

    assert [event.event_id for event in page.events] == ["synthetic-event-0001"]


async def test_evm_client_repr_still_hides_token_after_typed_diagnostics() -> None:
    """TR-2: new wiring fields and typed errors still never render a secret."""
    device_id = "100000001"
    hardware_id = "synthetic-hardware-id"

    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(406, json={"error": "synthetic"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(rejected))
    client = RingEvmClient(
        RingConfig(),
        access_token=_TOKEN,
        client=http,
        hardware_id=hardware_id,
        user_agent="android:com.ringapp:6.62.0",
        client_api_version=11,
    )
    rendered = repr(client)
    for secret in (_TOKEN, hardware_id, device_id):
        assert secret not in rendered
    with pytest.raises(RingEvmResponseError) as excinfo:
        await client.get_events(device_id)
    message = str(excinfo.value)
    for secret in (_TOKEN, hardware_id, device_id, "sig="):
        assert secret not in message

    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "https://media.example.invalid/clip.mp4?sig=synthetic"},
            content=b"<html>",
        )

    client, _ = _mock_client(redirect)
    with pytest.raises(RingEvmResponseError) as excinfo:
        await client.get_activity_feed(device_id)
    message = str(excinfo.value)
    assert "media.example.invalid" not in message
    assert "sig=" not in message

    def connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{_TOKEN} https://media.example.invalid/clip.mp4?sig=synthetic")

    client, _ = _mock_client(connect)
    with pytest.raises(RingEvmError) as excinfo:
        await client.get_events(device_id)
    assert _TOKEN not in str(excinfo.value)
    assert "sig=" not in str(excinfo.value)


async def test_evm_activity_feed_still_drops_foreign_sources_after_hardening() -> None:
    """TR-3: the pre-change foreign-source filter is unchanged."""
    payload = {
        "events": [
            {"eventId": "synthetic-event-0001", "sourceId": "100000001"},
            {"eventId": "foreign-event-0002", "sourceId": "100000002"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client, _ = _mock_client(handler)
    page = await client.get_activity_feed("100000001")

    assert [event.event_id for event in page.events] == ["synthetic-event-0001"]


async def test_evm_client_sends_hardware_id_header_when_configured() -> None:
    """TR-6: both endpoints carry hardware_id only when it is supplied."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"events": []})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = RingEvmClient(
        RingConfig(), access_token=_TOKEN, client=http, hardware_id="synthetic-hardware-id"
    )
    await client.get_events("100000001")
    await client.get_activity_feed("100000001")

    assert [request.headers["hardware_id"] for request in seen] == [
        "synthetic-hardware-id",
        "synthetic-hardware-id",
    ]
    assert "synthetic-hardware-id" not in repr(client)

    plain, _ = _mock_client(handler)
    seen.clear()
    await plain.get_events("100000001")
    await plain.get_activity_feed("100000001")
    assert all("hardware_id" not in request.headers for request in seen)


async def test_evm_response_error_preserves_status_and_reason_without_secrets() -> None:
    """TR-7: a 406 carries typed diagnostics and no token or signed URL."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(406, json={"error": "synthetic"})

    client, _ = _mock_client(handler)
    with pytest.raises(RingEvmResponseError) as excinfo:
        await client.get_events("100000001")

    error = excinfo.value
    assert error.status_code == 406
    assert error.reason == "http_rejected"
    assert error.content_type == "application/json"
    assert _TOKEN not in str(error)
    assert "sig=" not in str(error)


async def test_evm_client_reports_redirect_instead_of_parsing_html() -> None:
    """TR-8: a 3xx is a typed redirect failure, never a parsed event page."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "https://media.example.invalid/clip.mp4?sig=synthetic"},
            content=b"<html>moved</html>",
        )

    client, _ = _mock_client(handler)
    with pytest.raises(RingEvmResponseError) as excinfo:
        await client.get_events("100000001")

    error = excinfo.value
    assert error.status_code == 302
    assert error.reason == "redirected"
    assert "media.example.invalid" not in str(error)
    assert "sig=" not in str(error)


async def test_evm_history_drops_foreign_source_rows() -> None:
    """TR-9: history rows whose sourceId names another device are dropped."""
    payload = {
        "events": [
            {"eventId": "synthetic-event-0001", "sourceId": "100000001"},
            {"eventId": "foreign-event-0002", "sourceId": "100000002"},
            {"eventId": "unlabelled-event-0003"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client, _ = _mock_client(handler)
    page = await client.get_events("100000001")

    assert [event.event_id for event in page.events] == [
        "synthetic-event-0001",
        "unlabelled-event-0003",
    ]


async def test_evm_client_activity_feed_fixture_parses_and_redacts() -> None:
    """TR-10: the measured mapping envelope parses and never renders a URL."""
    fixture = _fixture("activity_feed_events.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture)

    client, _ = _mock_client(handler)
    page = await client.get_activity_feed("100000001")

    assert [event.event_id for event in page.events] == [
        "synthetic-feed-0001",
        "synthetic-feed-0003",
    ]
    assert len(page.events) == 2
    assert {event.source_id for event in page.events} == {"100000001"}
    first, third = page.events
    assert first.event_type == "motion"
    assert first.subtype == "human"
    assert first.started_at == datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
    assert first.end_time == "2026-01-01T00:01:10Z"
    assert first.primary_media() is not None
    assert first.primary_media().manifest_id == "synthetic-feed-manifest-0001"  # type: ignore[union-attr]
    assert third.primary_media() is not None
    assert third.primary_media().manifest_id == "synthetic-feed-manifest-0003"  # type: ignore[union-attr]
    for event in page.events:
        rendered = repr(event)
        assert "sig=" not in rendered
        assert "media.example.invalid" not in rendered


def test_extract_event_dicts_accepts_only_the_measured_mapping_envelope() -> None:
    """The measured ``events`` mapping is the one new shape; others stay rejected."""
    first = {"id": "synthetic-feed-0001"}
    second = {"id": "synthetic-feed-0002"}

    assert _extract_event_dicts({"events": {"a": first, "b": second}}) == [first, second]
    assert _extract_event_dicts({"events": {}}) == []
    assert _extract_event_dicts({"events": [first]}) == [first]
    assert _extract_event_dicts([first]) == [first]

    with pytest.raises(RingEvmResponseError) as excinfo:
        _extract_event_dicts({"events": {"a": "not-an-object"}})
    assert excinfo.value.reason == "unexpected_shape"
    with pytest.raises(RingEvmResponseError) as excinfo:
        _extract_event_dicts({"unexpected": {"a": first}})
    assert excinfo.value.reason == "unexpected_shape"
    with pytest.raises(RingEvmResponseError) as excinfo:
        _extract_event_dicts({"data": {"a": first}})
    assert excinfo.value.reason == "unexpected_shape"
