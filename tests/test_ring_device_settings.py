"""Offline tests for the typed Ring device-settings adapter (#83).

Every HTTP interaction uses ``httpx.MockTransport``; no test touches the
network. Golden fixtures under ``tests/fixtures/ring_device_settings`` are
synthetic and redacted.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from lookout.adapters.ring_auth import RingOAuthTokens
from lookout.adapters.ring_device_settings import (
    RingDeviceSettingsAdapter,
    RingDeviceSettingsAuthError,
    RingDeviceSettingsError,
    RingDeviceSettingsNotFoundError,
    RingDeviceSettingsResponseError,
)
from lookout.adapters.ring_native import RingNativeAdapter, decode_ring_token, encode_ring_token
from lookout.config.schema import RingConfig
from lookout.domain.models import DeviceInfo
from lookout.ports.egress import DeviceSettingsPort
from lookout.providers.ring.device_settings import (
    RingBearerRefresher,
    build_ring_device_settings_adapter,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ring_device_settings"

DEVICE_API_ID = "100000001"
DEVICE_HASH = "synthetic-device-hash"
INITIAL_TOKEN = "synthetic-initial-token"
REFRESHED_TOKEN = "synthetic-refreshed-token"
DECOY_TOKEN = "SYNTHETIC-NOT-A-REAL-TOKEN"

SEED: list[dict[str, Any]] = [
    {
        "id": DEVICE_API_ID,
        "device_api_id": 100000001,
        "device_id": DEVICE_HASH,
        "name": "Synthetic Doorbell",
        "model": "doorbell_v4",
        "kind": "doorbell",
        "family": "doorbots",
        "connection_status": "online",
        "stream_source": (f"ring:?camera_id={DEVICE_API_ID}&refresh_token={DECOY_TOKEN}"),
    }
]


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


async def _devices() -> list[dict[str, Any]]:
    return [dict(device) for device in SEED]


class Recorder:
    """Record every request and delegate to a path-based handler."""

    def __init__(self, handler: Any, *, events: list[str] | None = None) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.events: list[str] = events if events is not None else []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.events.append(f"{request.method} {request.url.path}")
        return self.handler(request)


def _client(handler: Any, *, events: list[str] | None = None) -> tuple[httpx.AsyncClient, Recorder]:
    recorder = Recorder(handler, events=events)
    return httpx.AsyncClient(transport=httpx.MockTransport(recorder)), recorder


def _adapter(
    client: httpx.AsyncClient,
    *,
    token_provider: Any = lambda: INITIAL_TOKEN,
    token_refresher: Any = None,
    devices_provider: Any = _devices,
) -> RingDeviceSettingsAdapter:
    return RingDeviceSettingsAdapter(
        base_url="https://api.ring.com",
        token_provider=token_provider,
        token_refresher=token_refresher,
        devices_provider=devices_provider,
        client=client,
    )


def _device_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == f"/devices/v1/devices/{DEVICE_API_ID}":
        return httpx.Response(200, json=_fixture("device_v1.json"))
    return httpx.Response(404, json=_fixture("not_found.json"))


class FakeRefresher:
    def __init__(self, tokens: list[str | None]) -> None:
        self.tokens = list(tokens)
        self.calls = 0

    async def __call__(self) -> str | None:
        self.calls += 1
        return self.tokens.pop(0) if self.tokens else None


# ----------------------------------------------------------------------
# TR-1: port conformance
# ----------------------------------------------------------------------
def test_device_settings_port_is_runtime_checkable_and_adapter_conforms() -> None:
    adapter = RingDeviceSettingsAdapter(
        base_url="https://api.ring.com", token_provider=lambda: None
    )
    assert isinstance(adapter, DeviceSettingsPort)
    assert getattr(DeviceSettingsPort, "_is_protocol", False) is True


# ----------------------------------------------------------------------
# TR-2: device read merges seed + golden response
# ----------------------------------------------------------------------
async def test_get_device_merges_discovery_seed_and_matches_golden_fixture() -> None:
    client, _recorder = _client(_device_handler)
    adapter = _adapter(client)
    info = await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert info.device_api_id == DEVICE_API_ID
    assert info.device_id == DEVICE_HASH
    assert info.connection_status == "online"
    assert info.metadata["wifi_signal_strength"] == -42


# ----------------------------------------------------------------------
# TR-3: legacy fallback
# ----------------------------------------------------------------------
async def test_get_device_falls_back_to_legacy_ring_devices_on_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/devices/v1/devices/{DEVICE_API_ID}":
            return httpx.Response(404, json=_fixture("not_found.json"))
        if request.url.path == f"/clients_api/ring_devices/{DEVICE_API_ID}":
            return httpx.Response(200, json=_fixture("device_legacy.json"))
        return httpx.Response(500, json=_fixture("upstream_failed.json"))

    client, recorder = _client(handler)
    adapter = _adapter(client)
    info = await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert recorder.requests[0].url.path == f"/devices/v1/devices/{DEVICE_API_ID}"
    assert recorder.requests[1].url.path == f"/clients_api/ring_devices/{DEVICE_API_ID}"
    assert info.name == "Synthetic Doorbell"


# ----------------------------------------------------------------------
# TR-4: health derivation
# ----------------------------------------------------------------------
async def test_get_health_derives_reachability_from_connection_status() -> None:
    client, recorder = _client(_device_handler)
    adapter = _adapter(client)

    online = DeviceInfo(device_api_id=DEVICE_API_ID, connection_status="online")
    offline = DeviceInfo(device_api_id=DEVICE_API_ID, connection_status="offline")
    assert (await adapter.get_health(DEVICE_API_ID, device=online)).reachable is True
    assert (await adapter.get_health(DEVICE_API_ID, device=offline)).reachable is False
    assert recorder.requests == []

    standalone = await adapter.get_health(DEVICE_API_ID)
    await client.aclose()
    assert standalone.reachable is True
    assert len(recorder.requests) == 1
    assert recorder.requests[0].url.path == f"/devices/v1/devices/{DEVICE_API_ID}"


# ----------------------------------------------------------------------
# TR-5: motion profile read
# ----------------------------------------------------------------------
async def test_get_motion_profile_matches_golden_fixture() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == (
            f"/clients_api/doorbots/{DEVICE_API_ID}/motion_sensitivity_profile"
        ):
            return httpx.Response(200, json=_fixture("motion_profile.json"))
        return httpx.Response(404, json=_fixture("not_found.json"))

    client, _recorder = _client(handler)
    adapter = _adapter(client)
    profile = await adapter.get_motion_profile(DEVICE_API_ID)
    await client.aclose()

    assert profile.supported is True
    assert profile.profile["sensitivity"] == "standard"
    assert profile.metadata["profile_version"] == 2


# ----------------------------------------------------------------------
# TR-6: motion profile write
# ----------------------------------------------------------------------
async def test_set_motion_profile_uses_documented_put_path_and_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/clients_api/doorbots/{DEVICE_API_ID}":
            return httpx.Response(200, json=_fixture("motion_profile_write.json"))
        return httpx.Response(404, json=_fixture("not_found.json"))

    client, recorder = _client(handler)
    adapter = _adapter(client)
    result = await adapter.set_motion_profile(DEVICE_API_ID, {"sensitivity": "high"})
    await client.aclose()

    assert result.supported is True
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "PUT"
    assert request.url.path == f"/clients_api/doorbots/{DEVICE_API_ID}"
    assert json.loads(request.content) == {"motion_sensitivity_profile": {"sensitivity": "high"}}


# ----------------------------------------------------------------------
# TR-7: event types
# ----------------------------------------------------------------------
async def test_list_event_types_matches_golden_fixture() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/clients_api/doorbots/{DEVICE_API_ID}/event_types":
            return httpx.Response(200, json=_fixture("event_types.json"))
        return httpx.Response(404, json=_fixture("not_found.json"))

    client, _recorder = _client(handler)
    adapter = _adapter(client)
    types = await adapter.list_event_types(DEVICE_API_ID)
    await client.aclose()

    assert types.supported is True
    assert types.event_types == ["motion", "ding", "person"]


# ----------------------------------------------------------------------
# TR-8: path/verb pinning
# ----------------------------------------------------------------------
async def test_upstream_paths_and_verbs_match_protocol_notes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/devices/v1/devices/{DEVICE_API_ID}":
            return httpx.Response(200, json=_fixture("device_v1.json"))
        if path == f"/clients_api/doorbots/{DEVICE_API_ID}/motion_sensitivity_profile":
            return httpx.Response(200, json=_fixture("motion_profile.json"))
        if path == f"/clients_api/doorbots/{DEVICE_API_ID}" and request.method == "PUT":
            return httpx.Response(200, json=_fixture("motion_profile_write.json"))
        if path == f"/clients_api/doorbots/{DEVICE_API_ID}/event_types":
            return httpx.Response(200, json=_fixture("event_types.json"))
        return httpx.Response(404, json=_fixture("not_found.json"))

    client, recorder = _client(handler)
    adapter = _adapter(client)
    await adapter.get_device(DEVICE_API_ID)
    await adapter.get_motion_profile(DEVICE_API_ID)
    await adapter.set_motion_profile(DEVICE_API_ID, {"sensitivity": "high"})
    await adapter.list_event_types(DEVICE_API_ID)
    await client.aclose()

    assert [(request.method, request.url.path) for request in recorder.requests] == [
        ("GET", f"/devices/v1/devices/{DEVICE_API_ID}"),
        (
            "GET",
            f"/clients_api/doorbots/{DEVICE_API_ID}/motion_sensitivity_profile",
        ),
        ("PUT", f"/clients_api/doorbots/{DEVICE_API_ID}"),
        ("GET", f"/clients_api/doorbots/{DEVICE_API_ID}/event_types"),
    ]


# ----------------------------------------------------------------------
# TR-9: one-shot refresh on 401
# ----------------------------------------------------------------------
async def test_auth_rejection_refreshes_once_and_retries_with_new_bearer() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(401, json=_fixture("auth_rejected.json"))
        return httpx.Response(200, json=_fixture("device_v1.json"))

    refresher = FakeRefresher([REFRESHED_TOKEN])
    client, recorder = _client(handler)
    adapter = _adapter(client, token_refresher=refresher)
    info = await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert refresher.calls == 1
    assert len(recorder.requests) == 2
    assert recorder.requests[1].headers["authorization"] == f"Bearer {REFRESHED_TOKEN}"
    assert info.device_api_id == DEVICE_API_ID


# ----------------------------------------------------------------------
# TR-10: no refresh loop
# ----------------------------------------------------------------------
async def test_auth_rejection_after_refresh_maps_to_auth_error_without_loop() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json=_fixture("auth_rejected.json"))

    refresher = FakeRefresher([REFRESHED_TOKEN])
    client, recorder = _client(handler)
    adapter = _adapter(client, token_refresher=refresher)
    with pytest.raises(RingDeviceSettingsAuthError) as excinfo:
        await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert len(recorder.requests) == 2
    assert refresher.calls == 1
    assert excinfo.value.reason == "auth_rejected"


# ----------------------------------------------------------------------
# TR-11: failed refresh stays safe
# ----------------------------------------------------------------------
async def test_refresh_failure_maps_to_auth_error_without_token_material() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json=_fixture("auth_rejected.json"))

    refresher = FakeRefresher([None])
    client, recorder = _client(handler)
    adapter = _adapter(client, token_refresher=refresher)
    with pytest.raises(RingDeviceSettingsAuthError) as excinfo:
        await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert excinfo.value.reason == "refresh_failed"
    assert len(recorder.requests) == 1
    assert INITIAL_TOKEN not in str(excinfo.value)
    assert INITIAL_TOKEN not in repr(adapter)


# ----------------------------------------------------------------------
# TR-12: typed status mapping
# ----------------------------------------------------------------------
async def test_error_statuses_map_to_typed_safe_errors() -> None:
    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=_fixture("not_found.json"))

    client, _recorder = _client(not_found)
    adapter = _adapter(client)
    with pytest.raises(RingDeviceSettingsNotFoundError) as not_found_exc:
        await adapter.get_device(DEVICE_API_ID)
    await client.aclose()
    assert "SYNTHETIC-NOT-A-REAL-NOT-FOUND" not in str(not_found_exc.value)

    rate_client, _ = _client(
        lambda request: httpx.Response(429, json=_fixture("rate_limited.json"))
    )
    rate_adapter = _adapter(rate_client)
    with pytest.raises(RingDeviceSettingsError) as rate_exc:
        await rate_adapter.get_device(DEVICE_API_ID)
    await rate_client.aclose()
    assert rate_exc.value.reason == "rate_limited"
    assert "SYNTHETIC-NOT-A-REAL-RATE-LIMITED" not in str(rate_exc.value)

    upstream_client, _ = _client(
        lambda request: httpx.Response(500, json=_fixture("upstream_failed.json"))
    )
    upstream_adapter = _adapter(upstream_client)
    with pytest.raises(RingDeviceSettingsError) as upstream_exc:
        await upstream_adapter.get_device(DEVICE_API_ID)
    await upstream_client.aclose()
    assert upstream_exc.value.reason == "upstream_failed"
    assert "SYNTHETIC-NOT-A-REAL-UPSTREAM-FAILED" not in str(upstream_exc.value)

    def transport_failure(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("SYNTHETIC-NOT-A-REAL-CONNECT", request=request)

    network_client, _ = _client(transport_failure)
    network_adapter = _adapter(network_client)
    with pytest.raises(RingDeviceSettingsError) as network_exc:
        await network_adapter.get_device(DEVICE_API_ID)
    await network_client.aclose()
    assert network_exc.value.reason == "network_error"


# ----------------------------------------------------------------------
# TR-13: non-JSON mapping
# ----------------------------------------------------------------------
async def test_non_json_response_maps_to_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="SYNTHETIC-NOT-A-REAL-NONJSON",
            headers={"content-type": "text/plain"},
        )

    client, _recorder = _client(handler)
    adapter = _adapter(client)
    with pytest.raises(RingDeviceSettingsResponseError) as excinfo:
        await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert excinfo.value.reason == "non_json"
    assert "SYNTHETIC-NOT-A-REAL-NONJSON" not in str(excinfo.value)


# ----------------------------------------------------------------------
# TR-14: discovery-key resolution
# ----------------------------------------------------------------------
async def test_device_resolution_uses_mapped_ids_and_rejects_unknown_keys() -> None:
    client, recorder = _client(_device_handler)
    adapter = _adapter(client)
    info = await adapter.get_device(DEVICE_HASH)
    assert info.device_api_id == DEVICE_API_ID
    assert len(recorder.requests) == 1

    with pytest.raises(RingDeviceSettingsNotFoundError):
        await adapter.get_device("unknown-camera-key")
    await client.aclose()
    assert len(recorder.requests) == 1


# ----------------------------------------------------------------------
# TR-15: redaction / no stream source
# ----------------------------------------------------------------------
async def test_device_payload_never_exposes_stream_source_or_token_material() -> None:
    client, _recorder = _client(_device_handler)
    adapter = _adapter(client)
    info = await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    rendered = repr(info)
    assert "ring:?camera_id=" not in rendered
    assert DECOY_TOKEN not in rendered
    assert info.metadata["refresh_token"] == "<redacted>"


# ----------------------------------------------------------------------
# TR-16: provider refresher preserves pnc
# ----------------------------------------------------------------------
class FakeAuthClient:
    def __init__(self, tokens: RingOAuthTokens) -> None:
        self.tokens = tokens
        self.calls: list[tuple[str, str | None]] = []

    async def refresh(
        self, refresh_token: str, *, hardware_id: str | None = None, **kwargs: Any
    ) -> RingOAuthTokens:
        self.calls.append((refresh_token, hardware_id))
        return self.tokens


async def test_bearer_refresher_uses_ring_auth_refresh_and_preserves_pnc() -> None:
    config = RingConfig(
        refresh_token=encode_ring_token({"rt": "inner-refresh", "hid": "hid-value", "pnc": "pnc"})
    )
    issued = encode_ring_token({"rt": "issued-refresh", "hid": "hid-value"})
    auth_client = FakeAuthClient(
        RingOAuthTokens(access_token=REFRESHED_TOKEN, refresh_token=issued)
    )
    refresher = RingBearerRefresher(config, auth_client=auth_client)

    token = await refresher()

    assert token == REFRESHED_TOKEN
    assert auth_client.calls == [("inner-refresh", "hid-value")]
    assert decode_ring_token(config.refresh_token or "")["pnc"] == "pnc"


# ----------------------------------------------------------------------
# TR-17: provider factory wiring
# ----------------------------------------------------------------------
class FakeNative:
    def __init__(self, events: list[str] | None = None) -> None:
        self.discover_calls = 0
        self.events = events if events is not None else []

    def access_token(self) -> str | None:
        return "synthetic-native-token"

    async def discover_devices(self) -> list[dict[str, Any]]:
        self.discover_calls += 1
        self.events.append("discover")
        return [dict(device) for device in SEED]


async def test_build_ring_device_settings_adapter_wires_native_token_and_discovery() -> None:
    order: list[str] = []
    native = FakeNative(events=order)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_fixture("device_v1.json"))

    client, recorder = _client(handler, events=order)
    adapter = build_ring_device_settings_adapter(RingConfig(), native=native, client=client)
    info = await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert info.device_api_id == DEVICE_API_ID
    assert recorder.requests[0].headers["authorization"] == "Bearer synthetic-native-token"
    assert native.discover_calls == 1
    assert order[0] == "discover"


# ----------------------------------------------------------------------
# TR-23: additive native accessor and unchanged mapping
# ----------------------------------------------------------------------
class FakeRingDevice:
    device_api_id = 100000001
    device_id = DEVICE_HASH
    name = "Synthetic Doorbell"
    model = "doorbell_v4"
    kind = "doorbell"
    family = "doorbots"
    connection_status = "online"


class FakeRingDevices:
    video_devices = [FakeRingDevice()]


class FakeRingClient:
    def devices(self) -> FakeRingDevices:
        return FakeRingDevices()


async def test_native_access_token_accessor_is_additive_and_discovery_mapping_is_unchanged() -> (
    None
):
    config = RingConfig(
        refresh_token=encode_ring_token({"rt": "synthetic-inner", "hid": "synthetic-hid"})
    )
    adapter = RingNativeAdapter(config=config, client=FakeRingClient())
    assert adapter.access_token() is None

    devices = await adapter.discover_devices()
    assert devices[0]["id"] == DEVICE_API_ID
    assert devices[0]["device_id"] == DEVICE_HASH
    assert devices[0]["connection_status"] == "online"


# ----------------------------------------------------------------------
# TR-24: cold-start token acquisition
# ----------------------------------------------------------------------
async def test_missing_initial_token_uses_refresher_before_first_request() -> None:
    refresher = FakeRefresher([REFRESHED_TOKEN])
    client, recorder = _client(_device_handler)
    adapter = _adapter(client, token_provider=lambda: None, token_refresher=refresher)
    info = await adapter.get_device(DEVICE_API_ID)
    await client.aclose()

    assert info.device_api_id == DEVICE_API_ID
    assert refresher.calls == 1
    assert len(recorder.requests) == 1
    assert recorder.requests[0].headers["authorization"] == f"Bearer {REFRESHED_TOKEN}"


# ----------------------------------------------------------------------
# TR-25: owned-client disposal
# ----------------------------------------------------------------------
async def test_close_disposes_only_the_owned_http_client() -> None:
    owned_adapter = RingDeviceSettingsAdapter(
        base_url="https://api.ring.com", token_provider=lambda: None
    )
    owned_client = owned_adapter._http()
    await owned_adapter.close()
    assert owned_client.is_closed is True

    injected_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    )
    injected_adapter = RingDeviceSettingsAdapter(
        base_url="https://api.ring.com",
        token_provider=lambda: None,
        client=injected_client,
    )
    await injected_adapter.close()
    assert injected_client.is_closed is False
    await injected_client.aclose()


# ----------------------------------------------------------------------
# TR-26: sibling-import boundary
# ----------------------------------------------------------------------
def test_ring_device_settings_adapter_imports_no_sibling_adapter() -> None:
    path = Path(__file__).parent.parent / "src" / "lookout" / "adapters" / "ring_device_settings.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)

    forbidden = {
        "lookout.adapters.ring_native",
        "lookout.adapters.ring_auth",
        "lookout.adapters.ring_evm",
        "lookout.adapters.web",
    }
    assert forbidden.isdisjoint(imported)
