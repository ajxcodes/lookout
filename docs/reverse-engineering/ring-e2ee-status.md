# Ring E2EE (Cerulean) status — research and go/no-go

**Issue:** #79 (parent #67, phase 11)
**Parent:** #67
**Decision:** **NO-GO**
**Status:** NO-GO (Cerulean key delivery / decryption); GO (shipped detect-and-skip boundary)
**Overall confidence:** medium
**Created:** 2026-12-01
**Protocol reference:** `docs/reverse-engineering/ring-protocol-notes.md` §8, §10.2, §10.6

## Why this record exists

Issue #79 is a **research + go/no-go** issue, not an E2EE implementation. It records what the
static analysis of the Ring Android APK recovered about Amazon **Cerulean** content encryption, and
it decides whether that evidence is enough to bring key delivery or decryption into Lookout. It is
not.

The evidence is documentation only: no key material, no encrypted sample and no live E2EE session
was captured for this record. Every path and class name below comes from the static corpus, not from
the wire, so each claim carries an explicit `high` / `medium` / `low` confidence marker.

This record is the rationale linked from #67 when #79 closes. It is the durable decision; the
protocol facts themselves stay in `ring-protocol-notes.md` §8.

## Confidence legend

| Marker | Meaning |
|---|---|
| `high` | The literal was observed in the static corpus or in this repository's code. |
| `medium` | Inferred from the observed literals but not confirmed on the wire. |
| `low` | Unknown, or absence of evidence. Absence of evidence is not proof of absence. |

## Claim table

| ID | Claim | Confidence | Evidence |
|---|---|---|---|
| E1 | `isE2ee` is a media field on the Ring cloud media model. | high | Literal `isE2ee` in the static corpus and the redacted fixture `tests/fixtures/ring_evm/history_events.json:68`. |
| E2 | The Amazon Cerulean SDK classes exist in the APK under `com.amazon.cerulean` (CAS, CIS, CKMS clients, keychains, AEKs, content-security public keys). | high | Class-name literals recovered from the static corpus, listed in §8. |
| E3 | `libceruleancore.so`, `libsecureframe.so` and `libamzn_greco_core.so` are bundled native libraries. | high | Native-library names recovered from the APK bundle listing. |
| E4 | Key delivery runs through `auth/mobile/encryptionkey`, `account/e2ee/` and `account_settings/e2ee`, via `CredentialRequestProvider`, `EncryptionCekManagerImpl` and `KeyDelivery`. | medium | Path and class literals observed, but verbs, bodies and auth binding are uncaptured. |
| E5 | Encrypted playback uses the `WebRtcEncrypted` / `CloudWebRtcEncrypted` session types. | medium | Session-type literals observed, but session negotiation is uncaptured. |
| E6 | `share_keys` carries `keysPayload` and `grecoVersion`. | medium | Data-channel command and field literals observed, but payload schema and direction are uncaptured. |
| E7 | The AP-mode `e2ee/status`, `e2ee/certificate` and `e2ee/enrollment` endpoints are device provisioning, not cloud playback key retrieval. | medium | Local setup surface observed on the camera AP; the response shapes were not captured. |
| E8 | The cipher, key format, key wrapping and device-account binding are unknown. | low | No wire observation; the native libraries were not reversed further. |
| E9 | No purely local decryption path for cloud recordings or live sessions was recovered. | low | Absence of evidence in the static corpus only; this is not proof that no local path exists. |

## Key delivery

The `com.amazon.cerulean` SDK is the key-delivery client family: CAS, CIS and CKMS clients, plus
keychains, AEKs and content-security public keys. The candidate delivery paths are
`auth/mobile/encryptionkey`, `account/e2ee/` and `account_settings/e2ee`, driven by
`CredentialRequestProvider`, `EncryptionCekManagerImpl` and the `KeyDelivery` family.

A working key-delivery implementation would have to perform these steps **in order**:

1. Complete Ring account authentication and hold an account-bound credential for the whole key
   exchange. *(confidence: medium — the Ring auth flow is known, the Cerulean binding is not.)*
2. Resolve the account's E2EE enrolment state from `account_settings/e2ee` or `account/e2ee/`.
   *(confidence: medium — the paths are observed, the verb and response shape are not.)*
3. Obtain the content-encryption key material from `auth/mobile/encryptionkey` through
   `EncryptionCekManagerImpl` / `KeyDelivery`. *(confidence: medium — no request or response was
   captured.)*
4. Unwrap the content-encryption key with the device key material held by the Cerulean keychain
   and the content-security public key. *(confidence: low — the wrapping scheme is unknown.)*
5. Bind the unwrapped key to the specific media object or session before use.
   *(confidence: low — no session was captured, so the binding key is unknown.)*

Every step after authentication is blocked on a capture. A path is not a contract: without a
verb, a body shape and an auth binding, step 3 can only be implemented by guessing, and this issue
forbids that.

## Media decryption

Encrypted recordings and encrypted live sessions are served as `WebRtcEncrypted` and
`CloudWebRtcEncrypted` session types rather than as plain cloud media. The cryptography itself lives
in the bundled native libraries `libceruleancore.so`, `libsecureframe.so` and `libamzn_greco_core.so`,
which the Java SDK calls through JNI.

The cipher, the key format and the key wrapping were **not recovered**. No encrypted sample was
captured, so the framing of an encrypted media object is unknown beyond the `isE2ee` boolean. Any
decryption implementation would begin with reversing those three libraries, which is out of scope
for this research issue and would still need a live capture to validate.

## `share_keys`

The `share_keys` data-channel command carries `keysPayload` and `grecoVersion` and is the in-session
counterpart to REST key delivery. It is sent over the WebRTC data channel during an encrypted
session.

The data-channel payload schema and the direction of the exchange are uncaptured, and Lookout does
not implement it. There is no sender, no parser and no test double for `share_keys` in this
repository; the literal appears only as documentation.

## go2rtc and WebRTC implications

Lookout's media plane is go2rtc plus WebRTC. `plan_live_source` already models the E2EE case: an
E2EE session is never decoded, so the plan returns `GO2RTC` with the fixed reason
`e2ee_unsupported` instead of `WEBRTC`, and a missing bridge degrades further to `SNAPSHOT`. The
`webrtc_live` flag stays opt-in and changes nothing about that rule.

Two implications follow:

- A `WebRtcEncrypted` session cannot be attached to the go2rtc `ring:` source either. The bridge
  would receive ciphertext, and decrypting inside go2rtc would need the same Cerulean key path this
  record rates NO-GO. The fallback chain therefore terminates at `SNAPSHOT`, not at a decrypted
  stream.
- No media-plane route changes. The existing detect-and-skip boundary in `ring_evm.py` and
  `ring_webrtc.py` remains the whole E2EE behaviour: media is skipped before any download request,
  and an encrypted live session is reported and skipped without decoding.

## Local playback key path

**No purely local decryption path** was recovered for cloud recordings or for live sessions.

The camera's AP-mode HTTP surface at `http://192.168.240.1/ring/` does expose E2EE endpoints, but
they are device **provisioning** endpoints, not cloud playback key retrieval:

- `http://192.168.240.1/ring/e2ee/status` — provisioning state of the camera's E2EE enrolment.
- `http://192.168.240.1/ring/e2ee/certificate` — the certificate used while enrolling the camera.
- `http://192.168.240.1/ring/e2ee/enrollment` — the enrolment operation itself.

They are **not cloud playback** key delivery. Reaching them requires being on the camera's own
setup network, and they say nothing about the account-bound content-encryption key that a cloud
recording or a remote live session needs. A local-only path would still have to decrypt, and the
cipher and key wrapping are unknown (E8, E9).

## Shipped detect-and-skip contract

The runtime boundary that exists today is deliberately narrow, and it is the only E2EE behaviour in
Lookout:

- `RingCloudMedia.is_e2ee` accepts `isE2ee`, `is_e2ee` or `e2ee`. `RingEvmEvent.primary_media()`
  excludes every E2EE entry, so an E2EE-only event has no downloadable media.
- `RingEvmClient.fetch_media()` returns `MediaProbe(kind=UNKNOWN, reason="e2ee_unsupported")` before
  it touches the network. No HTTP request is made for E2EE media.
- `RingNativeAdapter._map_evm_event()` writes `metadata["media"] = {"available": False}`, leaves the
  media cache empty and emits exactly one fixed log line,
  `Ring EVM media skipped for event <event_id>: e2ee_unsupported`. Neither the media URL nor the
  query signature reaches the payload or the log.
- `RingWebRtcClient` returns marker **names** from `e2ee_markers()` and raises
  `RingE2eeUnsupportedError` when an encrypted session is signalled. Nothing is decoded.

The issue sketch proposed a `metadata["e2ee_skipped"]` reason key. That key **does not exist**, and
this issue does not add it: #76 owns the clip-download contract and shipped the descriptor and log
contract above instead. Recording the ownership here is the whole change to that surface. The
clip-download contract itself is documented in `ring-evm-history-status.md`.

## GO/NO-GO table

| Scope | Decision |
|---|---|
| Cloud recording decryption | NO-GO |
| Live E2EE decoding | NO-GO |
| `share_keys` key exchange | NO-GO |
| Shipped `isE2ee` detect-and-skip | GO |

The NO-GO rows are blocked by the missing capture, not by missing interest. The GO row is already
shipped, tested and unchanged by this issue. No implementation sub-issue is opened for the NO-GO
rows.

## Verification evidence

The GO row is verified offline against the redacted fixture:

- `tests/fixtures/ring_evm/history_events.json:68` carries `"isE2ee": true` on the media row of
  `synthetic-event-0002`.
- `test_e2ee_fixture_event_has_no_downloadable_primary_media` records the probe result
  `e2ee_primary_media=None`.
- `test_e2ee_fixture_media_is_skipped_without_any_http_request` records `http_calls=0` for the same
  media, i.e. the guard runs before any network call.
- `test_e2ee_fixture_event_mapping_records_unavailable_media_and_log` records the URL-free
  `metadata["media"]` descriptor and the fixed log line.
- `test_evm_fetch_media_skips_e2ee_without_an_http_request` and
  `test_poll_events_skips_e2ee_media_with_clear_log` remain the existing runtime net.

The offline command is:

```text
uv run pytest -q tests/test_ring_e2ee_research.py
```

## What would flip the decision

Each condition is necessary and none is sufficient on its own:

- A **redacted live capture** of a complete Cerulean key-delivery exchange, including the verb,
  body field names, response field names and status codes for each of the three delivery paths.
- A **legal review** of the Amazon Cerulean terms, because key delivery and decryption are a
  content-protection control rather than a plain API.
- A **Linux-container-viable** path for the native libraries, since `libceruleancore.so`,
  `libsecureframe.so` and `libamzn_greco_core.so` would have to run inside the Lookout container on
  the operator's hardware.
- A positive go/no-go that opens a follow-up implementation issue. Until all of the above hold there
  is **no implementation sub-issue**.

## Prohibitions

- No Cerulean/CKMS dependency, SDK wheel, Amazon package or native library is added by this
  issue. `pyproject.toml` and the container images carry none of them.
- No key handling: no keychain, AEK, content-encryption key, unwrap, decryption or `share_keys`
  sender is added, and no AP-mode request is made.
- No E2EE route, media-plane change or go2rtc patch is added.
- No real-account capture and no captured key material is committed.

## Operator capture protocol

This is an operator procedure. The agent does not perform it, and its results are committed only
after redaction.

1. Use a **throwaway account** with one E2EE-capable camera. Never capture against a primary
   account.
2. Instrument the Android app's Retrofit/OkHttp layer and its WebRTC data channel so that the
   capture records request line, verb, path, header **names**, content-type and body field **names**,
   plus response status codes and response field **names**.
3. Trigger, one at a time with a marker between them: E2EE enrolment status, one key-delivery
   request, one encrypted playback session setup and one `share_keys` exchange.
4. Record field names and status codes only. No values that identify an account, a device or a
   session.
5. Redact the capture on the capture host and keep the raw capture outside the repository under an
   owner-only permission, never committed. Nothing unredacted leaves the capture host.
6. Never record key bytes in any form, including base64 blobs, wrapped keys or key fingerprints.

## Redaction

No encryption keys, tokens, or captured key material are committed.

- Identifiers use `<device_id>`-style placeholders only; no real device id, account id or session id
  appears in this record, in the protocol notes, in tests or in git history.
- No request body, response body, query signature or header value is quoted, in whole or in part.
- Only endpoint paths, class names, field names and confidence markers are recorded.

## Open questions

- What is the exact CKMS request and response shape for `auth/mobile/encryptionkey` — is the
  content-encryption key returned wrapped, and what wraps it?
- What is the `share_keys` payload schema and direction — does the client send `keysPayload` first,
  or does the server, and what does `grecoVersion` select?
- Are snapshots encrypted at all, or only recordings and live sessions? The `isE2ee` flag is
  present on media objects generally, so a snapshot may or may not carry it.
