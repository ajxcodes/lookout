"""Integration tests for Server-Sent Events (SSE) live streaming."""

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel


def test_events_sse_stream_receives_broadcast() -> None:
    """TR-9: Verify SSE endpoint streams real-time broadcast events to connected client."""
    repo = InMemoryEventRepository()
    app = create_app(repository=repo)

    event = CameraEvent(
        id="event-broadcast-1",
        camera_id="front-porch",
        timestamp=datetime.now(UTC),
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Broadcast test event",
    )

    with TestClient(app) as client, client.stream("GET", "/api/events/stream") as response:
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]

        # Broadcast event while stream connection is active
        asyncio.run(app.state.broadcast_hub.broadcast_event(event))

        found = False
        for line in response.iter_lines():
            if "event-broadcast-1" in line:
                event_line = line
                assert "event-broadcast-1" in event_line
                found = True
                break

        assert found is True


def _event(event_id: str, category: EventCategory, threat: ThreatLevel) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="front-porch",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=threat,
        summary=f"{category.value} {event_id}",
    )


def _stream_payloads(app: Any, params: dict[str, str], events: list[CameraEvent]) -> list[Any]:
    """Collect camera_event payloads until an unfiltered sentinel flushes through."""
    with (
        TestClient(app) as client,
        client.stream("GET", "/api/events/stream", params=params) as response,
    ):
        assert response.status_code == 200
        for event in events:
            asyncio.run(app.state.broadcast_hub.broadcast_event(event))
        asyncio.run(app.state.broadcast_hub.broadcast(": sentinel\n\n"))

        payloads = []
        for line in response.iter_lines():
            if line.startswith("data: "):
                payloads.append(json.loads(line[len("data: ") :]))
            if "sentinel" in line:
                break
        return payloads


# TR-11
def test_hub_predicate_skips_non_matching_events() -> None:
    """TR-11: a person subscriber only receives person broadcasts."""
    from lookout.adapters.web.broadcast import SSEBroadcastHub

    async def scenario() -> None:
        hub = SSEBroadcastHub()
        queue = await hub.subscribe(lambda payload: payload["category"] == "unknown_visitor")

        await hub.broadcast_event(_event("vehicle-1", EventCategory.VEHICLE, ThreatLevel.LOW))
        assert queue.empty() is True

        person = _event("person-1", EventCategory.UNKNOWN_VISITOR, ThreatLevel.LOW)
        await hub.broadcast_event(person)
        assert queue.empty() is False
        message = queue.get_nowait()
        assert "person-1" in message

    asyncio.run(scenario())


# TR-12
def test_stream_filter_drops_non_matching_and_false_positive_events() -> None:
    """TR-12: the stream honours the active filter and hides false positives by default."""
    repo = InMemoryEventRepository()
    app = create_app(repository=repo)

    person = _event("person-stream", EventCategory.UNKNOWN_VISITOR, ThreatLevel.LOW)
    vehicle = _event("vehicle-stream", EventCategory.VEHICLE, ThreatLevel.LOW)
    false_positive = _event("fp-stream", EventCategory.FALSE_POSITIVE, ThreatLevel.INFO)

    person_payloads = _stream_payloads(app, {"filter": "person"}, [vehicle, person])
    assert [payload["id"] for payload in person_payloads] == [person.id]

    default_payloads = _stream_payloads(app, {}, [vehicle, false_positive])
    ids = [payload["id"] for payload in default_payloads]
    assert vehicle.id in ids
    assert false_positive.id not in ids


# TR-10 (issue #197)
def test_stream_camera_scope_drops_out_of_scope_events() -> None:
    """TR-10: a camera-scoped stream drops events broadcast for another camera."""
    repo = InMemoryEventRepository()
    app = create_app(repository=repo)

    office = CameraEvent(
        id="office-scope",
        camera_id="office-cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Office courier",
    )
    front_door = CameraEvent(
        id="front-door-scope",
        camera_id="front-door",
        timestamp=datetime.now(UTC),
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Front door courier",
    )

    payloads = _stream_payloads(app, {"camera_id": "office-cam"}, [office, front_door])
    assert [payload["id"] for payload in payloads] == [office.id]
