# Ring live-session control surfaces status — PTZ and two-way talk (research + go/no-go)

**Issue:** #132 (parent #67, phase 11)
**Status:** NO-GO (both capabilities); inventory recorded
**Decision:** **NO-GO** — no Ring PTZ and no Ring two-way-talk surface is wired.
**Protocol reference:** `docs/reverse-engineering/ring-protocol-notes.md` §1, §4.2, §4.3, §9, §10.2
**Created:** 2026-12-01
**Live-validation deadline:** 2026-12-15

## Why this record exists

Issue #132 is a **research + go/no-go** issue, not a control implementation. Ring PTZ and Ring
two-way talk are two capabilities that observe the **same** surface: the live-view WebRTC data
channel and the SignalR signaling session described in `ring-protocol-notes.md` §4.2/§4.3. A single
operator capture therefore feeds both verdicts, and that is why the two investigations were merged
back into one issue. The two verdicts are independent: a go for one capability never implies a go
for the other.

- No on-device capture was performed for this issue. The capture is an operator-run procedure (see
  *Operator capture protocol*) and stays pending until an operator runs it.
- Only the **transport vocabulary** is confirmed today: the message *type* names and the envelope
  keys. No PTZ command payload, verb or parameter was recovered, and no talk start/stop ordering
  was recovered. Every uncaptured capability is marked `UNVERIFIED`.
- Consequently no executable PTZ or talk surface is added by this issue. The sections that describe
  a future implementation are a specification, not behaviour.

The protocol facts live in `ring-protocol-notes.md` §4.3 and the §10.2 change map. This record is
the durable decision.

## Confirmed live-session inventory

Every row below is a message type or field confirmed by static analysis of the Android APK. A row
is `UNVERIFIED` for the capability itself whenever the *type* is known but the *control semantics*
were not recovered. No body or value is recorded here.

### PTZ lane

| Capability | Direction | Message type / field | Source class | Evidence | Status |
|---|---|---|---|---|---|
| Ring PTZ command | client→server | **none recovered** | — | §1, §2, §9 | **UNVERIFIED** |
| `rpc` lane | both | `rpc` (body key `rpc`) | `SignalingClientMessage` / `SignalingServerMessage` | §4.2, §4.3 | type confirmed; PTZ payload **UNVERIFIED** |
| `camera_options` | client→server | `camera_options` (body key `camera_options`) | `SignalingClientMessage` | §4.2, §4.3 | type confirmed; PTZ fields **UNVERIFIED** |
| `stream_options` | client→server | `stream_options` (`LiveStreamOptions`: `videoEnabled`, `audioEnabled`, `forceAlive`, `stealthMode`, `cooldownTimeout`, `invalidateBefore`) | `SignalingClientMessage` / `LiveStreamOptions` | §4.2, §4.3, §4.4 | fields confirmed; no PTZ field recovered, **UNVERIFIED** |
| PTZ session classes | — | `BaseV4LiveSession`, `RmsV4LiveSession`, `JawsLiveSession` | live-session implementations | §4.4, §9 | PTZ behaviour **UNVERIFIED** |
| Ring PTZ REST path | — | **none recovered** | — | §1, §2, §9 | **UNVERIFIED** |

No Ring PTZ command facts were recovered. The only established PTZ-adjacent facts are that the
session has a data channel and that an `rpc` message type rides it. §5.2 confirms that data channel
already carries playback verbs (`seek`, `pause`, `play`, `set_playback_speed`, `switch_feed`), which
is why `rpc` is the *plausible* PTZ carrier — but plausible is not confirmed, and a command cannot
be written from a message type alone.

### Two-way-talk lane

| Capability | Direction | Message type / field | Source class | Evidence | Status |
|---|---|---|---|---|---|
| Ring talk start | client→server | `mic_enable` (body `session_id` in the typed model) | `SignalingClientMessage` / `ClientMicEnable` | §4.2, §4.3 | type confirmed; start/stop semantics **UNVERIFIED** |
| Ring talk override | server→client | `mic_overridden` (body key `mic_overridden`, bool) | `SignalingServerMessage` / `ServerMicOverridden` | §4.2, §4.3 | type confirmed; `userId`/timestamp **UNVERIFIED** |
| Playback audio request | client→server | `LiveStreamOptions.audioEnabled` | `LiveStreamOptions` | §4.2, §4.4 | field confirmed; not a talk backchannel, **UNVERIFIED** as a talk path |
| Talk session classes | — | `BaseV4LiveSession` | live-session implementation | §4.4, §9 | talk behaviour **UNVERIFIED** |
| Speak/talk REST path | — | **none recovered** | — | §3.4, §9 | **UNVERIFIED** |

No speak/talk REST endpoint was recovered. Talk appears to be a signaling/media function rather
than a cloud REST call, at medium confidence. The issue attributes a `userId` field and a timestamp
to `mic_overridden`, but §4.2 lists only `mic_overridden` itself among the recovered wire keys, so
those field names are recorded as `UNVERIFIED` pending a capture.

## Near-misses that are not control surfaces

Three nearby facts must not be mistaken for a PTZ or talk command:

- `LiveStreamOptions.audioEnabled` is receive-side **playback audio** negotiation. It says nothing
  about a transmit path, and it is not proof of a talk backchannel.
- `RenderingControlMessages` (§7) is the motion-tag bounding-box overlay on the data channel. It is
  an analysis side channel, not PTZ.
- The §5.2 playback verbs (`seek`, `pause`, `play`, `set_playback_speed`, `switch_feed`) are
  playback control, not PTZ.

## Per-capability go/no-go

The two verdicts are independent and were reached from the same capture surface.

| Capability | Decision | Blocked step |
|---|---|---|
| Ring PTZ | NO-GO | no captured PTZ command on the live-session data channel |
| Ring two-way talk | NO-GO | no captured `mic_enable` → `mic_overridden` sequence |

**PTZ.** The verdict flips only when an operator captures an actual PTZ command message — its
message type, its body field names, and its ordering relative to the session — on either the
signaling WebSocket or the WebRTC data channel. A captured playback verb is not that evidence, and
neither is the existence of the `rpc` type.

**Two-way talk.** The verdict flips only on two independent facts: a captured talk start/stop
sequence (`mic_enable` request and the resulting `mic_overridden` response, with ordering), **and**
a go2rtc audio-backchannel feasibility verdict. A capture without a place to route the audio is not
a go.

Neither capability's blocked step satisfies the other's. A PTZ capture leaves talk at NO-GO, and a
talk capture leaves PTZ at NO-GO.

## What is NOT shipped

This issue adds no executable surface at all:

- no `TwoWayTalkPort`;
- no Ring PTZ adapter;
- no Ring talk adapter;
- no new route;
- no `RingConfig.ring_ptz` flag;
- no `RingConfig.ring_talk` flag;
- no `"ring"` value in `CameraConfig.ptz_protocol`;
- no new audit action;
- no UI control.

## Reuse contract (no ad-hoc command API)

A future implementation joins the existing seams instead of opening a parallel one.

### PTZ

- Port: `PtzControlPort` in `src/lookout/ports/egress.py`, with `move`, `stop`, `step`,
  `goto_preset`, `set_preset`, `list_presets` and `get_position`.
- Service: `PtzControlService` is the only entry point. Every call passes `_ensure_enabled` (HTTP
  403 while `CameraConfig.ptz_enabled` is false), `_clamp_speed` (normalized speed clamping),
  `_ptz_adapter` (per-camera adapter resolution) and `_audit`.
- Registration: the adapter is registered per camera in the `ptz_adapters` map built in
  `src/lookout/adapters/web/app.py`, and constructed with the existing Ring bearer-refresh wiring
  rather than a second HTTP client.
- Audit: the action names stay unchanged — `ptz_move`, `ptz_stop`, `ptz_step`, `ptz_goto_preset`,
  `ptz_set_preset`, `ptz_list_presets`, `ptz_get_position`.
- Route: the existing `POST /api/cameras/{camera_id}/ptz` route. No parallel command path may be
  added.
- Vocabulary: `CameraConfig.ptz_protocol` gains a `"ring"` value only in the follow-up issue, and
  no Wyze action or property name is transplanted. `wyze_native.py::_run_action` is Wyze device
  management, not a Ring vocabulary.

### Two-way talk

- Feasibility first: the go2rtc audio-backchannel feasibility check comes before any port, because
  a talk command that has nowhere to route audio is not implementable.
- Port: only then, a typed `TwoWayTalkPort` declared `@runtime_checkable` in
  `src/lookout/ports/egress.py`, with `start_talk` and `stop_talk` returning a typed result that
  carries `supported` and `reason`.
- Session: the adapter is driven by the live-view signaling session itself — `RingSignalingClient`
  in `src/lookout/adapters/ring_webrtc.py` — and reuses `ClientMicEnable` / `ServerMicOverridden`
  rather than opening a second WebSocket client.
- Audit: writes are audited through `PtzControlService` with the fixed actions `ring_talk_start` and
  `ring_talk_stop`.
- No port is added speculatively.

## Capability gating contract (future implementation)

Gating is **per-model** and comes from the Ring device payload, never from a guess:

- The signal is the device payload's `model` / `kind` / `family`, surfaced by
  `RingNativeAdapter._map_device` and backfilled into `CameraConfig.native_model` during discovery.
  It is resolved against an explicit allowlist captured from a real account.
- An unknown or unlisted model is unsupported. There is no optimistic default: absence of evidence
  is a no.
- `CameraConfig.ptz_enabled` is the existing per-camera gate and defaults to `default false`. The
  future `RingConfig.ring_ptz` and `RingConfig.ring_talk` flags are also `default false`; with a
  flag off no adapter is constructed and no signaling message is sent.
- Read behaviour for an unsupported device: HTTP 200 with `supported: false` and
  `reason: "unsupported"`. Unsupported is a state, not an error.
- Write behaviour for an unsupported device: HTTP 501, and no config mutation happens on that path.
- UI behaviour: the control is `hidden` (preferred) or `disabled` with a visible reason. It is
  never rendered as an enabled control that fails on use.
- There is `no retry` loop and `no error spam`: at most one capability probe per session and one
  log line per unsupported device.
- No model's capability is inferred from another model or another vendor. No cross-vendor inference
  is permitted: `wyze_native.py::_run_action` is Wyze device management and is not evidence about Ring.

## Operator capture protocol

This is an operator procedure. The agent does not perform it, and its results are committed only
after redaction.

1. Use a **throwaway Ring account** with one PTZ-capable camera and one two-way-talk camera. Never
   capture against a primary account.
2. Instrument the app's signaling/WebRTC layer (a SignalR client interceptor plus a WebRTC
   data-channel observer), or run a consented local harness that replays authenticated signaling.
   Note that `scripts/ring_signaling_capture.py` is receive-only (`live_view` → frames,
   `--shape-only`, `redact_frame`) and cannot record a client-sent `mic_enable` or a PTZ trigger.
3. Trigger one action at a time with a marker between them: PTZ move, PTZ stop, preset jump (if the
   model exposes it), talk start, talk stop, and a second viewer starting talk while the first
   talks.
4. Record per frame only: direction, envelope key (`type` vs `method`), the `type` literal, body
   field **names** and value **types**, ordering, and whether it arrived on the signaling WebSocket
   or the WebRTC data channel. Record a REST verb/path only if a REST call actually appears.
5. Run every frame through `redact_frame` (shape-only) before writing anything down, then delete the
   raw captures.
6. Confirm or correct every row of *Facts to confirm*, then update this record, `ring-protocol-notes.md`
   §4.3 and §10.2, and file the follow-up implementation issue.
7. If the hardware exposes no PTZ or no talk, record that explicitly — a missing device is not a
   missing command.

## Facts to confirm

| Fact | Observed |
|---|---|
| PTZ command message type and envelope | _pending_ |
| PTZ payload field names | _pending_ |
| Talk start/stop semantics | _pending_ |
| go2rtc audio-backchannel feasibility | _pending_ |

## Redaction rules

Captured frames and bodies are not committed.

- Tokens, bearer values, refresh tokens, session ids, query signatures, account ids and real device
  ids never appear in this record, in the protocol notes, in tests or in git history.
- The record uses `<device_id>`-style placeholders only, and synthetic identifiers in examples.
- Fixtures are redacted through `redact_frame`, and only the resulting shape is committed.
- No captured body is quoted, in whole or in part. Only message type names, field names and value
  types may be recorded.
- If a capture cannot be redacted to that standard it is not committed at all.

## Open questions

- Which message type carries PTZ — `rpc`, `camera_options` or `stream_options`?
- What does a PTZ payload look like, and does a verb vocabulary exist at all?
- Is PTZ capability per-model or per-firmware?
- Is `mic_enable` idempotent, a toggle, or does it require a paired stop?
- What does `mic_overridden` actually assert — preemption by another viewer, or mute state?
- Is talk audio a WebRTC audio track, a data-channel payload, or a go2rtc backchannel?
- Does either capability survive an `ice_restart`?
