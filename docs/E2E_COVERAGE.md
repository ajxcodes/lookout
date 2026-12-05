# Lookout E2E Coverage Map

This document tracks Playwright browser end-to-end coverage for critical Lookout user flows (issue #158). It is the maintained map of what is covered, what was added for this issue, and what is intentionally deferred.

**How to run:** see [TESTING.md — Playwright E2E Browser Tests](TESTING.md#playwright-e2e-browser-tests).  
**Suite location:** `tests/e2e/` (Playwright + pytest, hermetic uvicorn harness in `tests/e2e/conftest.py`).

## Status legend

- **Covered** — exercised by an existing E2E spec.
- **Covered (this issue)** — added by issue #158 to close a coverage gap.
- **Deferred (reason)** — not automated here; requires real hardware/cloud/network or is out of scope for the hermetic browser tier.

## Coverage by flow area

| Flow area | Scenario | Status | Spec / test reference | Notes |
|---|---|---|---|---|
| Setup/onboarding | Unconfigured app redirects to `/setup` and completes 5-step wizard (AI, camera, face, notifications, finalize) to viewer | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_onboarding_wizard_redirect_and_finalization` | Happy path; uses local temp paths, no real providers. |
| Setup/onboarding | Ingress-prefixed unconfigured app redirects to `{ingress}/setup` | Covered | `tests/e2e/test_ingress_e2e.py::test_ingress_setup_wizard_redirect_within_ingress_prefix` | HA ingress prefix routing. |
| Setup/onboarding | Camera test failure shows error status and does not advance wizard | Covered (this issue) | `tests/e2e/test_provider_auth_flows_e2e.py::test_setup_camera_test_failure_shows_error_status` | `/api/setup/test-camera` mocked to failure; no real RTSP probe. |
| Camera management | Add camera via Add Camera modal creates camera visible in API and UI after reload | Covered (this issue) | `tests/e2e/test_camera_management_e2e.py::test_add_camera_modal_creates_camera` | Uses configured app + real local API; no real stream required. |
| Camera management | Camera settings modal opens for an existing camera | Covered (this issue) | `tests/e2e/test_camera_management_e2e.py::test_camera_settings_modal_opens_for_camera` | Verifies modal renders camera identity controls. |
| Camera management | Remove/delete camera via destructive UI flow | Deferred (covered indirectly) | — | Destructive UI delete is high-fragility; create/settings/API verification covered. Manual smoke covers delete when changing camera inventory. |
| Live view/streaming and recordings/continuous recording status | Dashboard camera switcher chips, provider badges, multi-select grid filtering, timeline count | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_dashboard_camera_switcher_and_timeline` | Grid-mode live view behavior. |
| Live view/streaming and recordings/continuous recording status | Event playback loads video player, acoustic canvas, AI details card | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_event_playback_and_canvas` | Uses seeded MP4 media. |
| Live view/streaming and recordings/continuous recording status | PTZ controls rendered only for PTZ-enabled cameras | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_ptz_controls_gated_on_ptz_enabled` | UI gating only; no real PTZ device. |
| Live view/streaming and recordings/continuous recording status | Grid density/display controls reachable at phone widths | Covered | `tests/e2e/test_grid_display_controls.py::test_grid_display_control_and_density_are_reachable_at_phone_widths` | Responsive grid controls. |
| Live view/streaming and recordings/continuous recording status | Recordings status API smoke (`/api/recordings/status`) | Covered (this issue) | `tests/e2e/test_health_and_recordings_e2e.py::test_recordings_status_endpoint_smoke` | HTTP/JSON smoke via Playwright request API. |
| Live view/streaming and recordings/continuous recording status | Storage status API + settings storage surface smoke | Covered (this issue) | `tests/e2e/test_health_and_recordings_e2e.py::test_storage_status_endpoint_and_settings_surface` | Confirms recordings/storage operator surface is reachable. |
| Live view/streaming and recordings/continuous recording status | Storage warning banner renders on warning state | Covered (this issue) | `tests/e2e/test_health_and_recordings_e2e.py::test_storage_warning_banner_renders_when_status_warns` | `/api/storage/status` mocked to warning payload. |
| Live view/streaming and recordings/continuous recording status | Real RTSP/WebRTC live streaming and real recording playback from camera hardware | Deferred (real camera/network) | — | Requires real RTSP/WebRTC camera/media pipeline; hermetic suite must not depend on live streams. |
| Provider auth | Wyze credential login opens 2FA modal; failed login surfaces error; no TOTP/API-key fields | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_sidecar_2fa_modal_interaction` | Hermetic: `/api/auth/wyze/login` mocked via Playwright route. |
| Provider auth | Ring login error surfaces without real network | Covered (this issue) | `tests/e2e/test_provider_auth_flows_e2e.py::test_ring_login_error_surfaces_without_real_network` | Hermetic: `/api/auth/ring/login` mocked via Playwright route. |
| Provider auth | Provider logout/rotate state transition (real cloud) | Deferred (real cloud/provider state) | — | Logout/rotate UI exists but real provider state transitions require live Ring/Wyze accounts; negative/error paths covered hermetically. |
| Provider auth | Real Wyze/Ring cloud authentication | Deferred (real cloud credentials/network) | — | Must never contact real providers in CI/E2E. |
| Settings/config persistence and key admin actions | Storage config save persists across reload | Covered (this issue) | `tests/e2e/test_settings_admin_e2e.py::test_storage_config_save_persists_across_reload` | Persists through real app config/API in temp config dir. |
| Settings/config persistence and key admin actions | AI mode switch updates runtime mode | Covered (this issue) | `tests/e2e/test_settings_admin_e2e.py::test_ai_mode_switch_updates_runtime_mode` | Asserts UI selection + `/api/settings/ai-mode` active mode. |
| Settings/config persistence and key admin actions | Reset confirmation guard cancel does not execute destructive reset | Covered (this issue) | `tests/e2e/test_settings_admin_e2e.py::test_reset_confirmation_guard_cancel_does_not_execute` | Asserts no POST to `/api/reset/execute` or `/api/system/reset/execute` after cancel. |
| Settings/config persistence and key admin actions | Resident face enrollment modal upload flow | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_resident_face_enrollment_modal` | Local file upload to settings modal. |
| Health/status endpoints and UI smoke paths | Health endpoint returns ok | Covered (this issue) | `tests/e2e/test_health_and_recordings_e2e.py::test_health_endpoint_returns_ok` | `GET /health` HTTP 200 + `status==ok`. |
| Health/status endpoints and UI smoke paths | Ingress static assets return 200 under prefix | Covered | `tests/e2e/test_ingress_e2e.py::test_ingress_static_assets_status_ok` | UI smoke path for ingress asset delivery. |
| Health/status endpoints and UI smoke paths | Ingress base href / SPA routing / iframe embedding smoke | Covered | `tests/e2e/test_ingress_e2e.py::test_ingress_spa_routing_and_base_href`, `test_ingress_iframe_embedding_and_interaction` | HA ingress UI smoke. |
| Health/status endpoints and UI smoke paths | Ingress API/SSE requests stay within ingress prefix and receive live event | Covered | `tests/e2e/test_ingress_e2e.py::test_ingress_api_calls_within_prefix`, `test_ingress_sse_stream_receives_live_event` | Includes live SSE push under ingress prefix. |
| Health/status endpoints and UI smoke paths | Standalone SSE realtime event push prepends event | Covered | `tests/e2e/test_standalone_e2e.py::test_standalone_sse_realtime_event_push` | Real app SSE broadcast path. |

## Explicitly deferred (out of scope)

| Deferred area | Reason |
|---|---|
| Real Wyze/Ring cloud authentication and live provider account state | Requires real credentials/accounts and external network; hermetic E2E must not contact real providers. |
| Real RTSP/WebRTC camera streaming and hardware PTZ motion | Requires real cameras/media servers/network; UI gating and mocked flows are covered instead. |
| Real Home Assistant supervisor/network integration | Requires HA supervisor environment; ingress behavior is simulated hermetically. |
| Visual snapshot/golden-image baselines | Out of scope for this issue; no stable baseline workflow added. |
| Cross-browser matrix (Firefox/WebKit) | Out of scope; CI uses Chromium only. |
| Destructive reset execution end-to-end | Destructive by design; E2E covers cancel/guard only. |

## Maintenance notes

- When adding a new critical user flow, add or update a row here in the same PR as the test.
- Prefer extending the existing hermetic harness (`tests/e2e/conftest.py`) over adding external dependencies.
- Keep tests deterministic: no `time.sleep`, no real cloud/RTSP/WebRTC, use Playwright `expect` polling.
