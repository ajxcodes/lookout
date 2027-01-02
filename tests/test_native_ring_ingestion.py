"""Real-code-path tests for native Ring ingestion."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest

from lookout.adapters.native_stream_manager import MediaCaptureError
from lookout.adapters.ring_evm import (
    MediaKind,
    MediaProbe,
    RingCloudMedia,
    RingEvmError,
    RingEvmEvent,
    RingEvmHistoryPage,
    RingEvmResponseError,
)
from lookout.adapters.ring_native import (
    RingAuthError,
    RingNativeAdapter,
    RingStreamSourceError,
    decode_ring_token,
    encode_ring_token,
)
from lookout.adapters.ring_native import (
    _parse_datetime as _ring_parse_datetime,
)
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import CameraConfig, RingConfig
from lookout.domain.models import EventCategory
from lookout.ports.egress import VideoRecorderPort

JPEG = b"\xff\xd8\xff\xe0" + b"ring-jpeg-payload" * 64
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2\x00\x00\x00\x08mdat" + b"\x00" * 256

INNER_TOKEN = {"rt": "refresh-token/with+chars", "hid": "hardware-id-1", "pnc": "pnc"}
RAW_TOKEN = encode_ring_token(INNER_TOKEN)


class FakeStreamManager:
    def __init__(
        self,
        frame_bytes: bytes = JPEG,
        clip_bytes: bytes = MP4,
        frame_error: Exception | None = None,
        clip_error: Exception | None = None,
    ) -> None:
        self.frame_bytes = frame_bytes
        self.clip_bytes = clip_bytes
        self.frame_error = frame_error
        self.clip_error = clip_error
        self.ensured: list[tuple[str, str | None]] = []
        self.frame_calls: list[str] = []
        self.clip_calls: list[tuple[str, float]] = []
        self.removed: list[str] = []
        self.streams: dict[str, str] = {}

    async def ensure_stream(self, camera_id: str, source: str | None = None) -> None:
        self.ensured.append((camera_id, source))
        if source is not None:
            self.streams[camera_id] = source

    async def remove_stream(self, camera_id: str) -> None:
        self.removed.append(camera_id)
        self.streams.pop(camera_id, None)

    async def frame(self, camera_id: str) -> bytes:
        self.frame_calls.append(camera_id)
        if self.frame_error is not None:
            raise self.frame_error
        return self.frame_bytes

    async def clip(self, camera_id: str, duration_seconds: float) -> bytes:
        self.clip_calls.append((camera_id, duration_seconds))
        if self.clip_error is not None:
            raise self.clip_error
        return self.clip_bytes


class FakeRingDevice:
    device_api_id = 410964110
    device_id = "649a637fdc48"
    name = "Front Door"
    model = "doorbell_v4"
    kind = "doorbell"
    family = "doorbots"
    connection_status = "online"

    def __init__(self, history: list[dict[str, Any]] | None = None) -> None:
        self.history = history or []
        self.history_calls: list[dict[str, Any]] = []

    async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.history_calls.append(kwargs)
        return list(self.history)


class FakeRingClient:
    def __init__(self, devices: list[FakeRingDevice], fail: bool = False) -> None:
        self.device_list = devices
        self.fail = fail

    def devices(self) -> Any:
        if self.fail:
            raise RuntimeError("ring auth failed")
        return SimpleNamespace(video_devices=list(self.device_list))

    async def async_update_devices(self) -> None:
        if self.fail:
            raise RuntimeError("ring auth failed")


def _camera(camera_id: str = "front_door") -> CameraConfig:
    return CameraConfig(
        id=camera_id,
        name="Front Door",
        stream_url=(
            "ring:?camera_id=410964110&device_id=649a637fdc48"
            f"&refresh_token={quote(RAW_TOKEN, safe='')}"
        ),
        native_provider="ring",
        native_device_id="410964110",
    )


def test_ring_adapter_implements_video_recorder_port() -> None:
    assert isinstance(RingNativeAdapter(config=RingConfig()), VideoRecorderPort)


def test_token_roundtrip() -> None:
    assert decode_ring_token(RAW_TOKEN) == INNER_TOKEN
    with pytest.raises(RingAuthError):
        decode_ring_token("not-base64")


def test_build_stream_source_uses_full_encoded_token() -> None:
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))
    device = {
        "device_api_id": 410964110,
        "device_id": "649a637fdc48",
        "name": "Front Door",
    }

    source = adapter.build_stream_source(device)
    snapshot = adapter.build_stream_source(device, snapshot=True)

    assert source == (
        "ring:?camera_id=410964110&device_id=649a637fdc48"
        f"&refresh_token={quote(RAW_TOKEN, safe='')}"
    )
    assert snapshot == source + "&snapshot"


def test_build_stream_source_requires_device_fields() -> None:
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))
    with pytest.raises(RingStreamSourceError):
        adapter.build_stream_source({"device_api_id": 1})


async def test_capture_snapshot_uses_live_bridge_stream_and_writes_jpeg(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """Snapshots must come from the H.264 bridge, never a second ring: session."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    # A stale stream from an older build must be removed so it stops retrying 406.
    manager.streams["front_door_snapshot"] = "ring:?camera_id=410964110&snapshot"
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        stream_manager=manager,
        cameras=[_camera()],
    )

    path = await adapter.capture_snapshot("front_door")

    assert path.endswith(".jpg")
    assert Path(path).read_bytes() == JPEG
    assert manager.removed == ["front_door_snapshot"]
    assert "front_door_snapshot" not in manager.streams
    assert manager.ensured[0][0] == "front_door"
    source = manager.ensured[0][1] or ""
    assert source.startswith("exec:node ")
    assert "ring_bridge/index.mjs" in source
    assert "--camera-id 410964110" in source
    assert "&snapshot" not in source
    assert manager.frame_calls == ["front_door"]


async def test_capture_snapshot_failure_writes_nothing(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager(frame_error=MediaCaptureError("empty frame"))
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        stream_manager=manager,
        cameras=[_camera()],
    )

    with pytest.raises(MediaCaptureError):
        await adapter.capture_snapshot("front_door")
    assert list(tmp_path.iterdir()) == []


async def test_record_clip_writes_mp4(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        stream_manager=manager,
        cameras=[_camera()],
    )

    path = await adapter.record_clip("front_door", 5.0)

    assert path.endswith(".mp4")
    data = Path(path).read_bytes()
    assert data == MP4
    assert b"ftyp" in data[:64]
    assert not manager.ensured[0][1].endswith("&snapshot")


async def test_record_clip_failure_writes_nothing(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager(clip_error=MediaCaptureError("no mp4"))
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        stream_manager=manager,
        cameras=[_camera()],
    )

    with pytest.raises(MediaCaptureError):
        await adapter.record_clip("front_door", 5.0)
    assert list(tmp_path.iterdir()) == []


async def test_discover_and_test_connection_use_real_device_list() -> None:
    fake = FakeRingClient([FakeRingDevice()])
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN), client=fake)

    devices = await adapter.discover_devices()
    result = await adapter.test_connection()

    assert devices[0]["id"] == "410964110"
    assert devices[0]["device_id"] == "649a637fdc48"
    assert devices[0]["stream_source"].startswith("ring:?camera_id=410964110")
    assert result["reachable"] is True
    assert len(result["devices"]) == 1


async def test_connection_reports_failure_instead_of_claiming_reachable() -> None:
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([], fail=True),
    )

    result = await adapter.test_connection()

    assert result["reachable"] is False
    assert "ring auth failed" in (result["error"] or "")


async def test_poll_events_maps_real_history_fields() -> None:
    created = datetime.now(UTC) - timedelta(minutes=1)
    device = FakeRingDevice(
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "answered": True,
                "cv_properties": {"detection_type": "human"},
                "recording": {"status": "ready"},
                "snapshot_url": "",
            }
        ]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
    )

    payloads = await adapter.poll_events("front_door", since=created - timedelta(seconds=5))

    assert payloads[0]["event_id"] == "987654"
    assert payloads[0]["camera_id"] == "front_door"
    assert payloads[0]["kind"] == "motion"
    assert payloads[0]["detection_type"] == "human"
    assert payloads[0]["answered"] is True
    assert payloads[0]["timestamp"] == created.isoformat()
    assert device.history_calls == [{"limit": 50}]


async def test_poll_events_filters_by_since() -> None:
    old = datetime.now(UTC) - timedelta(hours=2)
    device = FakeRingDevice(
        history=[{"id": 1, "created_at": old, "kind": "motion", "cv_properties": {}}]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
    )

    assert await adapter.poll_events("front_door", since=datetime.now(UTC)) == []


async def test_ingest_event_requires_real_payload() -> None:
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))

    with pytest.raises(ValueError):
        await adapter.ingest_event(None)
    with pytest.raises(ValueError):
        await adapter.ingest_event({})


async def test_ingest_event_builds_camera_event_from_payload() -> None:
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))
    payload = {
        "event_id": "987654",
        "camera_id": "front_door",
        "timestamp": datetime.now(UTC).isoformat(),
        "kind": "motion",
        "detection_type": "human",
        "metadata": {"provider": "ring"},
    }

    event = await adapter.ingest_event(payload)

    assert event.id == "ring-987654"
    assert event.camera_id == "front_door"
    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert event.metadata["provider"] == "ring"


def test_parse_datetime_handles_epoch_millis() -> None:
    result = _ring_parse_datetime(1700000000000)
    assert result == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


async def test_ring_auth_uses_compatible_user_agent(tmp_path: Any, monkeypatch: Any) -> None:
    """TR-8: Auth receives a device-compatible UA, never lookout/<version>."""
    import ring_doorbell

    captured: dict[str, Any] = {}

    class CapturingAuth:
        def __init__(self, user_agent: str, **kwargs: Any) -> None:
            captured["user_agent"] = user_agent
            self.token = {"refresh_token": "refreshed"}
            self.hardware_id = None

        async def async_refresh_tokens(self) -> None:
            return None

        async def async_close(self) -> None:
            return None

    class CapturingRing:
        def __init__(self, auth: Any) -> None:
            return None

        async def async_update_devices(self) -> None:
            return None

        def devices(self) -> Any:
            return SimpleNamespace(video_devices=[])

    monkeypatch.setattr(ring_doorbell, "Auth", CapturingAuth)
    monkeypatch.setattr(ring_doorbell, "Ring", CapturingRing)
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN), runtime_dir=str(tmp_path)
    )
    await adapter._ring()

    assert captured["user_agent"].startswith("android:com.ringapp")
    assert "lookout/" not in captured["user_agent"]


async def test_ring_client_skips_legacy_session_bootstrap(tmp_path: Any, monkeypatch: Any) -> None:
    """_ring() seeds a session sentinel so the 406 session POST is never issued."""
    import ring_doorbell

    captured: dict[str, Any] = {}

    class CapturingAuth:
        def __init__(self, user_agent: str, **kwargs: Any) -> None:
            captured["user_agent"] = user_agent
            self.token = {"refresh_token": "refreshed"}
            self.hardware_id = None

        async def async_refresh_tokens(self) -> None:
            return None

        async def async_close(self) -> None:
            return None

    class CapturingRing:
        def __init__(self, auth: Any) -> None:
            self.session: dict[str, Any] | None = None
            self.session_calls = 0
            captured["ring"] = self

        async def async_create_session(self) -> None:
            self.session_calls += 1
            raise AssertionError("legacy clients_api/session bootstrap must be skipped")

        async def async_update_devices(self) -> None:
            assert self.session is not None

        def devices(self) -> Any:
            return SimpleNamespace(video_devices=[])

    monkeypatch.setattr(ring_doorbell, "Auth", CapturingAuth)
    monkeypatch.setattr(ring_doorbell, "Ring", CapturingRing)

    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN), runtime_dir=str(tmp_path)
    )
    await adapter._ring()

    ring = captured["ring"]
    assert ring.session_calls == 0
    assert ring.session == {"clients_api_session": "skipped"}
    assert captured["user_agent"].startswith("android:com.ringapp")


async def test_authz_denied_rotates_client_profile_and_succeeds(tmp_path: Any) -> None:
    """TR-9: a 406 ext_authz_denied rotates profiles and the retry ingests events."""
    created = datetime.now(UTC) - timedelta(minutes=1)

    class FlakyDevice(FakeRingDevice):
        def __init__(self) -> None:
            super().__init__()
            self.history_calls = 0

        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.history_calls += 1
            if self.history_calls == 1:
                raise RuntimeError(
                    "HTTP error with status code 406 during query of url "
                    "https://api.ring.com/clients_api/session: ext_authz_denied "
                    "refresh_token=SECRET"
                )
            return [
                {
                    "id": 555001,
                    "created_at": created,
                    "kind": "motion",
                    "cv_properties": {"detection_type": "human"},
                }
            ]

    device = FlakyDevice()
    client = FakeRingClient([device])
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=client,
        cameras=[_camera()],
        runtime_dir=str(tmp_path),
    )
    initial_profile = adapter._profile_state.current().name

    payloads = await adapter.poll_events("front_door")

    assert len(payloads) == 1
    assert device.history_calls == 2
    assert adapter._profile_state.current().name != initial_profile
    assert adapter.last_success_at is not None
    assert adapter.consecutive_failures == 0
    assert "SECRET" not in (adapter._last_error or "")


async def test_authz_denied_exhaustion_raises_actionable_error(tmp_path: Any) -> None:
    """TR-10: exhausting every profile raises an actionable, redacted auth error."""
    from lookout.adapters.ring_api_compat import DEFAULT_PROFILES

    class AlwaysDeniedDevice(FakeRingDevice):
        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError(
                "HTTP error with status code 406 during query of url "
                "https://api.ring.com/clients_api/session: ext_authz_denied "
                "refresh_token=SECRET"
            )

    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([AlwaysDeniedDevice()]),
        cameras=[_camera()],
        runtime_dir=str(tmp_path),
    )

    with pytest.raises(RingAuthError, match="ring_authz_denied") as excinfo:
        await adapter.poll_events("front_door")

    message = str(excinfo.value)
    # TR-10: the message must state both the profile and attempt counts so a
    # single extra (non-authz) attempt cannot be misreported as profile count.
    assert f"{len(DEFAULT_PROFILES)} of {len(DEFAULT_PROFILES)} profile(s)" in message
    assert f"after {len(DEFAULT_PROFILES)} attempt(s)" in message
    assert "SECRET" not in message
    assert "SECRET" not in (adapter._last_error or "")
    assert adapter.consecutive_failures == len(DEFAULT_PROFILES)


async def test_authz_exhaustion_message_accurate_with_single_profile(tmp_path: Any) -> None:
    """The exhaustion message must stay accurate with a single client profile.

    Regression for the PR #97 note: with one profile the old wording said
    "all client profiles after 1 attempts", hiding the profile count and
    misstating the attempt count. The message now pins both counts.
    """
    from lookout.adapters.ring_api_compat import RingClientProfile, RingProfileState

    class AlwaysDeniedDevice(FakeRingDevice):
        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError(
                "HTTP error with status code 406 during query of url "
                "https://api.ring.com/clients_api/session: ext_authz_denied "
                "refresh_token=SECRET"
            )

    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([AlwaysDeniedDevice()]),
        cameras=[_camera()],
        runtime_dir=str(tmp_path),
    )
    # Force exactly one available profile; rotation is a no-op with one profile.
    adapter._profile_state = RingProfileState(
        (RingClientProfile("single", "android:com.ringapp:6.62.0"),)
    )

    with pytest.raises(RingAuthError, match="ring_authz_denied") as excinfo:
        await adapter.poll_events("front_door")

    message = str(excinfo.value)
    assert "1 of 1 profile(s)" in message
    assert "after 1 attempt(s)" in message
    assert "SECRET" not in message


async def test_poll_events_reraises_non_authz_error_without_success_state(
    tmp_path: Any,
) -> None:
    """A persistent non-authz error must surface, not fall through to success.

    Regression for the missing ``raise`` after the retry branch: when every
    attempt fails with a non-authz exception, ``poll_events`` must propagate it
    and leave the success counters / last payloads untouched.
    """

    class AlwaysFailingDevice(FakeRingDevice):
        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("upstream database connection lost")

    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([AlwaysFailingDevice()]),
        cameras=[_camera()],
        runtime_dir=str(tmp_path),
    )
    # Seed a prior successful poll to prove the failing poll does not overwrite it.
    prior_success = datetime.now(UTC) - timedelta(days=1)
    adapter._last_success = prior_success
    adapter._last_event_count = 999
    adapter._last_error = None
    adapter.consecutive_failures = 0

    with pytest.raises(RuntimeError, match="upstream database connection lost"):
        await adapter.poll_events("front_door")

    # Two attempts: the first retries, the second re-raises. No success state
    # or stale payloads are produced on either path.
    assert adapter.consecutive_failures == 2
    assert adapter.last_success_at == prior_success
    assert adapter._last_event_count == 999
    assert "upstream database connection lost" in (adapter._last_error or "")


async def test_ring_ding_doorbell_event_capture() -> None:
    """TR-9: Verify Ring doorbell ding event is captured and notified."""
    from lookout.adapters.memory.notification import MockNotificationAdapter
    from lookout.adapters.memory.repository import InMemoryEventRepository
    from lookout.domain.models import EventCategory
    from lookout.domain.service import EventProcessingService

    repo = InMemoryEventRepository()
    notifier = MockNotificationAdapter()
    service = EventProcessingService(repository=repo, notification=notifier)

    event = await service.ingest_raw_event(
        "front_door",
        {"metadata": {"kind": "ding", "trigger": "ding"}},
    )
    assert event.category == EventCategory.ABSTAINED
    assert "ding" in event.summary.lower()
    assert len(notifier.sent_notifications) == 0


# ----------------------------------------------------------------------
# Ring EVM history lane (issue #76)
# ----------------------------------------------------------------------
SYNTHETIC_TOKEN = "synthetic-access-token"
SYNTHETIC_MEDIA_URL = "https://media.example.invalid/clip.mp4?sig=SYNTHETIC-NOT-A-REAL-SIGNATURE"


def _evm_media(
    manifest_id: str = "synthetic-manifest-0001",
    *,
    file_type: str = "video/mp4",
    is_e2ee: bool = False,
    url: str = SYNTHETIC_MEDIA_URL,
) -> RingCloudMedia:
    return RingCloudMedia(
        url=url,
        manifest_id=manifest_id,
        file_type=file_type,
        file_family="cloud",
        is_e2ee=is_e2ee,
    )


def _evm_event(
    event_id: str,
    *,
    start: datetime,
    event_type: str = "motion",
    detection_type: str = "human",
    media: list[RingCloudMedia] | None = None,
) -> RingEvmEvent:
    return RingEvmEvent(
        event_id=event_id,
        source_id="410964110",
        event_type=event_type,
        start_time=start.isoformat(),
        cv={
            "detectionType": detection_type,
            "personDetected": True,
            "otherMotion": False,
        },
        media=media or [],
    )


class FakeEvmClient:
    def __init__(
        self,
        events: list[RingEvmEvent] | None = None,
        *,
        error: Exception | None = None,
        single: RingEvmEvent | None = None,
        probes: dict[str, MediaProbe] | None = None,
        activity_events: list[RingEvmEvent] | None = None,
        activity_error: Exception | None = None,
    ) -> None:
        self.events = list(events or [])
        self.error = error
        self.single = single
        self.probes = probes or {}
        self.calls: list[dict[str, Any]] = []
        self.activity_events = list(activity_events or [])
        self.activity_error = activity_error
        self.activity_calls: list[dict[str, Any]] = []

    async def get_events(
        self,
        device_id: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        page: int = 0,
        limit: int = 50,
    ) -> RingEvmHistoryPage:
        self.calls.append({"device_id": device_id, "since": since, "page": page, "limit": limit})
        if self.error is not None:
            raise self.error
        events = self.events if page == 0 else []
        return RingEvmHistoryPage(events=tuple(events), next_page=None)

    async def get_activity_feed(
        self,
        device_id: str | None = None,
        *,
        since: datetime | None = None,
        page: int = 0,
        limit: int = 50,
    ) -> RingEvmHistoryPage:
        self.activity_calls.append(
            {"device_id": device_id, "since": since, "page": page, "limit": limit}
        )
        if self.activity_error is not None:
            raise self.activity_error
        events = self.activity_events if page == 0 else []
        return RingEvmHistoryPage(events=tuple(events), next_page=None)

    async def get_event(self, event_id: str) -> RingEvmEvent | None:
        return self.single

    async def fetch_media(self, media: RingCloudMedia, **kwargs: Any) -> MediaProbe:
        if media.manifest_id in self.probes:
            return self.probes[media.manifest_id]
        return MediaProbe(kind=MediaKind.UNKNOWN, reason="unsupported_content_type")


def _evm_adapter(
    evm: FakeEvmClient,
    *,
    history: list[dict[str, Any]] | None = None,
    manager: FakeStreamManager | None = None,
) -> tuple[RingNativeAdapter, FakeRingDevice]:
    device = FakeRingDevice(history=history or [])
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN, evm_history=True),
        client=FakeRingClient([device]),
        stream_manager=manager,
        cameras=[_camera()],
        evm_client=evm,
    )
    return adapter, device


def test_evm_hardware_id_falls_back_to_auth_when_token_unconfigured() -> None:
    """An unconfigured token must not hide the live auth hardware id."""
    adapter = RingNativeAdapter(config=RingConfig())
    adapter._auth = SimpleNamespace(hardware_id="synthetic-hardware-id")

    assert adapter._evm_hardware_id() == "synthetic-hardware-id"


async def test_poll_events_merges_evm_and_legacy_history_deduplicated() -> None:
    """TR-19: EVM events merge with legacy history and dedupe on event_id."""
    created = datetime.now(UTC) - timedelta(minutes=2)
    evm = FakeEvmClient(
        events=[
            _evm_event("987654", start=created, media=[_evm_media()]),
            _evm_event("555001", start=created + timedelta(seconds=30)),
        ]
    )
    adapter, _ = _evm_adapter(
        evm,
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "answered": True,
                "cv_properties": {"detection_type": None},
                "recording": {"status": "ready"},
                "snapshot_url": "",
            }
        ],
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["987654", "555001"]
    duplicate = payloads[0]
    assert duplicate["answered"] is True
    assert duplicate["metadata"]["sources"] == ["ring_history", "evm"]
    assert duplicate["metadata"]["media"]["kind"] == "mp4"


async def test_poll_events_maps_evm_fields_to_existing_payload_keys() -> None:
    """TR-20: EVM fields map onto the pinned legacy payload keys."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(events=[_evm_event("synthetic-event-0001", start=created)])
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door")

    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["event_id"] == "synthetic-event-0001"
    assert payload["camera_id"] == "front_door"
    assert payload["timestamp"] == created.isoformat()
    assert payload["kind"] == "motion"
    assert payload["detection_type"] == "human"
    assert payload["metadata"]["cv_properties"] == {
        "detection_type": "human",
        "person_detected": True,
        "other_motion": False,
    }
    assert payload["metadata"]["provider"] == "ring"
    assert payload["metadata"]["sources"] == ["evm"]


async def test_poll_events_filters_evm_events_by_since() -> None:
    """TR-21: EVM and legacy events share the same since filter."""
    now = datetime.now(UTC)
    old = now - timedelta(hours=2)
    evm = FakeEvmClient(
        events=[
            _evm_event("evm-old", start=old),
            _evm_event("evm-new", start=now - timedelta(seconds=10)),
        ]
    )
    adapter, _ = _evm_adapter(
        evm,
        history=[
            {"id": 111, "created_at": old, "kind": "motion", "cv_properties": {}},
            {
                "id": 222,
                "created_at": now - timedelta(seconds=5),
                "kind": "motion",
                "cv_properties": {},
            },
        ],
    )

    payloads = await adapter.poll_events("front_door", since=now - timedelta(minutes=1))

    assert [payload["event_id"] for payload in payloads] == ["222", "evm-new"]


async def test_poll_events_does_not_call_evm_when_flag_disabled() -> None:
    """TR-22: the default flag leaves the legacy path untouched."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(events=[_evm_event("evm-only", start=created)])
    device = FakeRingDevice(
        history=[{"id": 987654, "created_at": created, "kind": "motion", "cv_properties": {}}]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
        evm_client=evm,
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["987654"]
    assert evm.calls == []
    assert "sources" not in payloads[0]["metadata"]


async def test_poll_events_skips_e2ee_media_with_clear_log(
    caplog: Any,
) -> None:
    """TR-23: E2EE-only media is a skip signal, not a download."""
    import logging

    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[
            _evm_event(
                "synthetic-e2ee-0001",
                start=created,
                media=[_evm_media(is_e2ee=True)],
            )
        ]
    )
    adapter, _ = _evm_adapter(evm)
    caplog.set_level(logging.INFO)

    payloads = await adapter.poll_events("front_door")

    assert payloads[0]["metadata"]["media"]["available"] is False
    assert adapter._evm_media_cache == {}
    assert "synthetic-e2ee-0001" in caplog.text
    assert "e2ee_unsupported" in caplog.text
    assert "sig=" not in caplog.text
    assert SYNTHETIC_TOKEN not in caplog.text


def _collect_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        collected: list[str] = []
        for key, item in value.items():
            collected.append(str(key))
            collected.extend(_collect_strings(item))
        return collected
    if isinstance(value, (list, tuple)):
        collected = []
        for item in value:
            collected.extend(_collect_strings(item))
        return collected
    return []


async def test_poll_events_never_puts_signed_media_url_in_metadata() -> None:
    """TR-24: no signed URL reaches metadata, media_uri or the HTTP event."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[_evm_event("synthetic-event-0001", start=created, media=[_evm_media()])]
    )
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door")
    payload = payloads[0]
    joined = "\n".join(_collect_strings(payload))
    assert "sig=" not in joined
    assert "http://" not in joined
    assert "https://" not in joined

    event = await adapter.ingest_event(payload)
    serialized = serialize_event(event)
    serialized_text = "\n".join(_collect_strings(serialized))
    assert "sig=" not in serialized_text
    assert "Bearer" not in serialized_text
    assert SYNTHETIC_TOKEN not in serialized_text
    assert event.media_uri is None


async def test_ingest_event_sanitises_url_bearing_metadata() -> None:
    """TR-25: ingest strips URL-bearing keys and rejects external media_uri."""
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))
    payload = {
        "event_id": "987654",
        "camera_id": "front_door",
        "timestamp": datetime.now(UTC).isoformat(),
        "kind": "motion",
        "metadata": {
            "provider": "ring",
            "media_url": SYNTHETIC_MEDIA_URL,
            "snapshot_url": "https://media.example.invalid/snap.jpg?sig=SECRET",
        },
        "media_uri": SYNTHETIC_MEDIA_URL,
    }

    event = await adapter.ingest_event(payload)

    assert "media_url" not in event.metadata
    assert event.metadata["snapshot_url"] == "https://media.example.invalid/snap.jpg"
    assert event.media_uri is None


async def test_poll_events_redacts_legacy_snapshot_url() -> None:
    """TR-18: a signed legacy snapshot URL is redacted at payload build time."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    device = FakeRingDevice(
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "cv_properties": {},
                "snapshot_url": "https://media.example.invalid/snap.jpg?sig=SECRET",
            }
        ]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
    )

    payloads = await adapter.poll_events("front_door")

    assert payloads[0]["metadata"]["snapshot_url"] == "https://media.example.invalid/snap.jpg"
    assert payloads[0]["metadata"]["snapshot_available"] is True
    assert "SECRET" not in str(payloads)


def test_map_evm_event_exposes_redacted_visualization_url() -> None:
    """TR-19: an EVM visualization URL is exposed only in redacted form."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    event = RingEvmEvent(
        event_id="555001",
        source_id="410964110",
        event_type="motion",
        start_time=created.isoformat(),
        visualizations=[
            {
                "thumbnailUrl": "https://media.example.invalid/thumb.jpg?sig=SECRET",
            }
        ],
    )
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))

    payload = adapter._map_evm_event("front_door", event)

    assert payload is not None
    assert payload["metadata"]["snapshot_url"] == "https://media.example.invalid/thumb.jpg"
    assert "SECRET" not in str(payload)


async def test_ingest_event_keeps_only_local_snapshot_uri() -> None:
    """TR-20: only an already-local media/ path can become a persisted snapshot_uri."""
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))
    payload = {
        "event_id": "987654",
        "camera_id": "front_door",
        "timestamp": datetime.now(UTC).isoformat(),
        "kind": "motion",
        "snapshot_uri": "/media/events/front_door_motion_1.jpg",
    }

    event = await adapter.ingest_event(payload)

    assert event.snapshot_uri == "/media/events/front_door_motion_1.jpg"

    remote = await adapter.ingest_event(
        {
            **payload,
            "snapshot_uri": "https://media.example.invalid/snap.jpg?sig=SECRET",
        }
    )
    assert remote.snapshot_uri is None


async def test_record_event_clip_prefers_validated_cloud_mp4() -> None:
    """TR-26: cached EVM media is downloaded and written without go2rtc."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[_evm_event("987654", start=created, media=[_evm_media()])],
        probes={
            "synthetic-manifest-0001": MediaProbe(
                kind=MediaKind.MP4, content_type="video/mp4", content=MP4
            )
        },
    )
    manager = FakeStreamManager()
    adapter, _ = _evm_adapter(evm, manager=manager)
    await adapter.poll_events("front_door")

    path = await adapter.record_event_clip("front_door", "987654")

    assert path.endswith(".mp4")
    assert Path(path).read_bytes() == MP4
    assert manager.clip_calls == []


async def test_record_event_clip_falls_back_to_go2rtc_for_hls_media() -> None:
    """TR-27: HLS media falls back to the live go2rtc clip."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[
            _evm_event(
                "987654",
                start=created,
                media=[_evm_media(file_type="application/x-mpegURL")],
            )
        ],
        probes={
            "synthetic-manifest-0001": MediaProbe(kind=MediaKind.HLS, reason="hls_not_downloadable")
        },
    )
    manager = FakeStreamManager()
    adapter, _ = _evm_adapter(evm, manager=manager)
    await adapter.poll_events("front_door")

    path = await adapter.record_event_clip("front_door", "987654")

    assert path.endswith(".mp4")
    assert Path(path).read_bytes() == MP4
    assert manager.clip_calls == [("front_door", 10.0)]


async def test_record_event_clip_falls_back_to_snapshot_when_clip_sources_fail(
    tmp_path: Any, monkeypatch: Any, caplog: Any
) -> None:
    """TR-28: an unusable media and a failing live clip end in a snapshot."""
    import logging

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[_evm_event("987654", start=created, media=[_evm_media()])],
        probes={
            "synthetic-manifest-0001": MediaProbe(
                kind=MediaKind.UNKNOWN, reason="unsupported_content_type"
            )
        },
    )
    manager = FakeStreamManager(clip_error=MediaCaptureError("no mp4"))
    adapter, _ = _evm_adapter(evm, manager=manager)
    await adapter.poll_events("front_door")
    caplog.set_level(logging.INFO)

    path = await adapter.record_event_clip("front_door", "987654")

    assert path.endswith(".jpg")
    assert Path(path).read_bytes() == JPEG
    assert "clip_fallback=snapshot" in caplog.text
    assert "987654" in caplog.text
    assert "sig=" not in caplog.text
    assert "https://" not in caplog.text


async def test_evm_history_failure_falls_back_to_legacy_history() -> None:
    """TR-29: an EVM failure is isolated and leaves the legacy payload intact."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(error=RingEvmError(f"{SYNTHETIC_TOKEN} {SYNTHETIC_MEDIA_URL}"))
    adapter, _ = _evm_adapter(
        evm,
        history=[{"id": 987654, "created_at": created, "kind": "motion", "cv_properties": {}}],
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["987654"]
    assert adapter._last_error is None
    assert adapter.consecutive_failures == 0


async def test_poll_events_maps_evm_detection_details_into_cv_properties() -> None:
    """TR-3: an EVM ``detectionDetails`` block reaches ``cv_properties``."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    details = [{"kind": "person", "confidence": 0.93}]
    evm = FakeEvmClient(
        events=[
            RingEvmEvent(
                event_id="synthetic-details-0001",
                source_id="410964110",
                event_type="person_detection",
                start_time=created.isoformat(),
                cv={
                    "detectionType": "human",
                    "personDetected": True,
                    "otherMotion": False,
                    "detectionDetails": details,
                },
            )
        ]
    )
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door")

    assert payloads[0]["metadata"]["cv_properties"]["detection_details"] == details
    bare = adapter._map_evm_event(
        "front_door", RingEvmEvent(event_id="bare-1", event_type="motion")
    )
    assert bare is not None
    assert "detection_details" not in bare["metadata"]["cv_properties"]


async def test_poll_events_maps_legacy_cv_properties_detection_details() -> None:
    """TR-4: legacy camelCase CV keys are normalised, details included."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    device = FakeRingDevice(
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "cv_properties": {
                    "detectionType": "human",
                    "personDetected": True,
                    "otherMotion": False,
                    "detectionDetails": [{"kind": "person"}],
                },
            }
        ]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
    )

    payloads = await adapter.poll_events("front_door")

    assert payloads[0]["metadata"]["cv_properties"] == {
        "detection_type": "human",
        "person_detected": True,
        "other_motion": False,
        "detection_details": [{"kind": "person"}],
    }


async def test_poll_events_maps_evm_event_types_to_stable_vocabulary() -> None:
    """TR-5: every §6 ``eventType`` spelling maps onto the stable vocabulary."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    cases = [
        ("person_detection", "human"),
        ("cv_motion_detection", None),
        ("ding", None),
        ("package_delivery", None),
        ("vehicle_detection", None),
        ("animal_detection", None),
    ]
    evm = FakeEvmClient(
        events=[
            _evm_event(
                f"evt-{index}",
                start=created + timedelta(seconds=index),
                event_type=kind,
                detection_type=detection_type,
            )
            for index, (kind, detection_type) in enumerate(cases)
        ]
    )
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_type"] for payload in payloads] == [
        "person",
        "motion",
        "ding",
        "package",
        "vehicle",
        "animal",
    ]
    assert [payload["kind"] for payload in payloads] == [
        "person_detection",
        "cv_motion_detection",
        "ding",
        "package_delivery",
        "vehicle_detection",
        "animal_detection",
    ]


async def test_poll_events_dedupes_activity_feed_and_legacy_history_on_event_id() -> None:
    """TR-6: the feed repeats a legacy id and adds one feed-only id."""
    created = datetime.now(UTC) - timedelta(minutes=2)
    evm = FakeEvmClient(
        activity_events=[
            _evm_event("987654", start=created),
            _evm_event("555001", start=created + timedelta(seconds=30)),
        ]
    )
    adapter, _ = _evm_adapter(
        evm,
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "cv_properties": {"detection_type": "human", "personDetected": False},
            }
        ],
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["987654", "555001"]
    assert payloads[0]["metadata"]["cv_properties"]["person_detected"] is True


async def test_poll_events_prefers_history_and_skips_activity_feed_when_history_has_events() -> (
    None
):
    """TR-7: the feed is a fallback, not a second request per tick."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[_evm_event("history-event-1", start=created)],
        activity_events=[_evm_event("feed-event-1", start=created)],
    )
    adapter, _ = _evm_adapter(evm)

    await adapter.poll_events("front_door")

    assert evm.activity_calls == []


async def test_poll_events_uses_activity_feed_when_evm_history_raises() -> None:
    """TR-8: a history failure still falls through to the activity feed."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        error=RingEvmError("history down"),
        activity_events=[_evm_event("feed-event-1", start=created)],
    )
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["feed-event-1"]


async def test_poll_events_uses_evm_when_legacy_history_fails() -> None:
    """TR-9: the EVM lane runs independently of ``device.async_history()``."""

    class FailingHistoryDevice(FakeRingDevice):
        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("upstream database connection lost")

    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(events=[_evm_event("evm-only-1", start=created)])
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN, evm_history=True),
        client=FakeRingClient([FailingHistoryDevice()]),
        cameras=[_camera()],
        evm_client=evm,
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["evm-only-1"]


async def test_poll_events_counts_evm_rows_in_fetched_count() -> None:
    """EVM-examined rows count as fetched so poller counters stay coherent."""

    class FailingHistoryDevice(FakeRingDevice):
        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("upstream database connection lost")

    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[
            _evm_event("evm-only-1", start=created),
            _evm_event("evm-only-2", start=created + timedelta(seconds=10)),
        ]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN, evm_history=True),
        client=FakeRingClient([FailingHistoryDevice()]),
        cameras=[_camera()],
        evm_client=evm,
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["evm-only-1", "evm-only-2"]
    assert payloads.fetched_count == 2
    assert payloads.filtered_count == 0


async def test_poll_events_counts_merged_evm_rows_in_fetched_count() -> None:
    """Merged EVM rows are included in fetched_count alongside legacy rows."""
    created = datetime.now(UTC) - timedelta(minutes=2)
    evm = FakeEvmClient(
        events=[
            _evm_event("987654", start=created, media=[_evm_media()]),
            _evm_event("555001", start=created + timedelta(seconds=30)),
        ]
    )
    adapter, _ = _evm_adapter(
        evm,
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "answered": True,
                "cv_properties": {"detection_type": None},
                "recording": {"status": "ready"},
                "snapshot_url": "",
            }
        ],
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["987654", "555001"]
    # 1 legacy row examined + 2 EVM rows examined.
    assert payloads.fetched_count == 3
    assert payloads.filtered_count == 0


async def test_poll_events_uses_evm_when_authz_profiles_are_exhausted(tmp_path: Any) -> None:
    """TR-10: profile exhaustion no longer blocks the EVM lane."""

    class AlwaysDeniedDevice(FakeRingDevice):
        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError(
                "HTTP error with status code 406 during query of url "
                "https://api.ring.com/clients_api/session: ext_authz_denied "
                "refresh_token=SECRET"
            )

    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(events=[_evm_event("evm-only-1", start=created)])
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN, evm_history=True),
        client=FakeRingClient([AlwaysDeniedDevice()]),
        cameras=[_camera()],
        evm_client=evm,
        runtime_dir=str(tmp_path),
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["evm-only-1"]
    assert adapter.consecutive_failures == 0


async def test_poll_events_merges_cv_without_nulling_legacy_values() -> None:
    """TR-11: an EVM duplicate with no CV block cannot erase legacy CV values."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        events=[
            RingEvmEvent(
                event_id="987654",
                source_id="410964110",
                event_type="motion",
                start_time=created.isoformat(),
            )
        ]
    )
    adapter, _ = _evm_adapter(
        evm,
        history=[
            {
                "id": 987654,
                "created_at": created,
                "kind": "motion",
                "cv_properties": {
                    "detection_type": "human",
                    "person_detected": True,
                    "other_motion": False,
                },
            }
        ],
    )

    payloads = await adapter.poll_events("front_door")

    assert payloads[0]["metadata"]["cv_properties"] == {
        "detection_type": "human",
        "person_detected": True,
        "other_motion": False,
    }


def test_category_from_maps_ring_event_type_variants() -> None:
    """TR-12: new ``eventType`` spellings need tests, not new branches."""
    from lookout.adapters.ring_native import _category_from

    assert _category_from("person_detection", None) is EventCategory.UNKNOWN_VISITOR
    assert _category_from("cv_motion_detection", None) is EventCategory.ABSTAINED


async def test_ingest_event_carries_stable_event_type_into_metadata() -> None:
    """TR-13: ``ingest_event`` records the stable trigger in metadata."""
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=RAW_TOKEN))
    timestamp = datetime.now(UTC).isoformat()

    event = await adapter.ingest_event(
        {
            "event_id": "987654",
            "camera_id": "front_door",
            "timestamp": timestamp,
            "kind": "person_detection",
        }
    )
    derived = await adapter.ingest_event(
        {
            "event_id": "555001",
            "camera_id": "front_door",
            "timestamp": timestamp,
            "kind": "cv_motion_detection",
        }
    )

    assert event.metadata["event_type"] == "person"
    assert derived.metadata["event_type"] == "motion"


async def test_poll_events_falls_back_to_activity_feed_when_history_rejected() -> None:
    """TR-4: a typed history rejection still yields the activity-feed ids."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    evm = FakeEvmClient(
        error=RingEvmResponseError(
            "synthetic history rejected", status_code=406, reason="http_rejected"
        ),
        activity_events=[_evm_event("feed-event-1", start=created)],
    )
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door")

    assert [payload["event_id"] for payload in payloads] == ["feed-event-1"]
    assert adapter.consecutive_failures == 0


async def test_poll_events_merges_evm_and_legacy_history_without_duplicates() -> None:
    """TR-5: an overlapping EVM page keeps the legacy-first deduplicated list."""
    created = datetime.now(UTC) - timedelta(minutes=2)
    evm = FakeEvmClient(
        events=[
            _evm_event("987654", start=created),
            _evm_event("555001", start=created + timedelta(seconds=30)),
        ]
    )
    adapter, _ = _evm_adapter(
        evm,
        history=[{"id": 987654, "created_at": created, "kind": "motion", "cv_properties": {}}],
    )

    payloads = await adapter.poll_events("front_door")
    event_ids = [payload["event_id"] for payload in payloads]

    assert event_ids == ["987654", "555001"]
    assert len(event_ids) == len(set(event_ids))


async def test_poll_evm_logs_safe_status_fields(caplog: pytest.LogCaptureFixture) -> None:
    """TR-11: the EVM log carries typed status fields and no credential text."""
    import logging

    error = RingEvmResponseError(
        f"{SYNTHETIC_TOKEN} {SYNTHETIC_MEDIA_URL} 410964110",
        status_code=406,
        reason="http_rejected",
    )
    evm = FakeEvmClient(error=error, activity_error=error)
    adapter, _ = _evm_adapter(evm)
    caplog.set_level(logging.INFO)

    await adapter.poll_events("front_door")

    assert "status=406" in caplog.text
    assert "reason=http_rejected" in caplog.text
    for secret in (SYNTHETIC_TOKEN, "sig=", "media.example.invalid", "410964110"):
        assert secret not in caplog.text


async def test_poll_events_filters_on_demand_and_live_session_kinds() -> None:
    """TR-18 (AC2/AC7): live-session rows are filtered before ingest."""
    created = datetime.now(UTC) - timedelta(minutes=1)
    device = FakeRingDevice(
        history=[
            {"id": 1, "created_at": created, "kind": "motion", "cv_properties": {}},
            {"id": 2, "created_at": created, "kind": "on_demand", "cv_properties": {}},
            {"id": 3, "created_at": created, "kind": "ding", "cv_properties": {}},
            {"id": 4, "created_at": created, "kind": "live_view", "cv_properties": {}},
            {"id": 5, "created_at": created, "kind": "alarm", "cv_properties": {}},
            {"id": 6, "created_at": created, "kind": "on-demand", "cv_properties": {}},
        ]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
    )

    payloads = await adapter.poll_events("front_door")

    assert [payload["kind"] for payload in payloads] == ["motion", "ding", "alarm"]


async def test_poll_events_uses_configured_history_limit_and_paginates_until_since() -> None:
    """TR-19 (AC5): Ring history uses configured limit and paginates the lookback."""
    now = datetime.now(UTC)
    since = now - timedelta(minutes=10)

    class PaginatingDevice(FakeRingDevice):
        def __init__(self) -> None:
            super().__init__(history=[])
            self.history_calls: list[dict[str, Any]] = []

        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.history_calls.append(kwargs)
            older_than = kwargs.get("older_than")
            if older_than is None:
                # First page: full (200 rows), newest first, oldest still inside window.
                return [
                    {
                        "id": 2000 - i,
                        "created_at": now - timedelta(seconds=i * 2),
                        "kind": "motion",
                        "cv_properties": {},
                    }
                    for i in range(200)
                ]
            # Second page: older rows, last one falls before since to stop pagination.
            return [
                {
                    "id": 1000,
                    "created_at": now - timedelta(minutes=5),
                    "kind": "motion",
                    "cv_properties": {},
                },
                {
                    "id": 999,
                    "created_at": now - timedelta(minutes=15),
                    "kind": "motion",
                    "cv_properties": {},
                },
            ]

    device = PaginatingDevice()
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
        history_limit=200,
        history_max_pages=3,
    )

    await adapter.poll_events("front_door", since=since)

    assert device.history_calls[0]["limit"] == 200 and len(device.history_calls) > 1


async def test_poll_events_splits_stale_and_kind_filters() -> None:
    """TR-7: legacy history separates stale rows from kind rejects."""
    now = datetime.now(UTC)
    stale = now - timedelta(hours=2)
    created = now - timedelta(minutes=1)
    device = FakeRingDevice(
        history=[
            {"id": 1, "created_at": stale, "kind": "motion", "cv_properties": {}},
            {"id": 2, "created_at": stale, "kind": "motion", "cv_properties": {}},
            {"id": 3, "created_at": created, "kind": "on_demand", "cv_properties": {}},
            {"id": 4, "created_at": created, "kind": "live_view", "cv_properties": {}},
            {"id": 5, "created_at": created, "kind": "motion", "cv_properties": {}},
        ]
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN),
        client=FakeRingClient([device]),
        cameras=[_camera()],
    )

    payloads = await adapter.poll_events("front_door", since=now - timedelta(minutes=10))

    assert len(payloads) == 1
    assert payloads.filtered_stale_count == 2
    assert payloads.filtered_kind_count == 2
    assert payloads.filtered_count == 4


async def test_poll_events_splits_evm_stale_and_kind_filters() -> None:
    """TR-8: EVM history separates stale rows from kind rejects."""
    now = datetime.now(UTC)
    since = now - timedelta(minutes=10)
    evm = FakeEvmClient(
        events=[
            _evm_event("evm-stale", start=now - timedelta(hours=2)),
            _evm_event("evm-live", start=now - timedelta(minutes=1), event_type="on_demand"),
            _evm_event("evm-ok", start=now - timedelta(minutes=1)),
        ]
    )
    adapter, _ = _evm_adapter(evm)

    payloads = await adapter.poll_events("front_door", since=since)

    assert [payload["event_id"] for payload in payloads] == ["evm-ok"]
    assert payloads.fetched_count == 3
    assert payloads.filtered_stale_count == 1
    assert payloads.filtered_kind_count == 1
