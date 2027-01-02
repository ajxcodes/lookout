"""Dual Companion App + Web ntfy links and persisted companion link mode (#346)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.ntfy import NtfyDispatcher
from lookout.adapters.web.app import _build_notification, create_app
from lookout.config.schema import LookoutConfig, NotificationTargetConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel


class _CaptureClient:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.calls: list[dict[str, str]] = []

    async def post(
        self, url: str, *, content: str = "", headers: dict[str, str] | None = None, **kwargs: Any
    ) -> Any:
        captured = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.headers = captured
        self.calls.append(captured)

        class _Response:
            status_code = 200

        return _Response()


def _config(**kwargs: Any) -> LookoutConfig:
    return LookoutConfig(
        notification_targets=[
            NotificationTargetConfig(
                name="ntfy",
                target_type="ntfy",
                destination="https://ntfy.example.com/lookout",
            )
        ],
        **kwargs,
    )


def _event(event_id: str = "evt-1", **kwargs: Any) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person detected",
        **kwargs,
    )


def _dispatch(dispatcher: NtfyDispatcher, event: CameraEvent) -> dict[str, str]:
    client = _CaptureClient()
    dispatcher._client = client  # type: ignore[assignment]
    assert asyncio.run(dispatcher.send_notification(event)) is True
    return client.headers


def test_dual_companion_and_web_links_emitted_simultaneously() -> None:
    """TR-9: both homeassistant:// and web actions/attach are emitted together."""
    cfg = _config(
        home_assistant_url="https://ha.example.com",
        public_url="https://lookout.example.com",
    )
    dispatcher, _, _ = _build_notification(cfg)
    assert dispatcher is not None

    headers = _dispatch(
        dispatcher,
        _event(gif_url="/media/events/cam1_evt-1.gif"),
    )

    combined = headers.get("click", "") + " " + headers.get("actions", "")
    assert "homeassistant://navigate/" in combined
    assert "https://lookout.example.com/events/evt-1" in headers.get("actions", "")
    actions = headers.get("actions", "")
    assert "View in App" in actions and "Live in App" in actions
    assert "Open in Browser" in actions
    assert len(actions.split("; ")) <= 3
    assert headers.get("attach") == "https://lookout.example.com/media/events/cam1_evt-1.gif"
    assert "localhost" not in combined


def test_companion_link_mode_disabled_falls_back_to_web_links() -> None:
    """TR-10: companion_app_links=False yields web-only click/actions."""
    cfg = _config(
        home_assistant_url="https://ha.example.com",
        public_url="https://lookout.example.com",
        companion_app_links=False,
    )
    dispatcher, _, _ = _build_notification(cfg)
    assert dispatcher is not None
    assert dispatcher.use_companion_app is False

    headers = _dispatch(dispatcher, _event())

    assert headers["click"] == "https://lookout.example.com/events/evt-1"
    actions = headers["actions"]
    assert "view, View Event, https://lookout.example.com/events/evt-1" in actions
    assert "view, Live Stream, https://lookout.example.com/cameras/cam1/live" in actions
    assert "homeassistant://" not in actions + headers["click"]


def test_public_url_gif_attachment_and_links_without_ha() -> None:
    """TR-11: public URL alone attaches a GIF and emits web links only."""
    cfg = _config(public_url="https://lookout.example.com")
    dispatcher, _, _ = _build_notification(cfg)
    assert dispatcher is not None

    headers = _dispatch(dispatcher, _event("evt.gif", gif_url="/media/events/evt.gif"))

    assert headers["attach"] == "https://lookout.example.com/media/events/evt.gif"
    assert headers["filename"] == "evt.gif"
    assert headers["click"] == "https://lookout.example.com/events/evt.gif"
    assert "view, View Event, https://lookout.example.com/events/evt.gif" in headers["actions"]
    assert "view, Live Stream, https://lookout.example.com/cameras/cam1/live" in headers["actions"]
    assert "homeassistant://" not in headers["click"] + headers["actions"]


def test_settings_links_toggle_persists_companion_mode_and_rebinds(tmp_path: Path) -> None:
    """TR-12: companion_app_links persists with comments and rebinds the dispatcher."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "# keep me\n"
        "system_name: Smoke\n"
        "public_url: https://lookout.example.com\n"
        "home_assistant_url: https://ha.example.com\n"
        "notification_targets:\n"
        "  - name: ntfy-smoke\n"
        "    target_type: ntfy\n"
        "    destination: https://ntfy.example.com/lookout\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    with TestClient(app) as client:
        res = client.put("/api/settings/links", json={"companion_app_links": False})
        assert res.status_code == 200, res.text
        text = config_path.read_text(encoding="utf-8")
        assert "# keep me" in text
        assert "companion_app_links: false" in text
        loaded = yaml.safe_load(text)
        assert loaded["public_url"] == "https://lookout.example.com"
        assert loaded["companion_app_links"] is False
        assert app.state.notification_runtime.dispatcher.use_companion_app is False
        snapshot = client.get("/api/settings/links").json()
        assert snapshot["companion_app_links"] is False
        assert snapshot["companion_app_available"] is True

        res2 = client.put("/api/settings/links", json={"companion_app_links": True})
        assert res2.status_code == 200, res2.text
        assert app.state.notification_runtime.dispatcher.use_companion_app is True
        assert client.get("/api/settings/links").json()["companion_app_links"] is True

        before = config_path.read_bytes()
        invalid = client.put("/api/settings/links", json={"public_url": "ftp://bad.example.com"})
        assert invalid.status_code == 422
        assert config_path.read_bytes() == before
