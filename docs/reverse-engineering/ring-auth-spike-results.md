# Ring Auth Spike Results (Issue #74)

**Status:** PENDING live validation
**Spike owner:** CodeLoop implementation (offline wire layer) / operator (live capture)
**Created:** 2026-11-30
**Live-validation deadline:** 2026-12-14
**Protocol reference:** `docs/reverse-engineering/ring-protocol-notes.md` §3.1, §3.2, §4.1, §10.5

## Why this record exists

Issue #74 is the Ring authentication gate for phase/11. The offline work delivers
the wire primitives, safe error mapping, token-envelope rotation, and the
signaling-header builder. Whether a throwaway Ring account can actually complete
the real `PASSWORD` and `REFRESH_TOKEN` grants is still an operator-run check.

The initial delivery keeps this record at **PENDING**. No live credentials, raw
request/response bodies, tokens, OTPs, phone numbers, or error bodies belong in
this file or in the repository.

## What is validated offline

| Area | Result | Evidence |
|---|---|---|
| Primary `PASSWORD` grant wire shape | PASS (synthetic fixture) | `tests/test_ring_auth.py`, `tests/fixtures/ring_oauth/password_success.json` |
| Primary `REFRESH_TOKEN` grant wire shape | PASS (synthetic fixture) | `tests/test_ring_auth.py`, `tests/fixtures/ring_oauth/refresh_success.json` |
| Scoped PKCE `S256` authorize + authorization-code exchange | PASS (synthetic fixture) | `tests/test_ring_auth.py`, `tests/fixtures/ring_oauth/scoped_exchange.json` |
| v2 two-factor header/payload forwarding (`/oauth/v2/verify`, `/oauth/v2/verify_otp`, legacy `/2fa/verify_code`) | PASS (synthetic fixture) | `tests/test_ring_auth.py` |
| Safe error mapping (2FA challenge, invalid code, invalid grant, access denied, rate limit, request rejected, upstream, network, invalid response) | PASS (synthetic fixtures) | `tests/test_ring_auth.py`, `tests/fixtures/ring_oauth/` |
| Envelope rotation preserves `pnc` and unknown fields; updates `rt`; updates `hid` only when supplied | PASS | `tests/test_ring_auth.py`, `tests/test_auth_rotation.py` |
| `RingSignalingHeaders` emits the observed six-header set with API version `4.1` | PASS | `tests/test_ring_auth.py` |
| Atomic owner-only (`0600`) Ring sidecar rotation | PASS | `tests/test_provider_ring.py` |
| Python `RingOAuthIssuer` through driver/auth-service, Node issuer still default | PASS | `tests/test_ring_auth.py` |

Field names and header names in the offline layer come from the protocol notes.
Caller-supplied values that the notes do not establish (`X-Sig-Auth-Type`,
`X-Sig-Client-ID`, `mfa-support-version`, `totp-version`, and the v2 verification
JSON payload) remain explicit inputs. They are not guessed or defaulted.

## Live validation procedure (operator run, post-merge)

Use a throwaway Ring account only. Do not use a primary account.

1. Create an owner-only local capture directory outside the repository, for
   example `install -d -m 700 "$HOME/.local/state/lookout/ring-auth-capture"`.
   Leave `umask 077` in effect for the shell that performs the capture.
2. With the account's email/password, run the `PASSWORD` flow through
   `RingAuthClient.password_grant` (or the Python issuer) against the live
   `https://oauth.ring.com/oauth/token` endpoint. If a 2FA challenge is returned,
   complete the verification flow and retry with the code header.
3. Record only: HTTP status, grant type, requested scope, whether a
   `refresh_token` was returned, and the response field names. Do not record
   values.
4. Run `RingAuthClient.refresh` with the returned refresh token. Record the same
   metadata, including whether the refresh response rotates the refresh token.
5. Confirm that logging remains free of token/OTP material and that any local
   capture files are owner-only. Delete the raw capture files after extracting
   the metadata.
6. Replace **PENDING** above with **GO** only when both primary grants complete
   and the observed field names match the protocol notes. Otherwise record
   **NO-GO** with the blocked step and keep the Python issuer non-default.

## Value GO/NO-GO table

| Item | Value |
|---|---|
| Throwaway account confirmed | _pending_ |
| `PASSWORD` grant validated live | _pending_ |
| `REFRESH_TOKEN` grant validated live | _pending_ |
| Observed response field names match notes | _pending_ |
| Raw capture files removed after metadata extraction | _pending_ |
| Decision | **PENDING** |

## Decision at deadline

If the live capture is not available by 2026-12-14, set **Decision** to
**NO-GO (live portion)** and list the blocked step. The offline primitives remain
independently valid and tested; the Python issuer stays non-default and the Node
helper plus `ring_doorbell.Auth` remain the compatibility paths.
