"""Real-code-path tests for native Wyze ingestion and PTZ."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from wyze_sdk.models.devices import DeviceModels

from lookout.adapters.native_stream_manager import MediaCaptureError
from lookout.adapters.wyze_native import (
    WyzeApiError,
    WyzeAuthError,
    WyzeNativeAdapter,
    WyzeStreamSourceError,
    WyzeTutkPtzAdapter,
)
from lookout.adapters.wyze_native import (
    _as_utc as _wyze_as_utc,
)
from lookout.config.schema import CameraConfig, WyzeConfig
from lookout.ports.egress import PtzControlPort, VideoRecorderPort

JPEG = b"\xff\xd8\xff\xe0" + b"wyze-jpeg-payload" * 64
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2\x00\x00\x00\x08mdat" + b"\x00" * 256

WYZE_DEVICE = {
    "id": "A1B2C3D4E5F6",
    "name": "Office Cam",
    "mac": "A1B2C3D4E5F6",
    "model": "WYZECP1_JEF",
    "ip": "192.168.1.50",
    "p2p_id": "UPE2UNBNWDFAKE01AB",
    "enr": "mnfNV14qMEFPrcnS/abc",
    "native_provider": "wyze",
}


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

    async def ensure_stream(self, camera_id: str, source: str | None = None) -> None:
        self.ensured.append((camera_id, source))

    async def frame(self, camera_id: str) -> bytes:
        if self.frame_error is not None:
            raise self.frame_error
        return self.frame_bytes

    async def clip(self, camera_id: str, duration_seconds: float) -> bytes:
        if self.clip_error is not None:
            raise self.clip_error
        return self.clip_bytes


def _camera(camera_id: str = "office_cam") -> CameraConfig:
    return CameraConfig(
        id=camera_id,
        name="Office Cam",
        stream_url=(
            "wyze://192.168.1.50?uid=UPE2UNBNWDFAKE01AB"
            "&enr=mnfNV14qMEFPrcnS%2Fabc&mac=A1B2C3D4E5F6"
            "&model=WYZECP1_JEF&subtype=hd&dtls=true"
        ),
        native_provider="wyze",
        native_device_id="A1B2C3D4E5F6",
        ptz_enabled=True,
        ptz_protocol="native-wyze",
    )


class FakePtzClient:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.response = response or {"status": "ok", "action_key": "rotary_degree"}

    async def run_action(
        self, camera_id: str, action_key: str, action_params: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append((camera_id, action_key, action_params))
        return self.response


class FakeApiResponse:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data


class FakeApiClient:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.calls: list[dict[str, Any]] = []

    def run_action(self, **kwargs: Any) -> FakeApiResponse:
        self.calls.append(kwargs)
        return FakeApiResponse(self.data)


class FakeWyzeRawClient:
    def __init__(
        self,
        cameras: list[dict[str, Any]] | None = None,
        action_data: dict[str, Any] | None = None,
        events: list[Any] | None = None,
        devices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.raw_cameras = cameras or []
        self._event_items = events or []
        self.api = FakeApiClient(action_data or {"code": "1", "msg": "SUCCESS", "data": {}})
        self.raw_devices = list(devices) if devices is not None else list(self.raw_cameras)
        self.list_devices_calls = 0
        self.list_cameras_calls = 0
        self.cameras = SimpleNamespace(
            _list_devices=self._list_devices,
            _list_cameras=self._list_cameras,
            _api_client=lambda: self.api,
        )
        self.events = SimpleNamespace(list=self._list_events)

    def _list_devices(self) -> list[dict[str, Any]]:
        self.list_devices_calls += 1
        return list(self.raw_devices)

    def _list_cameras(self) -> list[dict[str, Any]]:
        self.list_cameras_calls += 1
        return [
            device
            for device in self.raw_devices
            if device.get("product_model") in DeviceModels.CAMERA
        ]

    def _list_events(self, **kwargs: Any) -> list[Any]:
        return list(self._event_items)


def test_wyze_adapter_implements_ports() -> None:
    adapter = WyzeNativeAdapter(config=WyzeConfig())
    assert isinstance(adapter, VideoRecorderPort)
    assert isinstance(adapter, PtzControlPort)
    assert isinstance(WyzeTutkPtzAdapter(config=WyzeConfig()), PtzControlPort)


def test_build_client_uses_tokens_only(monkeypatch) -> None:
    """TR-21 (AC4): the native lane builds a token-only client."""
    captured_kwargs: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)

    import wyze_sdk

    monkeypatch.setattr(wyze_sdk, "Client", _FakeClient)
    adapter = WyzeNativeAdapter(config=WyzeConfig(auth_token="ACCESS_A", refresh_token="REFRESH_A"))
    adapter._build_client()
    assert captured_kwargs["token"] == "ACCESS_A"
    assert captured_kwargs["refresh_token"] == "REFRESH_A"
    assert "email" not in captured_kwargs
    assert "totp_key" not in captured_kwargs


def test_build_client_requires_tokens_without_interactive_login() -> None:
    """TR-27 (AC5): no token means a clear error, never an interactive login."""
    adapter = WyzeNativeAdapter(config=WyzeConfig(email="u@example.com", password="pw"))
    with pytest.raises(WyzeAuthError) as excinfo:
        adapter._build_client()
    assert "auth_token" in str(excinfo.value)


def test_build_stream_source_uses_validated_wyze_url() -> None:
    adapter = WyzeNativeAdapter(config=WyzeConfig())
    source = adapter.build_stream_source(
        {
            "ip": "192.168.1.50",
            "p2p_id": "UPE2UNBNWDFAKE01AB",
            "enr": "mnfNV14qMEFPrcnS/abc",
            "mac": "A1B2C3D4E5F6",
            "model": "WYZECP1_JEF",
        }
    )
    assert source == (
        "wyze://192.168.1.50"
        f"?uid={quote('UPE2UNBNWDFAKE01AB', safe='')}"
        f"&enr={quote('mnfNV14qMEFPrcnS/abc', safe='')}"
        "&mac=A1B2C3D4E5F6&model=WYZECP1_JEF&subtype=hd&dtls=true"
    )
    assert source.startswith("wyze://192.168.1.50?uid=")
    assert "enr=mnfNV14qMEFPrcnS%2Fabc" in source


def test_build_stream_source_requires_identity_fields() -> None:
    adapter = WyzeNativeAdapter(config=WyzeConfig())
    with pytest.raises(WyzeStreamSourceError):
        adapter.build_stream_source({"ip": "192.168.1.50", "mac": "A1B2C3D4E5F6"})


def test_build_stream_source_reads_nested_device_params() -> None:
    adapter = WyzeNativeAdapter(config=WyzeConfig())
    source = adapter.build_stream_source(
        {
            "mac": "A1B2C3D4E5F6",
            "product_model": "WYZECP1_JEF",
            "enr": "mnfNV14qMEFPrcnS/abc",
            "device_params": {"ip": "192.168.1.50", "p2p_id": "UPE2UNBNWDFAKE01AB"},
        }
    )

    assert source.startswith("wyze://192.168.1.50?uid=UPE2UNBNWDFAKE01AB")
    assert "enr=mnfNV14qMEFPrcnS%2Fabc" in source


def test_source_resolution_subtype_override_rewrites_configured_url() -> None:
    """A requested subtype replaces ``subtype`` without disturbing other params."""
    adapter = WyzeNativeAdapter(config=WyzeConfig(), cameras=[_camera()])

    default = adapter.resolve_source("office_cam")
    assert "subtype=hd" in default
    assert "enr=mnfNV14qMEFPrcnS%2Fabc" in default

    sd = adapter.resolve_source("office_cam", "sd")
    assert "subtype=sd" in sd
    assert "subtype=hd" not in sd
    assert "uid=UPE2UNBNWDFAKE01AB" in sd
    assert "enr=mnfNV14qMEFPrcnS%2Fabc" in sd
    assert "mac=A1B2C3D4E5F6" in sd
    assert "dtls=true" in sd

    assert adapter.resolve_source("office_cam", subtype="hd") == default


def test_build_stream_source_subtype_override() -> None:
    adapter = WyzeNativeAdapter(config=WyzeConfig(stream_subtype="hd"))
    assert "subtype=hd" in adapter.build_stream_source(WYZE_DEVICE)
    sd = adapter.build_stream_source(WYZE_DEVICE, subtype="sd")
    assert "subtype=sd" in sd
    assert "subtype=hd" not in sd


async def test_capture_snapshot_uses_configured_hd_source(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])

    await adapter.capture_snapshot("office_cam")

    assert manager.ensured[0][0] == "office_cam"
    assert manager.ensured[0][1] is not None
    assert "subtype=hd" in manager.ensured[0][1]


async def test_capture_snapshot_reuses_registered_sd_stream(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """A snapshot must not clobber the grid's registered sd stream with hd."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    sd_source = _camera().stream_url.replace("subtype=hd", "subtype=sd")
    manager.streams = {"office_cam": sd_source}  # type: ignore[attr-defined]
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])

    await adapter.capture_snapshot("office_cam")

    assert manager.ensured[0] == ("office_cam", sd_source)
    assert "subtype=sd" in manager.ensured[0][1]
    assert "subtype=hd" not in manager.ensured[0][1]


async def test_capture_snapshot_writes_real_jpeg(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])

    path = await adapter.capture_snapshot("office_cam")

    assert path.endswith(".jpg")
    assert Path(path).read_bytes() == JPEG
    assert manager.ensured and manager.ensured[0][0] == "office_cam"
    assert manager.ensured[0][1].startswith("wyze://")


async def test_capture_snapshot_failure_writes_nothing(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager(frame_error=MediaCaptureError("TUTK discovery timed out"))
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])

    with pytest.raises(MediaCaptureError):
        await adapter.capture_snapshot("office_cam")
    assert list(tmp_path.iterdir()) == []


async def test_record_clip_writes_real_mp4(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])

    path = await adapter.record_clip("office_cam", 5.0)

    assert path.endswith(".mp4")
    assert Path(path).read_bytes() == MP4
    assert b"ftyp" in Path(path).read_bytes()[:64]


async def test_record_clip_failure_writes_nothing(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager(clip_error=MediaCaptureError("go2rtc returned no MP4"))
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])

    with pytest.raises(MediaCaptureError):
        await adapter.record_clip("office_cam", 5.0)
    assert list(tmp_path.iterdir()) == []


async def test_ptz_move_uses_rotary_degree_cloud_action() -> None:
    client = FakePtzClient()
    ptz = WyzeTutkPtzAdapter(config=WyzeConfig(), client=client)

    result = await ptz.move("office_cam", 0.1, 0.0, 0.0, 0.2)

    assert result["status"] == "ok"
    assert client.calls == [
        ("office_cam", "rotary_degree", {"horizontal": 9, "vertical": 0, "speed": 2})
    ]
    assert ptz.last_command == "move"
    assert ptz.last_speed == pytest.approx(0.2)
    position = await ptz.get_position("office_cam")
    assert position["source"] == "last_command"
    assert ptz.last_command == "move"


async def test_ptz_step_uses_rotary_action() -> None:
    client = FakePtzClient()
    ptz = WyzeTutkPtzAdapter(config=WyzeConfig(), client=client)

    await ptz.step("office_cam", "right", speed=0.5)

    assert client.calls == [
        ("office_cam", "rotary_action", {"horizontal": 2, "vertical": 0, "speed": 5})
    ]
    assert ptz.last_command == "step"
    assert ptz.last_speed == pytest.approx(0.5)


async def test_ptz_zoom_only_is_explicitly_unsupported() -> None:
    client = FakePtzClient()
    ptz = WyzeTutkPtzAdapter(config=WyzeConfig(), client=client)

    result = await ptz.move("office_cam", 0.0, 0.0, 0.5, 0.4)

    assert result["status"] == "unsupported"
    assert client.calls == []
    assert (await ptz.get_position("office_cam"))["source"] == "last_command"


async def test_ptz_stop_sends_zero_rotary_action() -> None:
    client = FakePtzClient()
    ptz = WyzeTutkPtzAdapter(config=WyzeConfig(), client=client)

    await ptz.stop("office_cam")

    assert client.calls[0][1] == "rotary_action"
    assert client.calls[0][2]["horizontal"] == 0
    assert client.calls[0][2]["vertical"] == 0
    assert ptz.last_command == "stop"


async def test_ptz_presets_report_unsupported_instead_of_faking_success() -> None:
    ptz = WyzeTutkPtzAdapter(config=WyzeConfig(), client=FakePtzClient())

    assert (await ptz.set_preset("office_cam", "gate"))["status"] == "unsupported"
    assert (await ptz.list_presets("office_cam"))["presets"] == []
    assert (await ptz.goto_preset("office_cam", "gate"))["status"] == "unsupported"


async def test_connection_returns_real_devices() -> None:
    raw = FakeWyzeRawClient(cameras=[WYZE_DEVICE, {**WYZE_DEVICE, "mac": "AAA", "nickname": "B"}])
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=raw)

    result = await adapter.test_connection()

    assert result["reachable"] is True
    assert result["provider"] == "wyze"
    assert len(result["devices"]) == 2
    assert result["devices"][0]["native_provider"] == "wyze"
    assert result["error"] is None


async def test_connection_reports_failure_instead_of_claiming_reachable() -> None:
    class BrokenClient:
        cameras = SimpleNamespace(_list_cameras=lambda: (_ for _ in ()).throw(RuntimeError("401")))

    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=BrokenClient())

    result = await adapter.test_connection()

    assert result["reachable"] is False
    assert "401" in (result["error"] or "")


async def test_discover_devices_maps_raw_cameras() -> None:
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=FakeWyzeRawClient([WYZE_DEVICE]))

    devices = await adapter.discover_devices()

    assert devices[0]["id"] == "A1B2C3D4E5F6"
    assert devices[0]["p2p_id"] == "UPE2UNBNWDFAKE01AB"
    assert devices[0]["stream_source"].startswith("wyze://")


async def test_run_action_success_and_failure() -> None:
    raw = FakeWyzeRawClient([WYZE_DEVICE])
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=raw, cameras=[_camera()])
    adapter.cache_devices([{**WYZE_DEVICE}])

    result = await adapter.run_action(
        "office_cam", "rotary_degree", {"horizontal": 9, "vertical": 0, "speed": 1}
    )

    assert result["status"] == "ok"
    assert raw.api.calls[0]["mac"] == "A1B2C3D4E5F6"
    assert raw.api.calls[0]["provider_key"] == "WYZECP1_JEF"

    failing = FakeWyzeRawClient(
        [WYZE_DEVICE], action_data={"code": "0", "msg": "FAILED", "data": {}}
    )
    failing_adapter = WyzeNativeAdapter(config=WyzeConfig(), client=failing, cameras=[_camera()])
    failing_adapter.cache_devices([{**WYZE_DEVICE}])
    with pytest.raises(WyzeApiError):
        await failing_adapter.run_action("office_cam", "rotary_degree", {})


async def test_poll_events_maps_wyze_event_fields() -> None:
    now = datetime.now(UTC)
    event = SimpleNamespace(
        id="evt-1",
        mac="A1B2C3D4E5F6",
        time=now,
        alarm_type=SimpleNamespace(description="Motion"),
        tags=[SimpleNamespace(description="Person"), SimpleNamespace(description="Vehicle")],
        category="motion",
        parameters={},
    )
    raw = FakeWyzeRawClient([WYZE_DEVICE], events=[event])
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=raw, cameras=[_camera()])
    adapter.cache_devices([{**WYZE_DEVICE}])

    payloads = await adapter.poll_events("office_cam", since=None)

    assert payloads[0]["event_id"] == "evt-1"
    assert payloads[0]["mac"] == "A1B2C3D4E5F6"
    assert payloads[0]["alarm_type"] == "Motion"
    assert payloads[0]["ai_tags"] == ["Person", "Vehicle"]


def test_as_utc_handles_int_epoch_millis() -> None:
    assert _wyze_as_utc(1700000000000) == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


async def test_poll_events_handles_epoch_ms_time() -> None:
    event = SimpleNamespace(
        id="evt-ms",
        mac="A1B2C3D4E5F6",
        time=1700000000000,
        alarm_type=SimpleNamespace(description="Motion"),
        tags=[],
        category="motion",
        parameters={},
    )
    raw = FakeWyzeRawClient([WYZE_DEVICE], events=[event])
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=raw, cameras=[_camera()])
    adapter.cache_devices([{**WYZE_DEVICE}])

    payloads = await adapter.poll_events("office_cam", since=None)

    assert payloads[0]["timestamp"] == datetime.fromtimestamp(1700000000, tz=UTC).isoformat()


async def test_poll_events_counts_stale_rows_separately() -> None:
    """TR-9: lookback rejects count as filtered_stale, not filtered_kind."""
    event = SimpleNamespace(
        id="evt-old",
        mac="A1B2C3D4E5F6",
        time=datetime(2023, 1, 1, tzinfo=UTC),
        alarm_type=SimpleNamespace(description="Motion"),
        tags=[],
        category="motion",
        parameters={},
    )
    raw = FakeWyzeRawClient([WYZE_DEVICE], events=[event])
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=raw, cameras=[_camera()])
    adapter.cache_devices([{**WYZE_DEVICE}])

    payloads = await adapter.poll_events("office_cam", since=datetime(2024, 1, 1, tzinfo=UTC))

    assert list(payloads) == []
    assert payloads.filtered_stale_count == 1
    assert payloads.filtered_kind_count == 0
    assert payloads.filtered_count == 1


async def test_discover_devices_includes_model_missing_from_sdk_catalog() -> None:
    """TR-26: raw product models absent from the SDK catalog stay discoverable."""
    from wyze_sdk.models.devices import DeviceModels

    assert "HL_PAN3" not in DeviceModels.CAMERA
    raw_device = {
        "mac": "AA:BB:CC:DD:EE:FF",
        "product_model": "HL_PAN3",
        "product_type": "Camera",
        "nickname": "Mochi Pan",
        "ip": "192.168.1.60",
        "p2p_id": "UPE2UNBNWDFAKE02AB",
        "enr": "mnfNV14qMEFPrcnS/pan3",
    }
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=FakeWyzeRawClient([raw_device]))

    devices = await adapter.discover_devices()

    assert devices[0]["model"] == "HL_PAN3"
    assert devices[0]["id"] == "AA:BB:CC:DD:EE:FF"


def test_raw_cameras_prefers_unfiltered_device_list() -> None:
    """TR-1: discovery reads ``_list_devices`` and never the SDK camera filter."""

    class EmptyCameraListerClient(FakeWyzeRawClient):
        def _list_cameras(self) -> list[dict[str, Any]]:
            self.list_cameras_calls += 1
            return []

    client = EmptyCameraListerClient(
        [
            {
                "mac": "A1B2C3D4E5F6",
                "product_model": "WYZECP1_JEF",
                "nickname": "Office Cam",
            }
        ]
    )
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=client)

    cameras = adapter._raw_cameras()

    assert client.list_devices_calls == 1
    assert client.list_cameras_calls == 0
    assert [camera["product_model"] for camera in cameras] == ["WYZECP1_JEF"]


async def test_discovery_keeps_unknown_camera_model_and_excludes_non_cameras() -> None:
    """TR-2: unknown camera models survive; non-camera devices stay excluded."""
    known_camera = {
        "mac": "778899AABBCC",
        "product_model": "WYZE_CAKP2JFUS",
        "product_type": "Camera",
        "nickname": "Garage Cam",
        "ip": "192.168.1.70",
        "p2p_id": "UPE2UNBNWDFAKE03AB",
        "enr": "mnfNV14qMEFPrcnS/v3",
    }
    unknown_camera = {
        "mac": "AA:BB:CC:DD:EE:FF",
        "product_model": "HL_PAN3",
        "product_type": "Camera",
        "nickname": "Mochi Pan Cam",
        "device_params": {"ip": "192.168.1.60", "p2p_id": "UPE2UNBNWDFAKE02AB"},
        "enr": "mnfNV14qMEFPrcnS/pan3",
        "dtls": True,
    }
    plug = {
        "mac": "112233445566",
        "product_model": "WLPP1",
        "product_type": "Plug",
        "nickname": "Lamp Plug",
    }
    client = FakeWyzeRawClient(devices=[known_camera, unknown_camera, plug])
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=client)

    devices = await adapter.discover_devices()

    assert [device["model"] for device in devices] == ["WYZE_CAKP2JFUS", "HL_PAN3"]
    assert len(devices) == len({device["id"] for device in devices}) == 2
    assert devices[1]["id"] == "AA:BB:CC:DD:EE:FF"
    assert devices[1]["stream_source"].startswith("wyze://")
    assert "WLPP1" not in [device["model"] for device in devices]


async def test_connection_includes_unknown_camera_model() -> None:
    """TR-3: the credentials probe agrees with discovery about ``HL_PAN3``."""
    pan_camera = {
        "mac": "AA:BB:CC:DD:EE:FF",
        "product_model": "HL_PAN3",
        "product_type": "Camera",
        "nickname": "Mochi Pan Cam",
        "device_params": {"ip": "192.168.1.60", "p2p_id": "UPE2UNBNWDFAKE02AB"},
        "enr": "mnfNV14qMEFPrcnS/pan3",
        "dtls": True,
    }
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=FakeWyzeRawClient(devices=[pan_camera]))

    result = await adapter.test_connection()

    assert result["reachable"] is True
    assert [device["model"] for device in result["devices"]] == ["HL_PAN3"]
    assert result["devices"][0]["stream_source"].startswith("wyze://")


def test_raw_cameras_falls_back_to_list_cameras_without_device_listing() -> None:
    """TR-4: legacy clients exposing only ``_list_cameras`` still enumerate."""
    raw_camera = {
        "mac": "A1B2C3D4E5F6",
        "product_model": "WYZECP1_JEF",
        "nickname": "Office Cam",
        "ip": "192.168.1.50",
        "p2p_id": "UPE2UNBNWDFAKE01AB",
        "enr": "mnfNV14qMEFPrcnS/abc",
    }
    client = SimpleNamespace(
        cameras=SimpleNamespace(_list_cameras=lambda: [dict(raw_camera)]),
    )
    adapter = WyzeNativeAdapter(config=WyzeConfig(), client=client)

    assert [item["product_model"] for item in adapter._raw_cameras()] == ["WYZECP1_JEF"]


def test_resolve_device_identity_uses_native_model_without_discovery() -> None:
    """TR-27: identity resolves from native_model with an empty discovery cache."""
    camera = CameraConfig(
        id="mochi_pan_cam",
        name="Mochi Pan",
        stream_url="wyze://?mac=AA:BB:CC:DD:EE:FF&subtype=hd",
        native_provider="wyze",
        native_device_id="AA:BB:CC:DD:EE:FF",
        native_model="HL_PAN3",
    )
    adapter = WyzeNativeAdapter(config=WyzeConfig(), cameras=[camera])

    assert adapter.resolve_device_identity("mochi_pan_cam") == (
        "AA:BB:CC:DD:EE:FF",
        "HL_PAN3",
    )


def test_build_stream_source_honors_dtls_and_subtype_config() -> None:
    """TR-5: stream_dtls/stream_subtype config changes the TUTK source tail."""
    adapter = WyzeNativeAdapter(config=WyzeConfig(stream_dtls=False, stream_subtype="sd"))
    source = adapter.build_stream_source(
        {
            "ip": "192.168.1.50",
            "p2p_id": "UPE2UNBNWDFAKE01AB",
            "enr": "mnfNV14qMEFPrcnS/abc",
            "mac": "A1B2C3D4E5F6",
            "model": "WYZECP1_JEF",
        }
    )
    assert source.endswith("&subtype=sd&dtls=false")


def test_verify_stream_source_reports_missing_fields_and_candidates() -> None:
    """TR-6: missing identity fields and primary/fallback candidates are reported."""
    adapter = WyzeNativeAdapter(config=WyzeConfig(), cameras=[_camera()])
    incomplete = {k: v for k, v in WYZE_DEVICE.items() if k != "enr"}
    adapter.cache_devices([incomplete])
    bad = adapter.verify_stream_source("office_cam")
    assert bad["status"] == "source_error"
    assert "enr" in bad["missing_fields"]
    assert bad["source"] is None

    adapter.cache_devices([WYZE_DEVICE])
    good = adapter.verify_stream_source("office_cam")
    assert good["status"] == "ok"
    assert good["missing_fields"] == []
    assert good["ip"] == "192.168.1.50"
    assert good["source"].startswith("wyze://")
    assert good["source"].endswith("&dtls=true")
    assert good["fallback_source"].endswith("&dtls=false")
    assert good["fallback_source"] != good["source"]


async def test_record_clip_primes_consumer_before_clip(tmp_path: Any, monkeypatch: Any) -> None:
    """TR-7: record_clip primes the consumer before requesting the MP4 clip."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    class PrimeTrackingManager(FakeStreamManager):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[str] = []

        async def frame(self, camera_id: str) -> bytes:
            self.calls.append("frame")
            return await super().frame(camera_id)

        async def negotiate_consumer(self, camera_id: str) -> None:
            await self.frame(camera_id)

        async def clip(self, camera_id: str, duration_seconds: float) -> bytes:
            self.calls.append("clip")
            return await super().clip(camera_id, duration_seconds)

    manager = PrimeTrackingManager()
    adapter = WyzeNativeAdapter(config=WyzeConfig(), stream_manager=manager, cameras=[_camera()])
    path = await adapter.record_clip("office_cam", 5.0)

    assert manager.calls == ["frame", "clip"]
    assert Path(path).read_bytes() == MP4
    assert b"mdat" in Path(path).read_bytes()


def _confident_car_alarm_classifier() -> Any:
    """Stub classifier emitting a confident car_alarm taxonomy label."""
    from lookout.domain.models import InferenceProvenance

    class ConfidentCarAlarm:
        async def classify_audio(self, audio_bytes: bytes) -> tuple[str, float, Any]:
            return (
                "car_alarm",
                0.92,
                InferenceProvenance(
                    provider="yamnet",
                    model_name="models/yamnet.tflite",
                    latency_ms=1.0,
                    confidence=0.92,
                    raw_output="car_alarm:0.92",
                ),
            )

    return ConfidentCarAlarm()


async def test_wyze_sound_event_categorization_and_notification() -> None:
    """A bare Sound trigger abstains; a confident car_alarm still escalates."""
    from lookout.adapters.memory.notification import MockNotificationAdapter
    from lookout.adapters.memory.repository import InMemoryEventRepository
    from lookout.domain.models import EventCategory, ThreatLevel
    from lookout.domain.service import EventProcessingService

    repo = InMemoryEventRepository()
    notifier = MockNotificationAdapter()
    service = EventProcessingService(repository=repo, notification=notifier)

    event = await service.ingest_raw_event(
        "wyze_cam",
        {"metadata": {"alarm_type": "Sound", "trigger": "sound"}},
    )
    assert event.category == EventCategory.ABSTAINED
    assert event.threat_level == ThreatLevel.INFO
    assert len(notifier.sent_notifications) == 0

    confident_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=notifier,
        audio_classifier=_confident_car_alarm_classifier(),
    )
    escalated = await confident_service.ingest_raw_event(
        "wyze_cam",
        {
            "audio": b"car alarm siren recording",
            "metadata": {"alarm_type": "Sound", "trigger": "sound"},
        },
    )
    assert escalated.category == EventCategory.ACOUSTIC_ANOMALY
    assert escalated.threat_level == ThreatLevel.HIGH
    assert len(notifier.sent_notifications) == 1


async def test_wyze_sound_trigger_without_confident_audio_abstains() -> None:
    """TR-20 (AC2, AC4): a bare sound trigger abstains; confident audio escalates."""
    from lookout.adapters.memory.notification import MockNotificationAdapter
    from lookout.adapters.memory.repository import InMemoryEventRepository
    from lookout.domain.models import EventCategory, ThreatLevel
    from lookout.domain.service import EventProcessingService

    notifier = MockNotificationAdapter()
    service = EventProcessingService(repository=InMemoryEventRepository(), notification=notifier)
    event = await service.ingest_raw_event(
        "wyze_cam",
        {"metadata": {"alarm_type": "Sound", "trigger": "sound"}},
    )
    assert event.category == EventCategory.ABSTAINED
    assert event.threat_level == ThreatLevel.INFO
    assert len(notifier.sent_notifications) == 0

    confident_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=notifier,
        audio_classifier=_confident_car_alarm_classifier(),
    )
    confident = await confident_service.ingest_raw_event(
        "wyze_cam",
        {
            "audio": b"car alarm siren recording",
            "metadata": {"alarm_type": "Sound", "trigger": "sound"},
        },
    )
    assert confident.category == EventCategory.ACOUSTIC_ANOMALY
    assert confident.threat_level == ThreatLevel.HIGH
    assert len(notifier.sent_notifications) == 1


async def test_poll_events_paginates_full_windows_within_lookback() -> None:
    """TR-20 (AC5): Wyze pagination splits full windows within the lookback."""
    from datetime import timedelta

    now = datetime.now(UTC)
    since = now - timedelta(minutes=10)

    class _Event:
        def __init__(self, event_id: str, ts: datetime) -> None:
            self.id = event_id
            self.time = ts
            self.alarm_type = SimpleNamespace(description="motion")
            self.tags = []
            self.category = "motion"

    events = [
        _Event("e1", now - timedelta(minutes=9)),
        _Event("e2", now - timedelta(minutes=5)),
        _Event("e3", now - timedelta(minutes=1)),
    ]

    class _Raw:
        def __init__(self) -> None:
            self.list_calls: list[dict[str, Any]] = []
            self.cameras = SimpleNamespace(
                _list_cameras=lambda: [WYZE_DEVICE],
                _api_client=lambda: FakeApiClient(),
            )
            self.events = SimpleNamespace(list=self._list)

        def _list(self, **kwargs: Any) -> list[Any]:
            self.list_calls.append(kwargs)
            begin = _wyze_as_utc(kwargs["begin"])
            end = _wyze_as_utc(kwargs["end"])
            limit = int(kwargs.get("limit") or 20)
            rows = [e for e in events if begin <= _wyze_as_utc(e.time) < end]
            rows.sort(key=lambda e: _wyze_as_utc(e.time))
            return rows[:limit]

    raw = _Raw()
    adapter = WyzeNativeAdapter(
        config=WyzeConfig(auth_token="tok", refresh_token="ref"),
        client=raw,
        cameras=[_camera()],
        page_limit=1,
        max_pages=8,
    )

    payloads = await adapter.poll_events("office_cam", since=since)

    # PLAN_DEVIATION (TR-20): plan literal used `event.id for event in payloads`
    # but poll_events returns dict payloads with `event_id`.
    assert len(raw.list_calls) > 1 and {payload["event_id"] for payload in payloads} == {
        "e1",
        "e2",
        "e3",
    }


async def test_wyze_benign_bark_stays_a_pet_signal() -> None:
    """TR-15 (AC4): a Wyze Sound trigger with bark audio stays benign and silent."""
    from lookout.adapters.audio_classifier import YamnetAudioClassifierAdapter
    from lookout.adapters.memory.notification import MockNotificationAdapter
    from lookout.adapters.memory.repository import InMemoryEventRepository
    from lookout.config.schema import AudioClassifierConfig
    from lookout.domain.models import EventCategory
    from lookout.domain.service import EventProcessingService
    from tests.fixtures.audio_samples import FakeYamnetModel, wav_bytes

    notifier = MockNotificationAdapter()
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=notifier,
        audio_classifier=YamnetAudioClassifierAdapter(
            config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
            model=FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]),
        ),
    )

    event = await service.ingest_raw_event(
        "wyze_cam",
        {
            "audio": wav_bytes(),
            "metadata": {"alarm_type": "Sound", "trigger": "sound"},
        },
    )

    assert event.category == EventCategory.ABSTAINED
    assert event.metadata["abstain_reason"] == "benign_label"
    assert event.metadata["audio_classification"]["pet_vocalization"] is True
    assert len(notifier.sent_notifications) == 0
