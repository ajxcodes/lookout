"""Playwright E2E coverage for the setup-wizard correctness and polish pass (#207)."""

import json
import re
from typing import Any

import pytest
from playwright.sync_api import Locator, Page, expect

pytestmark = pytest.mark.e2e


def _open_step(page: Page, base_url: str, step: int) -> None:
    page.goto(f"{base_url}/setup")
    expect(page.locator("#step-1")).to_be_visible()
    for _ in range(step - 1):
        page.locator("#btn-next").click()
    expect(page.locator(f"#step-{step}")).to_be_visible()


def _assert_inside(child: Locator, parent: Locator, tolerance: float = 0.5) -> None:
    child_box = child.bounding_box()
    parent_box = parent.bounding_box()
    assert child_box is not None and parent_box is not None
    assert child_box["x"] >= parent_box["x"] - tolerance, (child_box, parent_box)
    assert (
        child_box["x"] + child_box["width"] <= parent_box["x"] + parent_box["width"] + tolerance
    ), (child_box, parent_box)


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (360, 740)])
def test_each_step_opens_at_top_and_footer_stays_reachable(
    page: Page, unconfigured_server: dict[str, Any], width: int, height: int
) -> None:
    """TR-1: every step opens at scrollTop 0 with the footer inside the viewport."""
    base_url = unconfigured_server["standalone_base_url"]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{base_url}/setup")
    expect(page.locator("#step-1")).to_be_visible()

    for step in range(1, 5):
        page.eval_on_selector("#setup-main", "el => { el.scrollTop = el.scrollHeight; }")
        page.locator("#btn-next").click()
        expect(page.locator(f"#step-{step + 1}")).to_be_visible()

        assert page.eval_on_selector("#setup-main", "el => el.scrollTop") == 0
        assert page.evaluate("() => window.scrollY") == 0

        footer = page.locator(".setup-footer").bounding_box()
        assert footer is not None
        assert footer["y"] + footer["height"] <= height + 0.5, footer


def test_resumed_draft_opens_at_the_top(page: Page, unconfigured_server: dict[str, Any]) -> None:
    """TR-1: a draft that resumes on a later step still opens at the top."""
    base_url = unconfigured_server["standalone_base_url"]
    # Seed the draft before the page script runs. Seeding it from a loaded page
    # and reloading would let pagehide's saveProgress overwrite it.
    page.add_init_script(
        """
        try {
          window.sessionStorage.setItem("lookout.setupWizard.draft.v2.onboarding",
            JSON.stringify({
              version: 2,
              source: "onboarding",
              currentStep: 4,
              configData: {},
              dirty: {},
              formValues: {},
              savedAt: Date.now(),
            }));
        } catch (error) {
          // about:blank has an opaque origin; the real document does not.
        }
        """
    )
    page.goto(f"{base_url}/setup")

    expect(page.locator("#step-4")).to_be_visible()
    assert page.eval_on_selector("#setup-main", "el => el.scrollTop") == 0


def test_stepper_buttons_navigate_and_announce_the_current_step(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-2: the stepper navigates, marks aria-current and announces the step."""
    base_url = unconfigured_server["standalone_base_url"]
    _open_step(page, base_url, 2)

    page.locator('.step-indicator[data-step="4"]').click()
    expect(page.locator("#step-4")).to_be_visible()
    assert page.get_attribute('.step-indicator[data-step="4"]', "aria-current") == "step"
    assert page.get_attribute('.step-indicator[data-step="2"]', "aria-current") is None
    expect(page.locator("#step-announcement")).to_contain_text("Step 4 of 5")

    page.locator('.step-indicator[data-step="1"]').click()
    expect(page.locator("#step-1")).to_be_visible()
    assert page.get_attribute('.step-indicator[data-step="1"]', "aria-current") == "step"
    expect(page.locator("#step-announcement")).to_contain_text("Step 1 of 5")


def test_provider_selection_shows_only_relevant_fields(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-3: each provider shows only its own fields and a visible note."""
    base_url = unconfigured_server["standalone_base_url"]
    _open_step(page, base_url, 1)

    page.select_option("#ai-provider", "ollama")
    expect(page.locator("#host-group")).to_be_visible()
    expect(page.locator("#key-group")).to_be_hidden()
    expect(page.locator("#model-group")).to_be_visible()
    assert page.text_content("#ai-provider-note").strip()

    for cloud in ("gemini", "opencode"):
        page.select_option("#ai-provider", cloud)
        expect(page.locator("#host-group")).to_be_hidden()
        expect(page.locator("#key-group")).to_be_visible()
        expect(page.locator("#model-group")).to_be_visible()
        assert page.text_content("#ai-provider-note").strip()

    page.select_option("#ai-provider", "local_edge")
    expect(page.locator("#host-group")).to_be_hidden()
    expect(page.locator("#key-group")).to_be_hidden()
    expect(page.locator("#model-group")).to_be_hidden()
    assert page.text_content("#ai-provider-note").strip()


def test_camera_form_reports_inline_required_and_scheme_errors(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-4: empty, bad-scheme and duplicate camera drafts report inline."""
    base_url = unconfigured_server["standalone_base_url"]
    _open_step(page, base_url, 2)

    page.locator("#btn-add-cam").click()
    expect(page.locator("#cam-id-error")).to_be_visible()
    assert page.get_attribute("#cam-id", "aria-invalid") == "true"
    expect(page.locator(".setup-camera-row")).to_have_count(0)

    page.locator("#cam-id").fill("porch")
    page.locator("#cam-url").fill("not-a-url")
    page.locator("#btn-add-cam").click()
    expect(page.locator("#cam-url-error")).to_be_visible()
    expect(page.locator("#cam-url-error")).to_contain_text("rtsp")
    expect(page.locator(".setup-camera-row")).to_have_count(0)

    page.locator("#cam-url").fill("rtsp://localhost:8554/porch")
    page.locator("#btn-add-cam").click()
    expect(page.locator(".setup-camera-row")).to_have_count(1)

    page.locator("#cam-id").fill("porch")
    page.locator("#cam-url").fill("rtsp://localhost:8554/other")
    page.locator("#btn-add-cam").click()
    expect(page.locator("#cam-id-error")).to_contain_text("already")
    expect(page.locator(".setup-camera-row")).to_have_count(1)


def test_face_upload_rejects_wrong_type_and_surfaces_http_error(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-5: unsupported files are rejected locally and server errors are inline."""
    base_url = unconfigured_server["standalone_base_url"]
    _open_step(page, base_url, 3)
    page.locator("#resident-name").fill("Alice")

    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    upload_requests: list[str] = []
    page.on(
        "request",
        lambda request: (
            upload_requests.append(request.url) if "/api/setup/upload-face" in request.url else None
        ),
    )

    page.set_input_files(
        "#setup-face-file",
        files=[{"name": "notes.txt", "mimeType": "text/plain", "buffer": b"not an image"}],
    )
    status = page.locator("#face-upload-status")
    expect(status).to_have_class(re.compile("is-error"))
    expect(status).to_contain_text("JPEG")
    assert upload_requests == []

    page.route(
        "**/api/setup/upload-face",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"detail": "Unsupported image payload"}),
        ),
    )
    page.set_input_files(
        "#setup-face-file",
        files=[{"name": "face.jpg", "mimeType": "image/jpeg", "buffer": b"tiny-jpeg-bytes"}],
    )
    expect(status).to_have_class(re.compile("is-error"))
    expect(status).to_contain_text("Unsupported image payload")
    assert "Uploaded" not in status.text_content()
    assert dialogs == []


def test_notification_failure_is_reported_inline(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-6: a failed notification test never claims the ping was delivered."""
    base_url = unconfigured_server["standalone_base_url"]

    ping_requests: list[dict[str, Any]] = []

    def fulfill_notification(route: Any) -> None:
        ping_requests.append(route.request.post_data_json)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"sent": False, "message": "Invalid notification destination"}),
        )

    page.route("**/api/setup/test-notification", fulfill_notification)
    _open_step(page, base_url, 4)
    # The wizard no longer seeds a hardcoded destination, so the client guard
    # only lets the ping through when the field is filled explicitly.
    page.locator("#notif-dest").fill("http://ntfy.local:8089/cameras")
    page.locator("#btn-test-notif").click()

    pill = page.locator("#notif-status-pill")
    expect(pill).to_have_class(re.compile("error"))
    expect(pill).to_contain_text("Invalid notification destination")
    assert "Ping Delivered" not in pill.text_content()
    assert ping_requests == [
        {
            "target_type": "ntfy",
            "destination": "http://ntfy.local:8089/cameras",
            "public_url": None,
        }
    ]


def test_admin_providers_panel_shows_loading_state_before_cards(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-7: the credentials-only surface paints a busy placeholder first."""
    base_url = unconfigured_server["standalone_base_url"]
    page.add_init_script(
        """
        const realFetch = window.fetch.bind(window);
        window.fetch = (input, init) => {
          const url = String(input && input.url ? input.url : input);
          if (url.includes("/api/providers")) {
            return new Promise((resolve) => {
              setTimeout(() => resolve(new Response(JSON.stringify({
                providers: [
                  { id: "wyze", display_name: "Wyze" },
                  { id: "ring", display_name: "Ring" }
                ]
              }), { status: 200, headers: { "Content-Type": "application/json" } })), 800);
            });
          }
          return realFetch(input, init);
        };
        """
    )
    page.goto(f"{base_url}/setup?source=admin")

    expect(page.locator("#auth-only-panel")).to_be_visible()
    panel = page.locator("#auth-only-providers-list")
    expect(panel).to_have_attribute("aria-busy", "true")
    expect(page.locator(".provider-auth-card-skeleton")).to_have_count(2)
    expect(page.locator(".provider-auth-loading-status")).to_contain_text("Loading providers")

    expect(page.locator("#card-provider-wyze")).to_be_visible(timeout=5000)
    expect(page.locator("#card-provider-ring")).to_be_visible(timeout=5000)
    expect(panel).to_have_attribute("aria-busy", "false")


def test_setup_layout_has_no_horizontal_overflow_at_360px(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-8: nothing clips at 360px; cards, inputs and stepper stay inside."""
    base_url = unconfigured_server["standalone_base_url"]
    page.set_viewport_size({"width": 360, "height": 740})
    _open_step(page, base_url, 1)

    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

    container = page.locator(".setup-container")
    for step in range(1, 6):
        indicators = page.locator(f'.step-indicator[data-step="{step}"]')
        _assert_inside(indicators, container)

    _open_step(page, base_url, 2)
    expect(page.locator("#card-provider-wyze")).to_be_visible(timeout=5000)
    step_two = page.locator("#step-2")
    for index in range(page.locator("#step-2 .provider-auth-card").count()):
        _assert_inside(page.locator("#step-2 .provider-auth-card").nth(index), step_two)
    _assert_inside(page.locator("#cam-id"), step_two)
    _assert_inside(page.locator("#cam-url"), step_two)

    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
