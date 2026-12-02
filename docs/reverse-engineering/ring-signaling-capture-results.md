# Ring Signaling Capture Results (Issue #75)

**Status:** PENDING live validation
**Owner:** CodeLoop implementation (offline protocol layer) / operator (on-device capture)
**Created:** 2026-11-30
**Live-validation deadline:** 2026-12-14
**Protocol reference:** `docs/reverse-engineering/ring-protocol-notes.md` §4.1–§4.4, §10.6

## Why this record exists

Issue #75 delivers the offline protocol layer for Ring live view: typed models
for every §4.3 message, golden synthetic fixtures, a strict session state
machine, an E2EE report-and-skip boundary, and an operator capture helper. Static
analysis could not settle three wire facts, so an operator-run capture against a
**throwaway account** must confirm them after merge.

This record is **PENDING**. No on-device capture has been performed yet and no
protocol literal has been invented to fill the gap. No tokens, account ids,
device ids, SDP bodies, ICE candidates, or raw frames belong in this file or in
the repository.

## What is validated offline

| Area | Result | Evidence |
|---|---|---|
| Every §4.3 client→server type has a typed model and synthetic fixture | PASS (synthetic fixtures) | `tests/test_ring_webrtc.py`, `tests/fixtures/ring_signaling/client/` |
| Every §4.3 server→client type has a typed model and synthetic fixture | PASS (synthetic fixtures) | `tests/test_ring_webrtc.py`, `tests/fixtures/ring_signaling/server/` |
| Both envelope keys are accepted and canonicalised to §4.2 snake_case | PASS | `tests/test_ring_webrtc.py`, `tests/fixtures/ring_signaling/variants/` |
| The `{"method": …}` dialog envelope is rejected, not accepted untyped | PASS | `tests/test_ring_webrtc.py` |
| Session order `session_created` → `session_started` → `stream_info` | PASS (offline machine) | `tests/test_ring_webrtc.py` |
| E2EE marker detection reports and skips without decoding | PASS | `tests/test_ring_webrtc.py` |
| The exact six-header set comes from the #74 builder | PASS | `tests/test_ring_webrtc.py`, `tests/test_ring_auth.py` |
| Default live path stays the `ring:` go2rtc source + snapshot fallback | PASS | `tests/test_ring_webrtc.py`, `tests/test_native_ring_ingestion.py`, `tests/test_native_stream_manager.py`, `tests/test_ring_live_signaling.py` |
| Capture helper writes only to an owner-only directory and redacts by default | PASS (offline review) | `scripts/ring_signaling_capture.py` |

Endpoint under test: `wss://api.prod.signalling.ring.devices.a2z.com/ws`.
Header names under test: `X-Sig-API-Version` (observed `4.1`), `X-Sig-Auth-Type`,
`X-Sig-Client-ID`, `X-App-Correlation-ID`, `User-Agent`, plus the authorization
header. The access token is supplied only through the environment; the header
builder hides it from `repr`.

## Live validation procedure (operator run, post-merge)

Use a throwaway Ring account only. Do not use a primary account.

1. Create the owner-only capture directory outside the repository. The capture
   script does this itself with mode `0700` and `umask 077`; a manual directory
   would be `install -d -m 700 "$HOME/.local/state/lookout/ring-signaling-capture"`.
2. Export the throwaway account's access token, signaling auth type, and client
   id into `RING_ACCESS_TOKEN`, `RING_SIG_AUTH_TYPE`, and `RING_SIG_CLIENT_ID`.
   Never pass them as command-line arguments.
3. Run `uv run python scripts/ring_signaling_capture.py --doorbot-id <id>`.
   The script sends one `live_view`, prints a redacted shape for every frame,
   and writes raw frames only inside the owner-only directory. Use
   `--shape-only` to skip the raw file entirely.
4. Record only: the observed envelope key casing, the observed live `entry_point`
   value, the order of `session_created` → `session_started` → `stream_info`, and
   whether an E2EE marker appeared. Do not record values beyond those literals.
5. Delete the raw frame files after extracting the literals.
6. Replace **PENDING** above with **GO** only when the three facts are confirmed
   and no secret material is present in this file. Otherwise record **NO-GO**
   with the blocked step and keep the default `ring:` live path.
7. If the capture sees an E2EE `stream_info`, the script exits `3`. Record the
   E2EE marker name and keep the session skipped; do not attempt key exchange or
   decryption.

## Facts to confirm

| Fact | Expected shape | Observed | Status |
|---|---|---|---|
| Envelope casing | snake_case `type` + `body`; camelCase fields only where §4.4 shows them | none | _pending_ |
| `entry_point` values | a live-view literal distinct from the playback enum (`TIMELINE`, `TIMELINE_24_7`, `EVENT_HISTORY`) | none | _pending_ |
| `session_created` → `stream_info` sequence | `session_created`, then `session_started`, then `stream_info`, then SDP/ICE | none | _pending_ |
| E2EE marker presence | explicit `is_e2ee` / `isE2ee` / `e2ee` or a session/stream `type` containing `e2ee` or `encrypted` | none | _pending_ |

## Value GO/NO-GO table

| Item | Value |
|---|---|
| Throwaway account confirmed | _pending_ |
| Header set accepted by the live endpoint | _pending_ |
| Envelope casing confirmed | _pending_ |
| Live `entry_point` literal confirmed | _pending_ |
| `session_created` → `stream_info` sequence confirmed | _pending_ |
| Raw capture files removed after extracting the literals | _pending_ |
| Decision | **PENDING** |

## Decision at deadline

If the live capture is not available by 2026-12-14, set **Decision** to
**NO-GO (live portion)** and list the blocked step. The offline models, fixtures,
state machine, and E2EE boundary remain independently valid and tested; the
default live path stays the `ring:` go2rtc source with snapshot fallback, and the
`webrtc_live` opt-in remains off.
