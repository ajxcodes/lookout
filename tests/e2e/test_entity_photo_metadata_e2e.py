"""Playwright E2E tests for structured entity reference-photo metadata."""

from __future__ import annotations

import io
from typing import Any

import pytest
from PIL import Image
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _night_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 40, 80)).save(buffer, "PNG")
    return buffer.getvalue()


def test_entity_photo_metadata_badges_and_structured_upload(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-4: upload metadata through the UI, show badges, expose catalog, delete."""
    base_url = str(configured_server["standalone_base_url"])
    created = page.request.post(
        f"{base_url}/api/entities",
        data={"id": "vehicle-subaru", "name": "Subaru", "entity_type": "vehicle"},
    )
    assert created.status == 200, created.text()

    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    expect(page.locator(".brand-logo")).to_be_visible(timeout=30000)
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('a[href="#section-catalog"]').click()

    row = page.locator('.entity-row[data-entity-id="vehicle-subaru"]')
    expect(row).to_be_visible(timeout=15000)

    camera_select = row.locator("[data-entity-photo-camera]")
    kind_select = row.locator("[data-entity-photo-kind]")
    expect(camera_select).to_be_visible()
    expect(kind_select).to_be_visible()
    expect(camera_select.locator('option[value="backyard"]')).to_have_count(1, timeout=10000)
    camera_select.select_option("backyard")
    kind_select.select_option("night")

    file_input = row.locator("[data-entity-photo-input]")
    with page.expect_response(
        lambda response: (
            "/api/entities/vehicle-subaru/photos" in response.url
            and response.request.method == "POST"
        ),
        timeout=15000,
    ) as upload_info:
        file_input.set_input_files(
            {"name": "night.png", "mimeType": "image/png", "buffer": _night_png()}
        )
    assert upload_info.value.status == 200, upload_info.value.text()

    row = page.locator('.entity-row[data-entity-id="vehicle-subaru"]')
    expect(row.locator(".face-img")).to_have_count(1, timeout=15000)
    expect(row.locator('[data-entity-photo-badge="camera"]')).to_have_text("backyard")
    expect(row.locator('[data-entity-photo-badge="kind"]')).to_have_text("night")

    catalog = page.request.get(f"{base_url}/api/entities/vehicle-subaru")
    assert catalog.status == 200, catalog.text()
    photos = catalog.json()["enrolled_photos"]
    assert {
        "path": "/media/entities/vehicle-subaru/night.png",
        "camera_id": "backyard",
        "kind": "night",
    } in photos, photos

    row.locator(".face-card-del").click()
    dialog = page.locator(".confirm-dialog")
    expect(dialog).to_be_visible()
    page.locator(".confirm-confirm").click()
    expect(page.locator('.entity-row[data-entity-id="vehicle-subaru"] .face-card')).to_have_count(
        0, timeout=15000
    )

    after = page.request.get(f"{base_url}/api/entities/vehicle-subaru")
    assert after.status == 200, after.text()
    assert after.json()["enrolled_photos"] == []
