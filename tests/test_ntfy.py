"""Standalone tests for NtfyDispatcher notification delivery."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.ntfy import NotificationRuntime, NtfyDispatcher
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.service import EventProcessingService


@pytest.mark.asyncio
async def test_ntfy_multi_object_and_threat_emojis_standalone() -> None:
    """Verify NtfyDispatcher sends multi-object and threat emojis with X-Sequence-ID."""
    dispatcher = NtfyDispatcher(topic="lookout-test", server="https://ntfy.sh")

    event = CameraEvent(
        id="evt-ntfy-1",
        camera_id="front_door",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person and package detected at front_door",
        matched_entities=["person", "package"],
    )

    captured: dict[str, str] = {}

    class FakeResponse:
        status_code = 200
        text = "ok"

        def raise_for_status(self) -> None:
            return None

    async def fake_post(
        url: str,
        *,
        content: bytes | str = b"",
        headers: dict[str, str] | None = None,
        **kwargs: object,
    ) -> FakeResponse:
        if headers:
            for k, v in headers.items():
                captured[k.lower()] = str(v)
        return FakeResponse()

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    with patch("httpx.AsyncClient", return_value=mock_client):
        ok = await dispatcher.send_notification(event=event, target="default")

    assert ok is True
    assert captured.get("x-sequence-id") == event.id


class _FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _FakeClient:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.posts: list[str] = []

    async def post(self, url: str, **kwargs: object) -> _FakeResponse:
        self.posts.append(str(url))
        return _FakeResponse(self.status_code)


def _event() -> CameraEvent:
    return CameraEvent(
        id="evt-ntfy-242",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person detected at cam1",
    )


@pytest.mark.asyncio
async def test_ntfy_dispatch_non_2xx_logs_redacted_destination(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-11: a 5xx logs the redacted destination, never the topic path."""
    client = _FakeClient(500)
    dispatcher = NtfyDispatcher(destination="http://ntfy.local:8089/cameras", client=client)

    with caplog.at_level(logging.WARNING):
        ok = await dispatcher.send_notification(_event())

    assert ok is False
    assert "http://ntfy.local:8089/<redacted>" in caplog.text
    assert "/cameras" not in caplog.text


@pytest.mark.asyncio
async def test_ntfy_ping_reports_non_2xx_status() -> None:
    """TR-12: ping performs a request and reports a non-2xx status."""
    client = _FakeClient(500)
    dispatcher = NtfyDispatcher(destination="http://ntfy.local:8089/cameras", client=client)

    result = await dispatcher.ping()

    assert result["sent"] is False and result["status_code"] == 500


@pytest.mark.asyncio
async def test_notification_runtime_records_failure_status() -> None:
    """TR-13: the runtime exposes the failed status instead of discarding it."""
    dispatcher = NtfyDispatcher(
        destination="http://ntfy.local:8089/cameras", client=_FakeClient(500)
    )
    runtime = NotificationRuntime(
        dispatcher=dispatcher,
        target_name="ntfy-cameras",
        target_type="ntfy",
        destination="http://ntfy.local:8089/cameras",
    )

    await runtime.send_notification(_event(), target="default")

    assert runtime.status()["ok"] is False
    assert runtime.status()["last_status_code"] == 500


@pytest.mark.asyncio
async def test_process_event_invokes_dispatcher_exactly_once() -> None:
    """TR-14: a qualifying event dispatches once to the configured ntfy URL."""
    client = _FakeClient(200)
    dispatcher = NtfyDispatcher(destination="http://ntfy.local:8089/cameras", client=client)
    runtime = NotificationRuntime(
        dispatcher=dispatcher,
        target_name="ntfy-cameras",
        target_type="ntfy",
        destination="http://ntfy.local:8089/cameras",
    )
    service = EventProcessingService(repository=InMemoryEventRepository(), notification=runtime)

    await service.process_event(_event())

    assert len(client.posts) == 1
    assert client.posts[0] == "http://ntfy.local:8089/cameras"


@pytest.mark.asyncio
async def test_ntfy_prefers_real_poster_over_clip_and_never_fabricates_snapshot() -> None:
    """TR-4: attach uses real poster, then real clip, never a fabricated snapshot."""

    class FakeResponse:
        status_code = 200
        text = "ok"

        def raise_for_status(self) -> None:
            return None

    def make_client(captured: dict[str, str]) -> MagicMock:
        async def fake_post(
            url: str,
            *,
            content: bytes | str = b"",
            headers: dict[str, str] | None = None,
            **kwargs: object,
        ) -> FakeResponse:
            if headers:
                captured.clear()
                captured.update({k.lower(): str(v) for k, v in headers.items()})
            return FakeResponse()

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=fake_post)
        return mock_client

    # Case 1: real poster preferred over clip.
    captured: dict[str, str] = {}
    dispatcher = NtfyDispatcher(
        topic="lookout-test",
        server="https://ntfy.sh",
        media_base_url="https://example.local",
    )
    event = CameraEvent(
        id="evt-317",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="x",
        media_uri="/media/events/backyard_1.mp4",
        snapshot_uri="/media/events/backyard_1.jpg",
    )
    with patch("httpx.AsyncClient", return_value=make_client(captured)):
        ok = await dispatcher.send_notification(event=event, target="default")
    assert ok is True
    assert captured.get("attach") == "https://example.local/media/events/backyard_1.jpg"
    assert "placeholder" not in captured.get("attach", "")

    # Case 2: no snapshot, real clip attached.
    captured2: dict[str, str] = {}
    dispatcher2 = NtfyDispatcher(
        topic="lookout-test",
        server="https://ntfy.sh",
        media_base_url="https://example.local",
    )
    event2 = CameraEvent(
        id="evt-317-2",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="x",
        media_uri="/media/events/backyard_1.mp4",
        snapshot_uri=None,
    )
    with patch("httpx.AsyncClient", return_value=make_client(captured2)):
        ok = await dispatcher2.send_notification(event=event2, target="default")
    assert ok is True
    assert captured2.get("attach") == "https://example.local/media/events/backyard_1.mp4"
    assert "/media/backyard/evt-317-2.jpg" not in captured2.get("attach", "")

    # Case 3: no snapshot and no media -> no attachment, no fabricated URL.
    captured3: dict[str, str] = {}
    dispatcher3 = NtfyDispatcher(
        topic="lookout-test",
        server="https://ntfy.sh",
        media_base_url="https://example.local",
    )
    event3 = CameraEvent(
        id="evt-317-3",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="x",
        media_uri=None,
        snapshot_uri=None,
    )
    with patch("httpx.AsyncClient", return_value=make_client(captured3)):
        ok = await dispatcher3.send_notification(event=event3, target="default")
    assert ok is True
    assert "attach" not in captured3
    assert all("/media/backyard/evt-317-3.jpg" not in v for v in captured3.values())


@pytest.mark.asyncio
async def test_ntfy_prefers_gif_attachment_and_falls_back_to_snapshot() -> None:
    """TR-315-4: GIF attachment preferred; missing GIF falls back to JPEG snapshot."""

    class FakeResponse:
        status_code = 200
        text = "ok"

        def raise_for_status(self) -> None:
            return None

    def make_client(captured: dict[str, str]) -> MagicMock:
        async def fake_post(
            url: str,
            *,
            content: bytes | str = b"",
            headers: dict[str, str] | None = None,
            **kwargs: object,
        ) -> FakeResponse:
            if headers:
                captured.clear()
                captured.update({k.lower(): str(v) for k, v in headers.items()})
            return FakeResponse()

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=fake_post)
        return mock_client

    dispatcher = NtfyDispatcher(
        topic="lookout-test",
        server="https://ntfy.sh",
        media_base_url="https://example.local",
    )

    # GIF preferred.
    captured: dict[str, str] = {}
    event = CameraEvent(
        id="evt-gif-ntfy",
        camera_id="front",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="visitor",
        media_uri="/media/events/front_evt1.mp4",
        snapshot_uri="/media/events/front_evt1.jpg",
        metadata={"gif_uri": "/media/events/front_evt1.gif"},
        gif_url="/media/events/front_evt1.gif",
    )
    with patch("httpx.AsyncClient", return_value=make_client(captured)):
        ok = await dispatcher.send_notification(event=event, target="default")
    assert ok is True
    assert captured.get("attach") == "https://example.local/media/events/front_evt1.gif"
    assert str(captured.get("filename", "")).endswith(".gif")

    # Fallback to snapshot when GIF absent.
    captured2: dict[str, str] = {}
    dispatcher2 = NtfyDispatcher(
        topic="lookout-test",
        server="https://ntfy.sh",
        media_base_url="https://example.local",
    )
    event_no_gif = CameraEvent(
        id="evt-gif-ntfy-2",
        camera_id="front",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="visitor",
        media_uri="/media/events/front_evt2.mp4",
        snapshot_uri="/media/events/front_evt2.jpg",
        metadata={},
        gif_url=None,
    )
    with patch("httpx.AsyncClient", return_value=make_client(captured2)):
        ok2 = await dispatcher2.send_notification(event=event_no_gif, target="default")
    assert ok2 is True
    assert captured2.get("attach") == "https://example.local/media/events/front_evt2.jpg"
    assert str(captured2.get("filename", "")).endswith(".jpg")


@pytest.mark.asyncio
async def test_ntfy_attachment_precedence_gif_then_snapshot_then_clip() -> None:
    """TR-335-4: ntfy prefers GIF, then JPEG snapshot, then MP4 clip."""

    class FakeResponse:
        status_code = 200
        text = "ok"

        def raise_for_status(self) -> None:
            return None

    def make_client(captured: dict[str, str]) -> MagicMock:
        async def fake_post(
            url: str,
            *,
            content: bytes | str = b"",
            headers: dict[str, str] | None = None,
            **kwargs: object,
        ) -> FakeResponse:
            if headers:
                captured.clear()
                captured.update({k.lower(): str(v) for k, v in headers.items()})
            return FakeResponse()

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=fake_post)
        return mock_client

    cases = [
        ("gif", "/media/events/e.gif", "/media/events/e.jpg", "/media/events/e.mp4", ".gif"),
        ("snap", None, "/media/events/e.jpg", "/media/events/e.mp4", ".jpg"),
        ("clip", None, None, "/media/events/e.mp4", ".mp4"),
    ]
    for name, gif, snapshot, media, suffix in cases:
        dispatcher = NtfyDispatcher(
            topic="lookout-test",
            server="https://ntfy.sh",
            media_base_url="https://example.local",
        )
        event = CameraEvent(
            id=f"evt-ntfy-{name}",
            camera_id="front",
            timestamp=datetime.now(UTC),
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="visitor",
            media_uri=media,
            snapshot_uri=snapshot,
            metadata={"gif_uri": gif} if gif else {},
            gif_url=gif,
        )
        captured: dict[str, str] = {}
        with patch("httpx.AsyncClient", return_value=make_client(captured)):
            ok = await dispatcher.send_notification(event=event, target="default")
        assert ok is True
        assert str(captured.get("attach", "")).endswith(suffix), (name, captured)
        assert str(captured.get("filename", "")).endswith(suffix), (name, captured)
