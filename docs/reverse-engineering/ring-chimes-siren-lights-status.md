# Ring chimes / siren / lights status (research + go/no-go)

**Issue:** #84 (parent #67, phase 11)
**Status:** NO-GO (command wiring); inventory recorded
**Decision:** **NO-GO** — no chime, siren or light command is wired.
**Protocol reference:** `docs/reverse-engineering/ring-protocol-notes.md` §3.4, §10.2
**Created:** 2026-12-01
**Live-validation deadline:** 2026-12-15

## Why this record exists

Issue #84 is a **research + go/no-go** issue, not a command implementation. It records what the
static analysis of the Ring Android APK actually recovered about chimes, siren and lights, and it
decides whether that evidence is enough to wire commands into Lookout. It is not.

- No on-device capture was performed for this issue. The capture is an operator-run procedure
  (see *Operator capture protocol*) and stays pending until an operator runs it.
- Every request body and every response envelope in this document is **UNVERIFIED**. A path is not
  a contract: without a body shape a `POST` can only be implemented by guessing, and the issue
  forbids inferring one endpoint family from another vendor.
- Consequently no executable command API, adapter, route or configuration flag is added by this
  issue. The sections that describe a future implementation are a specification, not behaviour.

The evidence below is duplicated in one place only as protocol facts: `ring-protocol-notes.md`
§3.4 carries the paths and the "nothing recovered for siren/lights" finding, and §10.2 carries the
change-map row. This record is the durable decision.

## Confirmed endpoint inventory

Every row was recovered from the APK's Retrofit interface definitions. Paths are recorded verbatim
from the annotation strings, with the identifier placeholder names preserved. Bodies are not
recorded because no body shape was recovered.

| Capability | Method | Path | Source class | Evidence | Body status |
|---|---|---|---|---|---|
| Chime test sound | `POST` | `clients_api/chimes/{device_id}/play_sound` | `DeviceModelClientsApi` | §3.4 | **UNVERIFIED** |
| Chime do-not-disturb | `POST` | `clients_api/chimes/{device_id}/do_not_disturb` | `DeviceModelClientsApi` | §3.4 | **UNVERIFIED** |
| Chime↔doorbell link | `VERB-UNVERIFIED` | `clients_api/chimes/{chimeId}/doorbots/{doorbellId}/chime_doorbot_link` | `DeviceModelClientsApi` | §3.4 | **UNVERIFIED** |
| Linked doorbells | `VERB-UNVERIFIED` | `clients_api/chimes/{chimeId}/linked_doorbots` | `DeviceModelClientsApi` | §3.4 | **UNVERIFIED** |
| Linked chimes | `VERB-UNVERIFIED` | `clients_api/doorbots/{chimeId}/linked_chimes` | `DeviceModelClientsApi` | §3.4 | **UNVERIFIED** |
| Ding-call setting | `GET`/`POST` (unverified) | `notification_settings/v1/doorbots/{device_id}/ding_call` | `NotificationSettingsApi` | §3.4 | **UNVERIFIED** |
| Notification event types | `GET` | `clients_api/doorbots/{deviceId}/event_types` | `NotificationSettingsApi` | §3.4, §6 | already read by #83 |

Verbs confirmed: POST for both chime command paths; every chime-link verb is UNVERIFIED.

Two caveats that a capture must settle before any of this becomes code:

1. The three link/lookup rows carry no recovered HTTP method. The annotation strings name only the
   path, so the table records `VERB-UNVERIFIED` rather than a guessed verb.
2. The `linked_chimes` path names `{chimeId}` inside a `doorbots/` segment:
   `clients_api/doorbots/{chimeId}/linked_chimes`. That is recorded exactly as recovered and is
   flagged as suspicious — the placeholder is most likely a doorbell id that the decompiled
   annotation mislabels, but it is not safe to "correct" a capture-less string.

## Siren and lights (unverified)

No siren or light control endpoint was recovered in the static analysis of `DeviceModelClientsApi`,
`NotificationSettingsApi` or any other Retrofit interface. Nothing in this repository may invent
one by analogy with another vendor, so both capabilities are recorded as absent:

| Capability | Method | Path | Source class | Evidence | Body status |
|---|---|---|---|---|---|
| Siren | — | **none recovered** | — | §3.3, §3.4 | **UNVERIFIED** |
| Lights | — | **none recovered** | — | §3.3, §3.4, §11.3 | **UNVERIFIED** |

Two near-misses must not be mistaken for a control surface:

- `SmartLighting` is only an **Android notification channel** name in §11.3 (one of the
  `RingNotificationChannel$Id` variants that `NotificationChannelsManager` creates). It describes
  how a phone displays a notification; it is not a light command path and it exposes no brightness,
  colour or on/off control.
- `honeycomb/api/v1/` (§3.3) is only a **base URL** described as "device-control/commands". No
  siren or light pathname was recovered beneath it, so the base is not evidence of a command. A
  capture is what would supply the missing pathname.

## Capability gating contract (future implementation)

Gating is **per-model** and comes from the Ring device payload, never from a guess about what a
product family "usually" supports:

- The signal is the device payload's `kind` / `family` / `model` fields, resolved against an
  explicit allowlist that was captured from a real account.
- An unknown or unlisted model is unsupported. There is no optimistic default: absence of evidence
  is a no.
- A chime is not a camera. `RingNativeAdapter._video_devices()` maps only `video_devices`, so a
  chime never appears in discovery, in `CameraConfig`, or in the camera list. Any future chime
  command must therefore resolve a chime id explicitly (via the linked-chimes read) instead of
  pretending the chime is a camera.
- Read behaviour for an unsupported device: HTTP 200 with `supported: false` and
  `reason: "unsupported"`. Unsupported is a state, not an error, and a capability probe must never
  return a failure status.
- Write behaviour for an unsupported device: HTTP 501 (not implemented for this device), and no
  config mutation may happen on that path.
- UI behaviour: the control is **hidden** (preferred) or, where layout makes hiding awkward,
  **disabled** with a visible reason. It is never rendered as an enabled control that fails on use.
- There is no retry loop and no error spam: a failed capability probe is not re-attempted in a
  tight loop, and a device without the capability must not generate repeated warnings.
- The future `RingConfig.ring_device_control` flag is `default false`. With the flag off no adapter
  is constructed and no request is made, so the feature is inert until an operator opts in.

## Reuse contract (no ad-hoc command API)

No ad-hoc command API.

A future implementation joins the existing seams instead of opening a new one:

- Port: a typed `DeviceControlPort` declared as a `@runtime_checkable` Protocol in
  `src/lookout/ports/egress.py`, alongside the existing egress protocols.
- Adapter: `src/lookout/adapters/ring_device_control.py` implements that port, reusing the
  `RingBearerRefresher` token wiring and the `build_ring_device_settings_adapter` construction path,
  including the same single 401-refresh-and-retry rule. It constructs no second HTTP client.
- Routing: commands flow through `PtzControlService` (the same audited domain service that owns
  `get_ring_settings` / `set_ring_motion_profile`) and every write calls `PtzControlService._audit`
  before the result is returned.
- Audit actions: the fixed action names are `ring_chime_play` and `ring_chime_dnd_set`, so the audit
  trail stays queryable by action rather than by free-text detail.
- Prohibitions: no direct route-to-httpx call, no token in any response body, no parallel settings
  surface for chimes.

## Operator capture protocol

This is an operator procedure. The agent does not perform it, and its results are committed only
after redaction.

1. Use a **throwaway Ring account** with one chime and one doorbell. Never capture against a
   primary account.
2. Instrument the Android app's Retrofit/OkHttp layer (an interceptor that logs request line,
   verb, path, headers of interest, content-type and body field **names**) or run an equivalent
   local harness that replays the same authenticated calls.
3. Trigger, one at a time and with a marker between them: one chime **test sound**, one DND **on**,
   one DND **off**, one chime **link**, one chime **unlink**.
4. Record for each trigger: request line, verb, path, content-type, body field **names** and value
   types, response status, and response field **names**. Field names and shapes only — no values
   that identify an account or a device.
5. Run the captured object through the redactor before writing anything down, then delete the raw
   captures. Nothing unredacted leaves the capture host.
6. Confirm or correct every row of *Facts to confirm*, then update this record and
   `ring-protocol-notes.md` and open the follow-up implementation issue (mirroring the #70/#71
   research-then-implementation split).

If the hardware in hand has no siren or light, record that explicitly: a missing device is not a
missing endpoint and must not be reported as one.

## Facts to confirm

| Fact | Observed |
|---|---|
| Exact path | _pending_ |
| Verb | _pending_ |
| Request body shape | _pending_ |
| Response envelope | _pending_ |
| Per-model capability source | _pending_ |
| Chime identifier flavour | _pending_ |
| DND semantics (set vs toggle) | _pending_ |
| Siren path | _pending_ |
| Light path | _pending_ |

## GO/NO-GO table

| Capability | Decision | Blocked step |
|---|---|---|
| Chime play (test sound) | NO-GO | no captured body |
| Chime DND | NO-GO | no captured body |
| Chime link / unlink | NO-GO | no captured body; verb also unverified |
| Siren | NO-GO | no endpoint recovered |
| Lights | NO-GO | no endpoint recovered |

The decision flips per row only when the blocked step is satisfied by a redacted capture. A positive
capture for one row does not make the others go.

## Redaction rules

Captured request/response bodies are not committed.

- Tokens, bearer values, refresh tokens, session ids, query signatures, account ids and real
  device ids never appear in this record, in the protocol notes, in tests or in git history.
- The record uses `<device_id>`-style placeholders only, and synthetic identifiers in examples.
- No response body is quoted, in whole or in part. Only field names and value types may be recorded.
- If a capture cannot be redacted to that standard it is not committed at all.

## Open questions

- What is the exact body shape for `clients_api/chimes/{device_id}/play_sound`? Is there a
  `sound`/`kind` selector, or is the test sound implied by the path?
- What is the exact body shape for `clients_api/chimes/{device_id}/do_not_disturb`? Is DND a boolean
  set (`true`/`false`) or a toggle with no body?
- What verb serves each link path — `POST` to link and `DELETE` to unlink, or `PUT`/`POST` both ways?
- Why does `linked_chimes` name `{chimeId}` inside a `doorbots/` segment, and which id does the
  server actually expect?
- Is chime capability advertised on the chime device, on the doorbell that links it, or on both?
- Do siren and light control live under `honeycomb/api/v1/`, or under a different base entirely?
- Is a chime addressable at all when it has no linked doorbell, or does the link read return empty
  and every command 404?
