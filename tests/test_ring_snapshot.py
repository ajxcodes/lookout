"""Offline tests for the typed Ring REST snapshot client and adapter wiring."""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from lookout.adapters.native_stream_manager import MediaCaptureError
from lookout.adapters.ring_native import RingNativeAdapter, encode_ring_token
from lookout.adapters.ring_snapshot import (
    RingSnapshotClient,
    RingSnapshotError,
    RingSnapshotRef,
)
from lookout.config.schema import CameraConfig, RingConfig

_FIXTURES = Path(__file__).parent / "fixtures" / "ring_snapshot"
_REPO_ROOT = Path(__file__).parent.parent
_TOKEN = "synthetic-access-token"
_SIGNED_HOST = "media.example.invalid"
SIGNED_URL = f"https://{_SIGNED_HOST}/snapshot/0001.jpg?sig=SYNTHETIC-NOT-A-REAL-SIGNATURE"
JPEG = b"\xff\xd8\xff\xe0" + b"ring-jpeg-payload" * 64

INNER_TOKEN = {"rt": "refresh-token/with+chars", "hid": "hardware-id-1", "pnc": "pnc"}
RAW_TOKEN = encode_ring_token(INNER_TOKEN)


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
    return data


def _snapshot_client(
    handler: Any, *, token: str | None = _TOKEN
) -> tuple[RingSnapshotClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return RingSnapshotClient(RingConfig(), access_token=token, client=http), http


class FakeSnapshotClient:
    def __init__(self, content: bytes = JPEG, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.content = content
        self.error = error
        self.closed = False

    async def capture(self, device_id: str) -> bytes:
        self.calls.append(device_id)
        if self.error is not None:
            raise self.error
        return self.content

    async def close(self) -> None:
        self.closed = True


class FakeStreamManager:
    def __init__(
        self,
        frame_bytes: bytes = JPEG,
        frame_error: Exception | None = None,
    ) -> None:
        self.frame_bytes = frame_bytes
        self.frame_error = frame_error
        self.ensured: list[tuple[str, str | None]] = []
        self.frame_calls: list[str] = []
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


def _adapter(
    *,
    snapshot_client: Any = None,
    manager: FakeStreamManager | None = None,
    snapshot_rest: bool = True,
) -> RingNativeAdapter:
    return RingNativeAdapter(
        config=RingConfig(refresh_token=RAW_TOKEN, snapshot_rest=snapshot_rest),
        stream_manager=manager,
        cameras=[_camera()],
        snapshot_client=snapshot_client,
    )


async def test_snapshot_client_parses_synthetic_golden_response() -> None:
    """TR-6: the golden next/{device_id} envelope parses into a typed ref."""
    fixture = _fixture("next_snapshot.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture)

    client, _ = _snapshot_client(handler)
    result = await client.get_next("100000001")

    ref = result.ref
    assert ref is not None
    assert ref.snapshot_id == "synthetic-snapshot-0001"
    assert ref.content_type == "image/jpeg"
    assert ref.expires_in == 300
    assert ref.url == SIGNED_URL
    assert result.usable is True

    ref_repr = repr(ref)
    assert SIGNED_URL not in ref_repr
    assert "sig=" not in ref_repr


async def test_snapshot_next_request_path_and_headers_are_pinned() -> None:
    """TR-7: the candidate request path, accept and bearer headers are pinned."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404)

    client, _ = _snapshot_client(handler)
    result = await client.get_next("100000001")

    request = seen[0]
    assert result.reason == "not_found"
    assert request.url.path == "/clients_api/next/100000001"
    assert request.headers["accept"] == "application/json"
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert request.headers["user-agent"] == "android:com.ringapp"


async def test_snapshot_client_fetches_signed_url_without_bearer() -> None:
    """TR-8: the CDN request carries only the signed URL, never the bearer token."""
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == _SIGNED_HOST:
            seen_headers.append(request.headers)
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(
            200,
            json={
                "snapshot": {
                    "id": "synthetic-snapshot-0001",
                    "snapshotUrl": SIGNED_URL,
                    "contentType": "image/jpeg",
                }
            },
        )

    client, _ = _snapshot_client(handler)
    result = await client.get_next("100000001")
    probe = await client.fetch_image(result.ref)

    assert probe.usable is True
    assert probe.content == JPEG
    assert seen_headers
    assert "authorization" not in seen_headers[0]


async def test_snapshot_client_rejects_non_jpeg_payload() -> None:
    """TR-9: a JPEG content type with non-JPEG bytes is a fixed reason token."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"not a jpeg", headers={"content-type": "image/jpeg"})

    client, _ = _snapshot_client(handler)
    probe = await client.fetch_image(SIGNED_URL)

    assert seen[0].headers["accept"] == "image/jpeg"
    assert probe.content is None
    assert probe.reason == "invalid_jpeg_payload"
    assert probe.usable is False


async def test_snapshot_repr_and_errors_never_leak_url_or_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-10: reprs, error text and logs never echo a signed URL or bearer token."""

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{_TOKEN} {SIGNED_URL}")

    client, _ = _snapshot_client(connect_handler)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RingSnapshotError) as excinfo:
            await client.get_next("100000001")
        probe = await client.fetch_image(SIGNED_URL)

    message = str(excinfo.value)
    assert message == "Ring snapshot request failed: network error"
    assert _TOKEN not in message
    assert "sig=" not in message
    assert probe.reason == "network_error"

    assert _TOKEN not in repr(client)
    assert SIGNED_URL not in repr(client)
    assert "sig=" not in caplog.text
    assert _TOKEN not in caplog.text


async def test_capture_snapshot_prefers_rest_snapshot_when_enabled(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """TR-11: with the flag on, validated REST bytes win and go2rtc is untouched."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    fake_snapshot = FakeSnapshotClient()
    adapter = _adapter(snapshot_client=fake_snapshot, manager=manager)

    path = await adapter.capture_snapshot("front_door")

    assert Path(path).read_bytes() == JPEG
    assert fake_snapshot.calls == ["410964110"]
    assert manager.frame_calls == []


async def test_capture_snapshot_falls_back_to_go2rtc_when_rest_unavailable(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """TR-12: a REST failure falls through to the go2rtc bridge frame."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    fake_snapshot = FakeSnapshotClient(error=RingSnapshotError("Ring snapshot unavailable: x"))
    adapter = _adapter(snapshot_client=fake_snapshot, manager=manager)

    path = await adapter.capture_snapshot("front_door")

    assert Path(path).read_bytes() == JPEG
    assert manager.frame_calls == ["front_door"]


async def test_capture_snapshot_rest_and_frame_failure_writes_nothing(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """TR-13: both lanes failing leaves the temp directory empty."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager(frame_error=MediaCaptureError("empty frame"))
    fake_snapshot = FakeSnapshotClient(error=RingSnapshotError("Ring snapshot unavailable: x"))
    adapter = _adapter(snapshot_client=fake_snapshot, manager=manager)

    with pytest.raises(MediaCaptureError):
        await adapter.capture_snapshot("front_door")
    assert list(tmp_path.iterdir()) == []


async def test_capture_snapshot_ignores_rest_when_flag_off(tmp_path: Any, monkeypatch: Any) -> None:
    """TR-14: with the flag off the injected client is never called."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    fake_snapshot = FakeSnapshotClient()
    adapter = _adapter(snapshot_client=fake_snapshot, manager=manager, snapshot_rest=False)

    path = await adapter.capture_snapshot("front_door")

    assert Path(path).read_bytes() == JPEG
    assert fake_snapshot.calls == []
    assert manager.frame_calls == ["front_door"]


async def test_capture_snapshot_falls_back_when_rest_returns_non_jpeg(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """TR-15: bytes without the JPEG magic are rejected before any write."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    fake_snapshot = FakeSnapshotClient(content=b"not-a-jpeg")
    adapter = _adapter(snapshot_client=fake_snapshot, manager=manager)

    path = await adapter.capture_snapshot("front_door")

    assert Path(path).read_bytes() == JPEG
    assert fake_snapshot.calls == ["410964110"]
    assert manager.frame_calls == ["front_door"]


def test_snapshot_status_documented_and_flag_defaults_off() -> None:
    """TR-16: the flag is opt-in and the status doc plus example config pin the chain."""
    assert RingConfig().snapshot_rest is False
    assert RingConfig(snapshot_rest=True).snapshot_rest is True

    doc = (_REPO_ROOT / "docs" / "reverse-engineering" / "ring-snapshot-status.md").read_text(
        encoding="utf-8"
    )
    for literal in (
        "PENDING",
        "clients_api/next/{device_id}",
        "go2rtc bridge frame",
        "snapshot polling",
        "snapshot_rest",
        "Open questions",
    ):
        assert literal in doc

    example = (_REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert "snapshot_rest: false" in example

    fixture_readme = (_FIXTURES / "README.md").read_text(encoding="utf-8")
    assert "SYNTHETIC-NOT-A-REAL-SIGNATURE" in fixture_readme
    assert "media.example.invalid" in fixture_readme


async def test_close_closes_owned_snapshot_client(monkeypatch: Any) -> None:
    """TR-17: a lazily created snapshot client is closed exactly once."""
    fake_snapshot = FakeSnapshotClient()

    def factory(*args: Any, **kwargs: Any) -> FakeSnapshotClient:
        return fake_snapshot

    monkeypatch.setattr("lookout.adapters.ring_native.RingSnapshotClient", factory)
    adapter = _adapter(snapshot_rest=True)

    assert adapter._snapshot_client_or_none() is fake_snapshot
    await adapter.close()

    assert fake_snapshot.closed is True


async def test_injected_snapshot_client_is_not_closed() -> None:
    """TR-17 follow-up: an injected client belongs to its caller."""
    fake_snapshot = FakeSnapshotClient()
    adapter = _adapter(snapshot_client=fake_snapshot)

    await adapter.close()

    assert fake_snapshot.closed is False


def test_snapshot_ref_accepts_snake_case_aliases() -> None:
    """The pinned aliases tolerate snake_case and alternate field names."""
    ref = RingSnapshotRef.model_validate(
        {
            "snapshot_url": SIGNED_URL,
            "snapshot_id": "synthetic-snapshot-0002",
            "fileType": "image/jpeg",
            "ttl": 60,
        }
    )

    assert ref.url == SIGNED_URL
    assert ref.snapshot_id == "synthetic-snapshot-0002"
    assert ref.content_type == "image/jpeg"
    assert ref.expires_in == 60


async def test_capture_snapshot_bytes_returns_jpeg_without_temp_file(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """TR-11: the bytes lane returns a validated JPEG and writes no temp path."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    manager = FakeStreamManager()
    adapter = _adapter(manager=manager, snapshot_rest=False)

    content = await adapter.capture_snapshot_bytes("front_door")

    assert content == JPEG
    assert manager.frame_calls == ["front_door"]
    assert list(tmp_path.iterdir()) == []
