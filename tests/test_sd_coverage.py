"""Unit and integration tests for the read-only SD coverage lane (#72)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.web.app import create_app
from lookout.adapters.wyze_iot_cloud import IotPropertyResult, WyzeIotCloudAdapter
from lookout.adapters.wyze_sd_coverage import (
    CloudSdCoverageTransport,
    DataChannelSdCoverageTransport,
    WyzeSdCoverageAdapter,
    WyzeSdCoverageError,
)
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig, WyzeConfig
from lookout.domain.models import SdCoverageInterval, SdCoverageResult
from lookout.domain.sd_coverage import (
    SdCoverageDecodeError,
    decode_sd_bit_mask,
    merge_sd_intervals,
)
from lookout.ports.egress import SdCoveragePort

_START = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


def _camera(**overrides: object) -> CameraConfig:
    data: dict[str, object] = {
        "id": "cam1",
        "name": "Cam 1",
        "stream_url": "wyze://?mac=AA:BB:CC:DD:EE:FF&model=WYZE_CAKP2JFUS&subtype=hd",
        "native_provider": "wyze",
        "native_device_id": "AA:BB:CC:DD:EE:FF",
        "sd_coverage_enabled": True,
    }
    data.update(overrides)
    return CameraConfig(**data)


class FakeTransport:
    """Records windows and returns one payload per call (last payload repeats)."""

    def __init__(self, payloads: list[object]) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[str, int, int]] = []

    async def query_playback_info(
        self, camera_id: str, start_time: int, duration_minutes: int = 60
    ) -> object:
        self.calls.append((camera_id, start_time, duration_minutes))
        index = min(len(self.calls) - 1, len(self.payloads) - 1)
        return self.payloads[index]


class RecordingAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, datetime, datetime]] = []

    async def get_sd_coverage(
        self, camera_id: str, start: datetime, end: datetime
    ) -> SdCoverageResult:
        self.calls.append((camera_id, start, end))
        return SdCoverageResult(supported=True, intervals=[])


class RaisingAdapter:
    async def get_sd_coverage(
        self, camera_id: str, start: datetime, end: datetime
    ) -> SdCoverageResult:
        raise WyzeSdCoverageError("bad payload")


def _client(
    tmp_path: Path, adapter: object = None, camera: CameraConfig | None = None
) -> tuple[TestClient, object]:
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "media")),
        cameras=[camera or _camera()],
    )
    app = create_app(config=config, config_path=tmp_path / "config.yaml")
    app.state.sd_coverage = adapter
    return TestClient(app), app


# ----------------------------------------------------------------------
# TR-5..TR-9: pure decoder
# ----------------------------------------------------------------------
def test_decode_bit_mask_is_lsb_first_per_byte() -> None:
    assert decode_sd_bit_mask("AQ==", _START) == [(_START, _START + timedelta(minutes=1))]
    assert decode_sd_bit_mask("Ag==", _START)[0][0] == _START + timedelta(minutes=1)


def test_decode_bit_mask_reads_bits_across_byte_boundaries() -> None:
    assert decode_sd_bit_mask("AAE=", _START) == [
        (_START + timedelta(minutes=8), _START + timedelta(minutes=9))
    ]


def test_decode_bit_mask_consumes_only_first_sixty_slots() -> None:
    slots = decode_sd_bit_mask("//////////8=", _START)
    assert len(slots) == 60
    assert merge_sd_intervals(slots) == [(_START, _START + timedelta(hours=1))]


def test_decode_bit_mask_handles_empty_and_invalid_payloads() -> None:
    assert decode_sd_bit_mask("", _START) == []
    assert decode_sd_bit_mask(None, _START) == []
    with pytest.raises(SdCoverageDecodeError):
        decode_sd_bit_mask("!!!!", _START)


def test_merge_coalesces_touching_intervals() -> None:
    minutes = [
        (_START, _START + timedelta(minutes=1)),
        (_START + timedelta(minutes=1), _START + timedelta(minutes=2)),
        (_START + timedelta(minutes=2), _START + timedelta(minutes=3)),
    ]
    assert merge_sd_intervals(minutes) == [(_START, _START + timedelta(minutes=3))]

    separated = [
        (_START, _START + timedelta(minutes=1)),
        (_START + timedelta(minutes=2), _START + timedelta(minutes=3)),
    ]
    assert merge_sd_intervals(separated) == separated


# ----------------------------------------------------------------------
# TR-10..TR-15: adapter gating, paging, clipping, classification
# ----------------------------------------------------------------------
async def test_disabled_camera_is_unsupported_without_transport_calls() -> None:
    transport = FakeTransport([{"result": 0}])
    adapter = WyzeSdCoverageAdapter(
        cameras=[_camera(sd_coverage_enabled=False)], transport=transport
    )
    result = await adapter.get_sd_coverage(
        "cam1", datetime(2026, 11, 26, tzinfo=UTC), datetime(2026, 11, 26, 1, tzinfo=UTC)
    )
    assert result.supported is False
    assert result.reason == "disabled"
    assert transport.calls == []
    assert result.intervals == []


async def test_non_v3_model_is_gated_before_transport_calls() -> None:
    transport = FakeTransport([{"result": 0}])
    adapter = WyzeSdCoverageAdapter(
        cameras=[_camera(native_model="WYZECP1_JEF")], transport=transport
    )
    result = await adapter.get_sd_coverage(
        "cam1", datetime(2026, 11, 26, tzinfo=UTC), datetime(2026, 11, 26, 1, tzinfo=UTC)
    )
    assert result.supported is False
    assert result.reason == "unsupported_model"
    assert transport.calls == []


async def test_pages_hourly_windows_and_merges_across_windows() -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    end = start + timedelta(hours=2)
    transport = FakeTransport(
        [
            {"result": 0, "start_time": int(start.timestamp()), "bit_mask": "AAAAAAAAAAg="},
            {"result": 0, "start_time": int(start.timestamp()) + 3600, "bit_mask": "AQ=="},
        ]
    )
    adapter = WyzeSdCoverageAdapter(cameras=[_camera()], transport=transport)
    result = await adapter.get_sd_coverage("cam1", start, end)

    assert [call[2] for call in transport.calls] == [60, 60]
    assert [call[1] for call in transport.calls] == [
        int(start.timestamp()),
        int(start.timestamp()) + 3600,
    ]
    assert result.supported is True
    assert result.intervals == [
        SdCoverageInterval(start=start + timedelta(minutes=59), end=start + timedelta(minutes=61))
    ]


async def test_intervals_are_clipped_to_requested_range() -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    end = start + timedelta(minutes=90)
    transport = FakeTransport(
        [
            {"result": 0, "start_time": int(start.timestamp()), "bit_mask": "//////////8="},
            {
                "result": 0,
                "start_time": int(start.timestamp()) + 3600,
                "bit_mask": "////Pw==",
            },
        ]
    )
    adapter = WyzeSdCoverageAdapter(cameras=[_camera()], transport=transport)
    result = await adapter.get_sd_coverage("cam1", start, end)

    assert all(interval.start >= start for interval in result.intervals)
    assert all(interval.end <= end for interval in result.intervals)
    assert result.intervals[-1].end == end


async def test_device_rejection_degrades_to_unsupported_reason() -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    end = start + timedelta(hours=1)

    flat = FakeTransport([{"result": 5, "msg": "no sdcard"}])
    flat_result = await WyzeSdCoverageAdapter(cameras=[_camera()], transport=flat).get_sd_coverage(
        "cam1", start, end
    )
    assert flat_result.supported is False
    assert flat_result.reason == "no_sd_card"

    nested = FakeTransport([{"code": 1, "data": {"result": 5, "msg": "no sdcard"}}])
    nested_result = await WyzeSdCoverageAdapter(
        cameras=[_camera()], transport=nested
    ).get_sd_coverage("cam1", start, end)
    assert nested_result.reason == "no_sd_card"

    busy = FakeTransport([{"result": 9, "msg": "busy"}])
    busy_result = await WyzeSdCoverageAdapter(cameras=[_camera()], transport=busy).get_sd_coverage(
        "cam1", start, end
    )
    assert busy_result.reason == "device_rejected"


async def test_success_without_bit_mask_is_empty_supported() -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    end = start + timedelta(hours=1)
    adapter = WyzeSdCoverageAdapter(cameras=[_camera()], transport=FakeTransport([{"result": 0}]))
    result = await adapter.get_sd_coverage("cam1", start, end)
    assert result.supported is True
    assert result.intervals == []


# ----------------------------------------------------------------------
# TR-16..TR-18, TR-36: transports
# ----------------------------------------------------------------------
class FakeIotCloud:
    def __init__(self, *, iids: dict[str, int], known: bool = True) -> None:
        self.user_id = "test-user-id"
        self._iids = dict(iids)
        self._known = known
        self.probes = 0
        self.write_bodies: list[dict[str, object]] = []

    async def get_iot_prop(
        self,
        device_id: str,
        product_model: str,
        **kwargs: object,
    ) -> IotPropertyResult:
        self.probes += 1
        return IotPropertyResult(
            device_id=device_id,
            product_model=product_model,
            capability="sd-card",
            capability_iids=dict(self._iids),
            capability_map_known=self._known,
        )

    async def run_action(
        self,
        device_id: str,
        product_model: str,
        *,
        user_id: str | None = None,
        capability: str = "sd-card",
        properties: list[dict[str, object]] | None = None,
        capability_iid: int | None = None,
    ) -> dict[str, object]:
        props = list(properties or [])
        self.write_bodies.append(
            {
                "targetInfo": {
                    "id": device_id,
                    "productModel": product_model,
                    "type": "DEVICE",
                },
                "userId": user_id,
                "capabilities": [{"name": capability, "iid": capability_iid, "properties": props}],
            }
        )
        start_time = 0
        if props:
            value = props[0].get("value")
            if isinstance(value, dict):
                start_time = int(value.get("start_time", 0))
        return {
            "status": "ok",
            "response": {
                "code": 1,
                "data": {"start_time": start_time, "bit_mask": "AQ=="},
            },
        }


async def test_cloud_transport_primes_sd_card_iid_once() -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    iot = FakeIotCloud(iids={"sd-card": 11})
    camera = _camera()
    adapter = WyzeSdCoverageAdapter(
        cameras=[camera],
        transport=CloudSdCoverageTransport(iot_cloud=iot, cameras=[camera]),
    )
    result = await adapter.get_sd_coverage("cam1", start, start + timedelta(hours=2))

    assert result.supported is True
    assert iot.probes == 1
    assert len(iot.write_bodies) == 2
    for body in iot.write_bodies:
        capabilities = body["capabilities"]
        assert isinstance(capabilities, list)
        assert capabilities[0]["iid"] == 11


async def test_cloud_transport_reports_absent_capability_without_action() -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    iot = FakeIotCloud(iids={})
    camera = _camera()
    adapter = WyzeSdCoverageAdapter(
        cameras=[camera],
        transport=CloudSdCoverageTransport(iot_cloud=iot, cameras=[camera]),
    )
    result = await adapter.get_sd_coverage("cam1", start, start + timedelta(hours=1))

    assert result.supported is False
    assert result.reason == "unsupported_capability"
    assert iot.write_bodies == []


class _Response:
    def __init__(self, payload: object) -> None:
        self.status_code = 200
        self._payload = payload

    def json(self) -> object:
        return self._payload


class _PostOnlyClient:
    """Defines ``post`` only; any media GET/stream call would raise AttributeError."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def post(
        self,
        url: str,
        content: object = None,
        headers: dict[str, str] | None = None,
        json: object = None,
    ) -> _Response:
        self.calls.append({"url": url, "content": content, "headers": headers or {}})
        if len(self.calls) == 1:
            return _Response(
                {
                    "code": 1,
                    "data": {"capabilities": [{"name": "sd-card", "iid": 11, "properties": []}]},
                }
            )
        return _Response({"code": 1, "data": {"start_time": 1700000000, "bit_mask": "AQ=="}})


async def test_control_lane_sends_only_signed_json() -> None:
    cfg = WyzeConfig(
        auth_token="test-token-not-real",
        device_management_base_url="https://example.test",
    )
    http = _PostOnlyClient()
    cloud = WyzeIotCloudAdapter(config=cfg, http_client=http, user_id="test-user-id")
    camera = _camera()
    adapter = WyzeSdCoverageAdapter(
        cameras=[camera],
        transport=CloudSdCoverageTransport(iot_cloud=cloud, cameras=[camera]),
    )
    start = datetime.fromtimestamp(1700000000, tz=UTC)
    result = await adapter.get_sd_coverage("cam1", start, start + timedelta(hours=2))

    assert result.supported is True
    assert len(http.calls) == 3
    for call in http.calls:
        assert "/device-management/" in str(call["url"])
        content = call["content"]
        assert isinstance(content, bytes | str)
        assert isinstance(json.loads(content), dict)
        headers = call["headers"]
        assert isinstance(headers, dict)
        assert str(headers["Content-Type"]).startswith("application/json")
    assert not hasattr(http, "get") and not hasattr(http, "stream")


async def test_data_channel_envelope_matches_hualai_shape() -> None:
    envelopes: list[tuple[str, dict[str, object]]] = []

    def send(camera_id: str, envelope: dict[str, object]) -> dict[str, object]:
        envelopes.append((camera_id, envelope))
        return {"result": 0}

    transport = DataChannelSdCoverageTransport(send=send)
    await transport.query_playback_info("cam1", 1700000000)
    await transport.query_playback_info("cam1", 1700003600)

    first = envelopes[0][1]
    second = envelopes[1][1]
    assert first["command"] == "get_playback_info_by_minute"
    assert first["params"] == {"start_time": 1700000000, "duration": 60}
    assert first["tid"] == 1
    assert second["tid"] == 2
    assert set(first) == {"command", "tid", "ts", "params"}


# ----------------------------------------------------------------------
# TR-19..TR-25, TR-27: route
# ----------------------------------------------------------------------
def test_route_returns_coverage_intervals(tmp_path: Path) -> None:
    start = datetime(2026, 11, 26, tzinfo=UTC)
    transport = FakeTransport(
        [{"result": 0, "start_time": int(start.timestamp()), "bit_mask": "AQ=="}]
    )
    client, _ = _client(tmp_path, WyzeSdCoverageAdapter(cameras=[_camera()], transport=transport))
    response = client.get(
        "/api/cameras/cam1/sd_coverage",
        params={"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["supported"] is True
    assert body["camera_id"] == "cam1"
    assert body["intervals"][0]["start"] == "2026-11-26T00:00:00+00:00"


def test_route_defaults_to_last_twenty_four_hours(tmp_path: Path) -> None:
    adapter = RecordingAdapter()
    client, _ = _client(tmp_path, adapter)
    response = client.get("/api/cameras/cam1/sd_coverage")

    assert response.status_code == 200
    assert len(adapter.calls) == 1
    _, start, end = adapter.calls[0]
    assert end - start == timedelta(hours=24)


def test_route_rejects_invalid_or_oversized_range(tmp_path: Path) -> None:
    adapter = RecordingAdapter()
    client, _ = _client(tmp_path, adapter)
    base = "2026-11-26T00:00:00Z"

    invalid = [
        {"start": base, "end": base},
        {
            "start": "2026-11-26T00:00:00Z",
            "end": "2026-11-27T01:00:00Z",
        },
        {"start": "not-a-date"},
        {"start": "1969-12-31T23:59:59Z", "end": "1970-01-01T01:00:00Z"},
        {"start": "2106-02-07T06:00:00Z", "end": "2106-02-07T07:00:00Z"},
    ]
    for params in invalid:
        response = client.get("/api/cameras/cam1/sd_coverage", params=params)
        assert response.status_code == 400, params
    assert adapter.calls == []


def test_route_unknown_camera_returns_404(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, None)
    assert client.get("/api/cameras/missing/sd_coverage").status_code == 404


def test_route_unsupported_payload_is_200_and_empty(tmp_path: Path) -> None:
    camera = _camera(native_model="WYZECP1_JEF")
    client, _ = _client(
        tmp_path,
        WyzeSdCoverageAdapter(cameras=[camera], transport=FakeTransport([{"result": 0}])),
        camera=camera,
    )
    response = client.get("/api/cameras/cam1/sd_coverage")

    assert response.status_code == 200
    body = response.json()
    assert body["supported"] is False
    assert body["reason"] == "unsupported_model"
    assert body["intervals"] == []


def test_route_maps_typed_502(tmp_path: Path) -> None:
    client, app = _client(tmp_path, RaisingAdapter())
    response = client.get("/api/cameras/cam1/sd_coverage")
    assert response.status_code == 502

    app.state.sd_coverage = None
    response = client.get("/api/cameras/cam1/sd_coverage")
    assert response.status_code == 200
    assert response.json()["reason"] == "unavailable"


def test_route_is_read_only_get_only(tmp_path: Path) -> None:
    adapter = RecordingAdapter()
    client, _ = _client(tmp_path, adapter)
    response = client.post("/api/cameras/cam1/sd_coverage")
    assert response.status_code == 405
    assert adapter.calls == []


def test_sd_coverage_adapter_implements_port() -> None:
    assert isinstance(
        WyzeSdCoverageAdapter(transport=FakeTransport([{"result": 0}])), SdCoveragePort
    )


def test_app_wiring_uses_configured_models(tmp_path: Path) -> None:
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "media")),
        wyze=WyzeConfig(auth_token="test-token-not-real"),
        cameras=[_camera()],
    )
    config.wyze.sd_coverage_models = ["WYZE_CAKP2JFUS"]
    app = create_app(config=config, config_path=tmp_path / "config.yaml")
    assert app.state.sd_coverage.model_allowlist == {"WYZE_CAKP2JFUS"}
