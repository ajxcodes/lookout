"""Playwright E2E browser tests for Standalone Lookout deployment."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

pytestmark = pytest.mark.e2e


def test_standalone_onboarding_wizard_redirect_and_finalization(
    page: Page, unconfigured_server: dict[str, Any], tmp_path: Path
) -> None:
    """TR-7: Verify unconfigured app redirects to /setup, completes wizard, and launches viewer."""
    base_url = unconfigured_server["standalone_base_url"]
    page.goto(base_url)

    # Automatically redirected to /setup with step 1 visible
    expect(page.locator("#step-1")).to_be_visible()
    assert "/setup" in page.url and page.locator("#step-1").is_visible()

    # Step 1: AI Inference Provider. The e2e environment has no ONNX model, so
    # the real local_edge probe correctly reports unavailable; stub the probe to
    # keep the wizard flow covered while provider truth lives in unit tests.
    page.route(
        "**/api/setup/test-ai",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "ok", "provider": "local_edge", "message": "stubbed"}),
        ),
    )
    # The notification probe is honest now (#207): CI has no ntfy server, so the
    # destination is filled explicitly and the delivery ping is stubbed to a
    # success.
    page.route(
        "**/api/setup/test-notification",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"sent": True, "message": "Notification ping sent successfully"}),
        ),
    )
    page.locator("#ai-provider").select_option("local_edge")
    page.locator("#btn-test-ai").click()
    expect(page.locator("#ai-status-pill.success")).to_be_visible(timeout=5000)
    page.locator("#btn-next").click()

    # Step 2: Camera Feed Ingestion
    expect(page.locator("#step-2")).to_be_visible()
    page.locator("#cam-id").fill("porch-cam")
    page.locator("#cam-name").fill("Porch Camera")
    page.locator("#cam-url").fill("rtsp://localhost:8554/test_porch")
    page.locator("#btn-test-cam").click()
    expect(page.locator("#cam-status-pill.success")).to_be_visible(timeout=5000)
    page.locator("#btn-add-cam").click()
    page.locator("#btn-next").click()

    # Step 3: Household & Face Gallery
    expect(page.locator("#step-3")).to_be_visible()
    page.locator("#resident-name").fill("Alice")
    page.locator("#resident-id").fill("alice")

    dummy_face = tmp_path / "alice.jpg"
    dummy_face.write_bytes(b"dummy-face-bytes")
    page.set_input_files("#setup-face-file", str(dummy_face))
    expect(page.locator("#face-upload-status")).to_contain_text("Uploaded", timeout=5000)
    page.locator("#btn-next").click()

    # Step 4: Notifications & Webhooks
    expect(page.locator("#step-4")).to_be_visible()
    page.locator("#notif-dest").fill("http://ntfy.local:8089/cameras")
    page.locator("#btn-test-notif").click()
    expect(page.locator("#notif-status-pill.success")).to_be_visible(timeout=5000)
    page.locator("#btn-next").click()

    # Step 5: Review & Finalize
    expect(page.locator("#step-5")).to_be_visible()
    expect(page.locator("#setup-review")).to_be_visible()
    assert page.locator("#setup-review").inner_text().strip()
    page.locator("#btn-finalize").click()

    # Verify transition back to main viewer
    page.wait_for_url(f"{base_url}/", timeout=10000)
    expect(page.locator(".brand-logo")).to_be_visible()


def test_standalone_dashboard_camera_switcher_and_timeline(
    page: Page, standalone_base_url: str
) -> None:
    """TR-8: Verify camera switcher chips, badges, multi-selection, and timeline."""
    page.goto(standalone_base_url)

    expect(page.locator(".brand-logo")).to_be_visible()
    expect(page.locator(".camera-chip").first).to_be_visible()
    expect(page.locator(".event-card").first).to_be_visible()

    # In Grid mode, timeline shows all events
    expect(page.locator(".event-card")).to_have_count(2)

    # Provider badges live in the Cameras menu; chips stay compact.
    page.locator("#cameras-menu-btn").click()
    expect(page.locator(".cameras-menu-item .badge-provider").first).to_be_visible()
    badge_texts = page.locator(".cameras-menu-item .badge-provider").all_text_contents()
    assert any("Generic" in t for t in badge_texts)
    assert any("Ring" in t for t in badge_texts)
    page.locator("#cameras-menu-btn").click()
    expect(page.locator("#cameras-menu")).to_be_hidden()

    # Multi-selection filters grid tiles
    expect(page.locator(".camera-grid-tile")).to_have_count(2)
    # Clicking a camera chip in grid mode toggles its selection off
    page.locator(".camera-chip").first.click()
    expect(page.locator(".camera-grid-tile")).to_have_count(1)
    # Clicking it again toggles it back on
    page.locator(".camera-chip").first.click()
    expect(page.locator(".camera-grid-tile")).to_have_count(2)


def test_standalone_event_playback_and_canvas(page: Page, standalone_base_url: str) -> None:
    """TR-9: Verify event card click loads video player, tag, and visualizer."""
    page.goto(standalone_base_url)

    expect(page.locator(".event-card").first).to_be_visible()
    # Ensure .event-camera-tag is rendered
    expect(page.locator(".event-camera-tag").first).to_be_visible()

    # Click first event card to play
    page.locator(".event-card").first.click()

    # A silent event now auto-collapses the acoustic panel, so reveal Audio
    # explicitly through the header-anchored Display popover.
    page.locator("#display-menu-btn").click()
    page.locator("#acoustic-mode-below").click()
    page.locator("#display-menu-btn").click()

    expect(page.locator("#event-video")).to_be_visible()
    expect(page.locator("#acoustic-canvas")).to_be_visible()
    expect(page.locator("#focus-ai-details-card")).to_be_visible()

    assert (
        page.locator("#event-video").is_visible()
        and page.locator("#acoustic-canvas").is_visible()
        and page.locator(".event-camera-tag").first.is_visible()
    )


def test_standalone_sse_realtime_event_push(page: Page, standalone_base_url: str) -> None:
    """TR-10: Verify real-time SSE stream prepends newly ingested event dynamically."""
    page.goto(standalone_base_url)
    expect(page.locator(".event-card").first).to_be_visible()

    # Broadcast event via trigger API
    with httpx.Client() as client:
        res = client.post(
            f"{standalone_base_url}/api/v1/events/trigger",
            json={
                "camera_id": "front-porch",
                "summary": "Realtime live test event push",
            },
        )
        assert res.status_code == 200
        live_event_id = res.json()["event_id"]

    # Verify new event card appears dynamically without full page reload
    event_locator = page.locator(f'[data-event-id="{live_event_id}"]')
    expect(event_locator).to_be_visible(timeout=8000)
    assert page.locator(f'[data-event-id="{live_event_id}"]').is_visible()


def test_standalone_resident_face_enrollment_modal(
    page: Page, standalone_base_url: str, tmp_path: Path
) -> None:
    """TR-11: Verify settings modal opens, lists faces, and allows new face photo enrollment."""
    page.goto(standalone_base_url)

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="face-gallery"]').click()

    # Seed face photo upload
    test_face = tmp_path / "enrolled_face.jpg"
    test_face.write_bytes(b"mock-face-bytes")
    page.set_input_files("#face-file-input", str(test_face))

    expect(page.locator(".face-card").first).to_be_visible(timeout=5000)
    assert page.locator("#settings-modal").is_visible() and page.locator(".face-card").count() >= 1


def test_standalone_sidecar_2fa_modal_interaction(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-17: Verify the real-auth credential flow opens the one-time-code 2FA modal.

    The wizard collects real provider credentials in ``#modal-credentials`` before
    issuing tokens, then branches on the backend's response. Login is intercepted at
    the browser layer so the spec stays hermetic: fake credentials must never reach
    ``auth-prod.api.wyze.com``, where they would now produce a 400 instead of the old
    fabricated ``2fa_required`` challenge.
    """
    base_url = unconfigured_server["standalone_base_url"]

    # Mutable so the same handler can serve the success and failure phases.
    login_response: dict[str, Any] = {
        "status_code": 200,
        "payload": {
            "status": "2fa_required",
            "provider": "wyze",
            "session_id": "e2e-session",
            "method": "email",
            "message": "Wyze emailed a code. Enter it below.",
            "email": None,
            "phone": None,
            "details": None,
        },
    }

    def fulfill_login(route: Any) -> None:
        route.fulfill(
            status=login_response["status_code"],
            content_type="application/json",
            body=json.dumps(login_response["payload"]),
        )

    page.route("**/api/auth/wyze/login", fulfill_login)

    page.goto(f"{base_url}/setup")

    expect(page.locator("#step-1")).to_be_visible()
    page.locator("#btn-next").click()

    # Step 2: Cameras & Sidecars
    expect(page.locator("#step-2")).to_be_visible()
    expect(page.locator("#card-provider-wyze")).to_be_visible()
    page.locator("#btn-auth-wyze").click()

    # Real-auth flow: the credential modal opens first (no tokens are issued yet).
    expect(page.locator("#modal-credentials")).to_be_visible(timeout=5000)
    page.locator("#cred-email").fill("wyze-e2e@example.com")
    page.locator("#cred-password").fill("fake-password")
    page.locator("#cred-api-id").fill("e2e-developer-key-id")
    page.locator("#cred-api-key").fill("e2e-developer-api-key")
    page.locator("#btn-cred-submit").click()

    # A 2fa_required response opens the one-time-code modal.
    expect(page.locator("#modal-2fa")).to_be_visible(timeout=5000)
    expect(page.locator("#btn-verify-2fa")).to_be_visible(timeout=5000)
    expect(page.locator("#modal-2fa-desc")).to_contain_text("emailed a code")
    assert page.locator("#modal-2fa").is_visible() and page.locator("#btn-verify-2fa").is_visible()

    # The developer API fields live in the credential modal, never the 2FA modal,
    # which asks only for a one-time code and must not collect a TOTP secret.
    expect(page.locator("#code-2fa")).to_be_visible()
    expect(page.locator("#modal-2fa #cred-totp")).to_have_count(0)
    expect(page.locator("#modal-2fa #cred-api-key")).to_have_count(0)
    expect(page.locator("#modal-2fa #cred-api-id")).to_have_count(0)
    expect(page.locator("#modal-2fa input[type='password']")).to_have_count(0)

    # Close the modal so no pending 2FA state leaks to other tests.
    page.locator("#modal-2fa-close").click()
    expect(page.locator("#modal-2fa")).to_be_hidden(timeout=5000)

    # A failed login surfaces the provider message instead of fabricating a challenge.
    login_response["status_code"] = 400
    login_response["payload"] = {
        "status": "error",
        "provider": "wyze",
        "message": (
            "Wyze rejected the login (HTTP 400, errorCode 1000): "
            "Invalid User Name or Password. Check the Wyze email/password and the "
            "Developer API Key ID and API Key copied from the Wyze Developer Console."
        ),
    }

    page.locator("#btn-auth-wyze").click()
    expect(page.locator("#modal-credentials")).to_be_visible(timeout=5000)
    page.locator("#cred-email").fill("wyze-e2e@example.com")
    page.locator("#cred-password").fill("fake-password")
    page.locator("#cred-api-id").fill("e2e-developer-key-id")
    page.locator("#cred-api-key").fill("e2e-developer-api-key")
    page.locator("#btn-cred-submit").click()

    expect(page.locator("#cred-status")).to_contain_text("Developer API Key ID", timeout=5000)
    expect(page.locator("#modal-2fa")).to_be_hidden()


def test_setup_provider_cards_expose_rotate_controls(
    page: Page,
    unconfigured_server: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TR-5 (AC1/AC2): provider cards are state-aware, not a fixed five-action block.

    A disconnected provider offers exactly one ``Connect`` action. Connected
    providers promote ``Test`` and ``Adopt Stream`` and tuck the destructive
    ``Rotate credentials`` / ``Log out`` actions into the More disclosure.
    """
    # The credential probe reads ``data/sidecars`` relative to the process cwd.
    # Run from an empty directory so residue from earlier tests cannot make this
    # "unconfigured" server look pre-authenticated.
    monkeypatch.chdir(tmp_path)

    base_url = unconfigured_server["standalone_base_url"]
    page.goto(f"{base_url}/setup")
    expect(page.locator("#step-1")).to_be_visible()
    page.locator("#btn-next").click()

    # Unconfigured: one Connect per card, and the connected-only controls are
    # neither rendered nor hidden inside a menu.
    for pid in ("wyze", "ring"):
        card = page.locator(f"#card-provider-{pid}")
        expect(card).to_be_visible(timeout=5000)

        connect = card.locator(f"#btn-auth-{pid}")
        expect(connect).to_be_visible()
        expect(connect).to_have_text("Connect")
        expect(card.locator(".provider-auth-card-actions button")).to_have_count(1)

        expect(card.locator("details.provider-auth-card-menu")).to_have_count(0)
        for action in ("test", "adopt", "rotate", "logout"):
            expect(card.locator(f"#btn-{action}-{pid}")).to_have_count(0)

    # Connected scenario: stub the per-provider status so the state-aware card
    # renders its connected action hierarchy without touching real credentials.
    def fulfill_authenticated_status(route: Any) -> None:
        provider = route.request.url.rsplit("/", 2)[-2]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"provider": provider, "status": "authenticated"}),
        )

    page.route("**/api/auth/*/status", fulfill_authenticated_status)

    # Step back and forward instead of reloading: re-entering step 2 re-runs the
    # provider status fetch, now against the authenticated stub.
    page.locator("#btn-prev").click()
    expect(page.locator("#step-1")).to_be_visible()
    page.locator("#btn-next").click()
    expect(page.locator("#step-2")).to_be_visible()

    for pid in ("wyze", "ring"):
        card = page.locator(f"#card-provider-{pid}")
        expect(card).to_be_visible(timeout=5000)
        expect(card.locator(f"#badge-{pid}-status")).to_have_text("Connected (Authenticated)")

        test_button = card.locator(f"#btn-test-{pid}")
        adopt_button = card.locator(f"#btn-adopt-{pid}")
        expect(test_button).to_be_visible()
        expect(test_button).to_have_text("Test")
        expect(adopt_button).to_be_visible()
        expect(adopt_button).to_have_text("Adopt Stream")
        # The primary/secondary actions are not buried inside the disclosure.
        expect(card.locator(f"details.provider-auth-card-menu #btn-test-{pid}")).to_have_count(0)
        expect(card.locator(f"details.provider-auth-card-menu #btn-adopt-{pid}")).to_have_count(0)
        expect(card.locator(f"#btn-auth-{pid}")).to_have_count(0)

        rotate = card.locator(f"#btn-rotate-{pid}")
        logout = card.locator(f"#btn-logout-{pid}")
        expect(rotate).to_be_hidden()
        expect(logout).to_be_hidden()

        # The collapsed More menu is the only route to Rotate/Log out; expanding
        # it proves both actions are real, labelled, clickable controls.
        toggle = card.locator(
            "details.provider-auth-card-menu summary.provider-auth-card-menu-toggle"
        )
        expect(toggle).to_be_visible()
        expect(toggle).to_have_text("More")
        toggle.click()
        expect(rotate).to_be_visible()
        expect(rotate).to_have_text("Rotate credentials")
        expect(logout).to_be_visible()
        expect(logout).to_have_text("Log out")
        # Collapse again so the next card starts from a clean menu state.
        toggle.click()
        expect(rotate).to_be_hidden()

    # Rotate is the forced-credential flow: it must open the modal in rotate mode.
    page.locator("#card-provider-wyze .provider-auth-card-menu-toggle").click()
    page.locator("#btn-rotate-wyze").click()
    expect(page.locator("#modal-credentials")).to_be_visible(timeout=5000)
    expect(page.locator("#cred-title")).to_have_text("Rotate WYZE credentials")
    page.locator("#btn-cred-cancel").click()
    expect(page.locator("#modal-credentials")).to_be_hidden()


def _assert_capture_menu_usable(tile: Locator, menu: Locator, labels: tuple[str, ...]) -> None:
    """Prove a tile menu opens inside the tile and its items are clickable.

    ``to_be_visible()`` ignores ancestor overflow clipping, which is how the
    first cut of issue #192 shipped a ``📸 Snapshot`` item clipped above the
    tile. The bounding-box check catches out-of-tile geometry and the trial
    click proves the item receives pointer events at its centre.
    """
    tile_box = tile.bounding_box()
    menu_box = menu.bounding_box()
    assert tile_box is not None and menu_box is not None
    assert menu_box["x"] >= tile_box["x"], (menu_box, tile_box)
    assert menu_box["y"] >= tile_box["y"], (menu_box, tile_box)
    assert menu_box["x"] + menu_box["width"] <= tile_box["x"] + tile_box["width"] + 0.5, (
        menu_box,
        tile_box,
    )
    assert menu_box["y"] + menu_box["height"] <= tile_box["y"] + tile_box["height"] + 0.5, (
        menu_box,
        tile_box,
    )
    for label in labels:
        item = menu.locator(".tile-menu-item", has_text=label)
        expect(item).to_be_visible()
        expect(item).to_be_in_viewport()
        item.click(trial=True)


def test_standalone_ptz_controls_gated_on_ptz_enabled(page: Page, standalone_base_url: str) -> None:
    """Verify PTZ controls render only for ptz_enabled cameras."""
    page.goto(standalone_base_url)

    expect(page.locator(".brand-logo")).to_be_visible()

    # Issue #192 replaces the old always-visible emoji strip with one per-tile
    # "⋯" menu. The menu is hidden until opened, and PTZ actions (including
    # "⏹ Stop") live inside a .tile-ptz-panel that only renders for PTZ cameras.
    # Backyard camera is ptz_enabled -> opening its menu exposes the PTZ panel.
    backyard_tile = page.locator('.camera-grid-tile[data-camera-id="backyard"]')
    expect(backyard_tile).to_be_visible()
    backyard_tile.locator(".tile-menu-btn").click()
    backyard_menu = backyard_tile.locator(".tile-menu")
    expect(backyard_menu).to_be_visible()
    # The menu must open fully inside the tile, not above it, and every action
    # (capture + PTZ stop) must be clickable where it is painted.
    expect(backyard_menu.locator(".tile-ptz-panel")).to_be_visible()
    _assert_capture_menu_usable(
        backyard_tile, backyard_menu, ("📸 Snapshot", "⏺ Record clip", "⏹ Stop")
    )

    # Front-porch camera is NOT ptz_enabled -> opening its menu shows the shared
    # capture items but structurally no PTZ panel and no stop item.
    front_tile = page.locator('.camera-grid-tile[data-camera-id="front-porch"]')
    expect(front_tile).to_be_visible()
    front_tile.locator(".tile-menu-btn").click()
    front_menu = front_tile.locator(".tile-menu")
    expect(front_menu).to_be_visible()
    # Only one tile menu may be open at a time.
    expect(backyard_menu).to_be_hidden()
    expect(backyard_tile.locator(".tile-menu-btn")).to_have_attribute("aria-expanded", "false")
    expect(front_menu.locator(".tile-ptz-panel")).to_have_count(0)
    expect(front_menu.locator(".tile-menu-item", has_text="⏹")).to_have_count(0)
    _assert_capture_menu_usable(front_tile, front_menu, ("📸 Snapshot", "⏺ Record clip"))
