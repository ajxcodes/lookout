"""Tests for the configurable public URL used in notification and media links."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.ntfy import NtfyDispatcher
from lookout.adapters.web.app import (
    _build_notification,
    _build_notification_runtime,
    create_app,
)
from lookout.config.deep_links import get_deep_link_base
from lookout.config.schema import (
    HomeAssistantConfig,
    LookoutConfig,
    NotificationTargetConfig,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

_STATIC_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static"


class _FakeResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code


class _CaptureClient:
    """Record every ntfy POST without touching the network."""

    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.calls: list[dict[str, Any]] = []

    async def post(
        self, url: str, *, content: str = "", headers: dict[str, str] | None = None, **kwargs: Any
    ) -> _FakeResponse:
        self.calls.append(
            {
                "url": str(url),
                "content": content,
                "headers": {str(k).lower(): str(v) for k, v in (headers or {}).items()},
            }
        )
        return _FakeResponse(self.status_code)

    @property
    def headers(self) -> dict[str, str]:
        assert self.calls, "no ntfy request was captured"
        return self.calls[0]["headers"]


def _event(event_id: str = "evt-1") -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person detected at cam1",
        snapshot_uri="/media/smoke.jpg",
    )


def _ntfy_config(**kwargs: Any) -> LookoutConfig:
    return LookoutConfig(
        notification_targets=[
            NotificationTargetConfig(
                name="ntfy-cameras",
                target_type="ntfy",
                destination="http://ntfy.local:8089/cameras",
            )
        ],
        **kwargs,
    )


def test_public_url_normalises_and_rejects_non_http_values() -> None:
    """TR-1: the schema stores one clean base and rejects anything unusable."""
    assert (
        LookoutConfig(public_url="https://lookout.example.com/").public_url
        == "https://lookout.example.com"
    )
    for invalid in (
        "ftp://lookout.example.com",
        "localhost:8000",
        "lookout.example.com",
        "https://lookout.example.com/?a=1",
    ):
        with pytest.raises(ValidationError):
            LookoutConfig(public_url=invalid)


def test_ntfy_dispatch_uses_public_url_and_never_localhost() -> None:
    """TR-2: a real dispatch links and attaches through the configured base."""
    dispatcher, _, _ = _build_notification(_ntfy_config(public_url="https://lookout.example.com"))
    assert dispatcher is not None
    client = _CaptureClient()
    dispatcher._client = client  # type: ignore[assignment]

    assert asyncio.run(dispatcher.send_notification(event=_event())) is True
    captured = client.headers
    assert captured["click"] == "https://lookout.example.com/events/evt-1"
    assert captured["attach"] == "https://lookout.example.com/media/smoke.jpg"
    assert "localhost:8000" not in captured["actions"] + captured["click"]


def test_ntfy_dispatch_omits_links_without_a_base() -> None:
    """TR-3: without a base the event still delivers, just without links."""
    dispatcher = NtfyDispatcher(destination="http://ntfy.local:8089/cameras")
    client = _CaptureClient()
    dispatcher._client = client  # type: ignore[assignment]

    assert asyncio.run(dispatcher.send_notification(event=_event())) is True
    captured = client.headers
    assert "click" not in captured
    assert "actions" not in captured
    assert "attach" not in captured


def _configured_client(tmp_path: Path, config: LookoutConfig | None) -> TestClient:
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "config.yaml",
    )
    return TestClient(app)


def test_setup_test_ping_uses_configured_public_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-4: the setup ping previews the configured public base."""
    client = _configured_client(tmp_path, LookoutConfig(public_url="https://lookout.example.com"))
    captured: dict[str, str] = {}

    async def fake_post(self: httpx.AsyncClient, url: str, *args: Any, **kwargs: Any) -> Any:
        headers = kwargs.get("headers") or {}
        captured.update({str(k).lower(): str(v) for k, v in headers.items()})
        return _FakeResponse(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={"target_type": "ntfy", "destination": "http://ntfy.local:8089/cameras"},
    )

    assert response.status_code == 200
    body = response.json()
    assert captured["click"] == "https://lookout.example.com"
    assert "https://lookout.example.com" in captured["actions"]
    assert "localhost:8000" not in str(captured)
    assert body["deep_link_base"] == "https://lookout.example.com"


def test_setup_test_ping_uses_typed_public_url_when_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-5: a URL typed but not yet saved is reflected in the ping."""
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "missing.yaml",
    )
    client = TestClient(app)
    captured: dict[str, str] = {}

    async def fake_post(self: httpx.AsyncClient, url: str, *args: Any, **kwargs: Any) -> Any:
        headers = kwargs.get("headers") or {}
        captured.update({str(k).lower(): str(v) for k, v in headers.items()})
        return _FakeResponse(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={
            "target_type": "ntfy",
            "destination": "http://ntfy.local:8089/cameras",
            "public_url": "https://phone.example.com/",
        },
    )

    assert response.status_code == 200
    assert captured["click"] == "https://phone.example.com"
    assert "localhost:8000" not in captured["click"]


def test_setup_test_ping_omits_click_without_any_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-6: no configured or typed base still delivers, without link headers."""
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "missing.yaml",
    )
    client = TestClient(app)
    captured: dict[str, str] = {}

    async def fake_post(self: httpx.AsyncClient, url: str, *args: Any, **kwargs: Any) -> Any:
        headers = kwargs.get("headers") or {}
        captured.update({str(k).lower(): str(v) for k, v in headers.items()})
        return _FakeResponse(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={"target_type": "ntfy", "destination": "http://ntfy.local:8089/cameras"},
    )

    body = response.json()
    assert "click" not in captured
    assert "actions" not in captured
    assert body["sent"] is True
    assert body["status_code"] == 200


def _write_links_config(tmp_path: Path) -> tuple[TestClient, Path, Any]:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "# keep me\n"
        "system_name: Smoke\n"
        "public_url: null\n"
        "notification_targets:\n"
        "  - name: ntfy-smoke\n"
        "    target_type: ntfy\n"
        "    destination: http://ntfy.local:8089/cameras\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    return TestClient(app), config_path, app


def test_settings_links_endpoint_persists_public_url_and_rebinds(tmp_path: Path) -> None:
    """TR-7: the Settings save persists only public_url and rebinds links."""
    client, config_path, app = _write_links_config(tmp_path)

    response = client.put(
        "/api/settings/links", json={"public_url": "https://lookout.example.com/"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deep_link_base"] == "https://lookout.example.com"
    text = config_path.read_text(encoding="utf-8")
    assert "# keep me" in text
    assert yaml.safe_load(text)["public_url"] == "https://lookout.example.com"
    assert (
        app.state.notification_runtime.dispatcher.deep_link_base_url
        == "https://lookout.example.com"
    )


def test_settings_links_endpoint_rejects_non_http_url(tmp_path: Path) -> None:
    """TR-8: an invalid scheme is refused before the file is touched."""
    client, config_path, _ = _write_links_config(tmp_path)
    before = config_path.read_bytes()

    response = client.put("/api/settings/links", json={"public_url": "ftp://lookout.example.com"})

    assert response.status_code == 422
    assert config_path.read_bytes() == before


def test_notification_runtime_reports_link_base_state() -> None:
    """TR-9: health reports the effective base without degrading delivery."""
    configured = _build_notification_runtime(
        LookoutConfig(public_url="https://lookout.example.com")
    )
    assert configured is not None
    status = configured.status()
    assert status["deep_link_base"] == "https://lookout.example.com"
    assert status["links_configured"] is True
    assert status["reasons"] == []

    unconfigured = _build_notification_runtime(LookoutConfig())
    assert unconfigured is not None
    status = unconfigured.status()
    assert status["deep_link_base"] is None
    assert status["links_configured"] is False


def test_settings_and_wizard_expose_public_url() -> None:
    """TR-10: both operator surfaces render the new field."""
    index_html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    settings_js = (_STATIC_DIR / "js/components/settings-modal.js").read_text(encoding="utf-8")
    setup_html = (_STATIC_DIR / "setup.html").read_text(encoding="utf-8")
    wizard_js = (_STATIC_DIR / "js/setup-wizard.js").read_text(encoding="utf-8")

    assert 'id="setting-public-url"' in index_html
    assert "api/settings/links" in settings_js
    assert 'id="notif-public-url"' in setup_html
    assert "configData.public_url" in wizard_js


def test_deep_link_override_keeps_home_assistant_precedence() -> None:
    """TR-11: ingress still wins over a typed/configured public URL."""
    config = LookoutConfig(
        home_assistant=HomeAssistantConfig(
            ingress_url="https://ha.example.com/api/hassio_ingress/abc"
        ),
        public_url="https://lookout.example.com",
    )

    assert (
        get_deep_link_base(config, public_url_override="https://typed.example.com")
        == "https://ha.example.com/api/hassio_ingress/abc"
    )
