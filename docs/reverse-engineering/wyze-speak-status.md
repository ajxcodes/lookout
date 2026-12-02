# Wyze speak / two-way audio status (research + go/no-go)

**Issue:** #73 (parent #67, phase 11)
**Status:** NO-GO (both lanes); inventory recorded, media stack not adopted
**Decision:** **NO-GO** — no hold-to-talk surface is wired; the media stack is `none`.
**Protocol reference:** `docs/reverse-engineering/wyze-protocol-notes.md` §3, §6, §10, §11, §15.4
**Created:** 2026-12-02
**Live-validation deadline:** 2026-12-16

## Why this record exists

Issue #73 is a **research + go/no-go** issue, not a speak implementation. Wyze speak is the phase-11
capability whose command layer is documented and whose media layer does not exist in Lookout.

Speak is fully described at the command layer and unimplementable at the media layer.

No on-device capture was performed for this issue.

Every fact that was not captured is marked `UNVERIFIED`, including the `SpeakerStatus` enum values'
per-value UI meaning and the `SPEAKER_CONTROL_STATE` event payload shape. What follows is an
inventory of what the static analysis established (protocol notes §3, §6, §11, §13), an evaluation
of the three media-stack candidates, and a written verdict for each lane.

The two verdicts are independent: a go for the modern lane never implies a go for the legacy lane.

The sections that describe a future implementation are a specification, not behaviour. Nothing in
this issue adds an executable surface.

## Confirmed speak inventory

Every row below is a command name, field name or enum member confirmed by static analysis of the
Android APK. A row is `UNVERIFIED` for the capability itself whenever the *name* is known but the
*wire semantics* were not captured. No body or value is recorded here.

### Modern lane (Agora, V3-class)

| Capability | Direction | Message / field | Source class | Evidence | Status |
|---|---|---|---|---|---|
| Speak enable request | client→camera | `speech_control` with `{uid: <int rtc_client_uid>, status: "ENABLED"}` | `SpeechControlCameraProperty` | §3, §6, §13 | command confirmed; camera ACK **UNVERIFIED** |
| Speak disable request | client→camera | `speech_control` with `{uid: <int rtc_client_uid>, status: "DISABLED"}` | `SpeechControlCameraProperty` | §3, §6, §13 | command confirmed; release ordering **UNVERIFIED** |
| Speak request response | camera→client | `{result}` | `SpeechControlCameraProperty` | §6, §13 | field confirmed; value domain **UNVERIFIED** |
| Speaker status enum | camera→client | `SpeakerControlCameraProperty.SpeakerStatus` ∈ `NO_EXISTENCE`, `OCCUPIED`, `SUCCESS`, `STOP`, `FAILED`, `UNKNOWN` | `SpeakerControlCameraProperty` | §6, §13 | enum confirmed; per-value UI meaning **UNVERIFIED** |
| Speaker state event | camera→client | `SPEAKER_CONTROL_STATE` | UI layer | §6 | name confirmed; payload shape **UNVERIFIED** |
| Voice-communication profile | client-local | `setCameraAudioUseVoiceCommunication(true)` | RTC engine | §6 | call confirmed; effect on camera **UNVERIFIED** |
| Local mic publish | client→camera | `muteLocalAudioStreamEx(false)` plus publish of the local audio track into the same channel | RTC engine | §6 | call sequence confirmed; codec **UNVERIFIED** |
| Speak audio transport | client→camera | the existing Agora channel; no separate stream URL | Agora RTC | §6, §11 | transport confirmed; publish path **UNVERIFIED** |
| Speak REST path | — | **none recovered** | — | §6, §11 | **UNVERIFIED** |

No speak REST path was recovered: speak rides the existing channel and has no separate stream URL or endpoint.

### Legacy lane (HLApi / Hualai)

| Capability | Direction | Message / field | Source class | Evidence | Status |
|---|---|---|---|---|---|
| Talk channel open | client→camera | `openSpeakerConnectionAsync` | `HualaiNetworkThread` | §6 | name confirmed; wire encoding **UNVERIFIED** |
| Talk channel close | client→camera | `closeSpeakerConnectionAsync` | `HualaiNetworkThread` | §6 | name confirmed; pairing **UNVERIFIED** |
| Talk channel state | local | `OPENING` → `OPENED` → `CLOSING` / `CLOSED` | HLApi session `Loo5` | §6 | states confirmed; transitions **UNVERIFIED** |
| Talk codec | — | **not resolved statically** | native HLApi | §6 | **UNVERIFIED** |
| gwell P2P publish path | client→camera | **none recovered** | — | §6, §11 | **UNVERIFIED** |

## Near-misses that are not speak

Three nearby facts must not be mistaken for a talk command:

- `startAudioListen()` (§6) is the receive-side flag for listening to the camera mic. It is the
  opposite direction of speak and never satisfies the speak gate.
- `CameraConfig.record_audio` / `TranscodeConfig.record_audio` and `AudioClassifierPort`
  (`adapters/audio_classifier.py`, YAMNet) analyse the camera's own inbound audio. They neither
  capture a local mic nor publish a track.
- The YAMNet `speech` label in `config/schema.py` is an acoustic classification label, not a talk
  capability.

## Media stack evaluation

| Candidate | Verdict | Why |
|---|---|---|
| `Agora Linux SDK` bridge | **REJECTED** | adds a vendor-native RTC SDK, a publish pipeline and a licence/distribution decision to the server; it is the same gate as SD playback (§11.2, §15.3) and is not adopted by this issue |
| `gwell P2P` / TUTK pass-through | **REJECTED** | legacy v2/Pan-class only; Lookout owns no TUTK publish channel, the go2rtc `wyze://` source is ingest-side, and the codec is negotiated natively inside HLApi (§6) |
| go2rtc publish / RTSP backchannel | **REJECTED** | the embedded manager writes an ingest-only config (`streams:` + `preload:` in `NativeStreamManager._write_config`) and exposes stream, frame and segment APIs only; no source is configured with a backchannel |
| `none` (chosen) | **SELECTED** | no publish-capable media plane exists in Lookout; a command-only talk path would enable a control that cannot carry audio |

The Agora Linux SDK decision is not adopted by this issue. It is a separate, larger decision shared
with SD playback (§11.2, §15.3), and this research issue may not assume it.

## Per-lane go/no-go

The two verdicts are independent and were reached from the same protocol record.

| Wyze speak — modern Agora lane | NO-GO | no publish-capable RTC media plane to carry the local mic track |
| Wyze speak — legacy HL lane | NO-GO | no HL talk channel: the bridge exposes `motion_tagging` only |

**Modern lane.** The command sequence is known, but there is nowhere to send the audio. A
`speech_control` with `ENABLED` that is not followed by a published mic track makes the camera open
its speaker and play silence — a control that lies to the user. The verdict flips only when two
independent facts hold: a publish-capable RTC bridge that carries the mic track to the camera
speaker, **and** a captured `speech_control` request/response pair with its ordering. A capture
without a media plane is not a go, and a media plane without a capture is not a go.

**Legacy lane.** Lookout owns no HLApi talk channel. The one HL transport it does have
(`src/lookout/adapters/wyze_hl.py`) is an HTTP bridge boundary that exposes `motion_tagging` only,
and the talk channel's codec is negotiated natively inside the app. The verdict flips only on an HL
talk transport that Lookout controls, **plus** a captured `openSpeakerConnectionAsync` /
`closeSpeakerConnectionAsync` sequence and a resolved codec.

Neither lane's blocked step satisfies the other's: a media plane for the Agora channel leaves the HL
lane blocked, and an HL talk capture leaves the modern lane blocked.

## Effort estimate

| Work item | Estimate | Gate |
|---|---|---|
| Publish-capable RTC bridge (`Agora Linux SDK` or equivalent) | 3-5 weeks | independent decision, shared with SD playback |
| `AudioTalkPort` + `WyzeAgoraTalkAdapter` | 1-1.5 weeks | media plane |
| `AudioTalkService` (state machine, gating, audit) | 0.5-1 week | port |
| Route + SPA hold-to-talk (`getUserMedia`, pointer and keyboard, mic release) | 0.5-1 week | service |
| On-device validation across model families | 0.5 week | everything above |
| **Total after the media gate** | **2.5-4 weeks** | |
| **Total including the media gate** | **5.5-9 weeks** | |

The estimate assumes one engineer, no vendor SDK support contract, and the existing audited write
path. It excludes the SD playback work the same gate would unlock.

## What is NOT shipped

This issue adds no executable surface at all:

- no `AudioTalkPort`;
- no `AudioTalkService`;
- no `WyzeAgoraTalkAdapter`;
- no `TalkMediaTransport`;
- no `talk_adapters` map;
- no `POST /api/cameras/{camera_id}/talk` route;
- no `CameraConfig.talk_enabled`;
- no `WyzeConfig.agora_talk`;
- no `wyze_talk_start` / `wyze_talk_stop` audit action;
- no UI control;
- no media publish path.

## Reuse contract (future GO only)

A future implementation joins the existing vertical instead of opening a parallel one.

- Port: `AudioTalkPort` declared `@runtime_checkable` in `src/lookout/ports/egress.py`, with
  `start_talk` and `stop_talk` returning an `AudioTalkResult` that carries `state`, `supported`,
  `reason` and `detail`.
- Service: `AudioTalkService` in `src/lookout/domain/audio_talk_service.py` is the only entry
  point. Every call passes `_ensure_enabled` (HTTP 403 while `CameraConfig.talk_enabled` is false),
  `_talk_adapter` (per-camera map, 501 when absent) and `_audit`.
- Adapter: `src/lookout/adapters/wyze_agora_talk.py::WyzeAgoraTalkAdapter(AudioTalkPort)` owns the
  `speech_control` envelope and the `SpeakerStatus` mapping. It delegates media to an injected
  `TalkMediaTransport` protocol with `publish_mic` and `unpublish_mic`, mirroring
  `CameraPositionTransport` in `src/lookout/adapters/wyze_agora_ptz.py`, so the RTC engine can be
  replaced without touching protocol code.
- Registration: `build_wyze_talk_adapter(...)` next to `build_wyze_ptz_adapter` in
  `src/lookout/adapters/wyze_native.py`, selected by `WyzeConfig.agora_talk` (`default false`),
  with a per-camera `talk_adapters` map built in `src/lookout/adapters/web/app.py` beside the
  existing `ptz_adapters` map.
- Route: one route, `POST /api/cameras/{camera_id}/talk`, accepting
  `{"action": "start"|"stop"}`. `PtzControlService` must not grow talk methods.
- Audit: writes flow through `AudioTalkService._audit` with the fixed action names
  `wyze_talk_start` and `wyze_talk_stop`. No silent command path.

No port is added speculatively.

## Push-to-talk lifecycle (contract)

```text
IDLE --start--> REQUESTING --SUCCESS--> TALKING --stop--> STOPPING --> IDLE
REQUESTING --OCCUPIED--> OCCUPIED --> IDLE
REQUESTING --FAILED--> FAILED --> IDLE
REQUESTING --NO_EXISTENCE--> IDLE
TALKING --error or session end--> STOPPING --> IDLE
```

- I1: `exactly one talk session per camera`; a `start` while the state is not `IDLE` is a no-op
  returning the current state.
- I2: every `ENABLED` is `paired` with a `DISABLED` on release, pointer cancel, page hide, camera
  switch, camera removal and error.
- I3: the local mic track is `stop tracks`-ed on every exit from `REQUESTING`, `TALKING` and
  `STOPPING`; no orphaned `getUserMedia` stream survives.
- I4: no mic capture starts before the camera acknowledges `ENABLED` with `SUCCESS`.
- I5: `OCCUPIED` releases immediately and shows "another viewer is talking"; it does not retry.
- I6: `STOPPING` is bounded by one command round-trip; a timeout ends the session and logs one
  line.

`SpeakerStatus` → UI mapping:

| `SUCCESS` | `TALKING`; hold-to-talk stays live |
| `OCCUPIED` | release and show "another viewer is talking" |
| `STOP` | `IDLE`; the release completed |
| `NO_EXISTENCE` | hide the control: the camera has no speaker |
| `FAILED` | `IDLE` with a transient error; no auto-retry |
| `UNKNOWN` | `IDLE`; one log line, no user-facing error |

## Capability gating contract (future implementation)

Gating is **per-model** and comes from the camera record, never from a guess:

- Gating is `per-model`: the signal is `CameraConfig.native_model`, backfilled by discovery and
  resolved against a `WyzeConfig.talk_models` allowlist that mirrors `motion_tag_models` and
  `sd_coverage_models`. An unknown or unlisted model is unsupported; there is no optimistic
  default.
- `CameraConfig.talk_enabled` is `default false`; `WyzeConfig.agora_talk` is `default false`.
  With a flag off no adapter is constructed and no `speech_control` is sent.
- Read behaviour for an unsupported camera: HTTP 200 with `supported: false` and
  `reason: "unsupported"`. Unsupported is a state, not an error.
- Write behaviour for an unsupported camera: `501`, and no config mutation happens on that path.
- UI behaviour: the control is `hidden` (preferred) or `disabled` with a visible reason. Never an
  enabled control that fails on use.
- There is `no retry` loop and `no error spam`: at most one capability probe per session and one
  log line per unsupported camera.

No cross-vendor inference is permitted: Ring's `mic_enable` / `mic_overridden` (#132) is Ring, and
`wyze_native.py::_run_action` is Wyze device management — neither is evidence about speak.

## Operator on-device capture protocol

This is an operator procedure. The agent does not perform it, and its results are committed only
after redaction.

1. Use a throwaway Wyze account with one V3-class camera and one legacy camera; never the primary
   account.
2. Instrument the app's RTC data channel and the `SPEAKER_CONTROL_STATE` UI layer, or run a
   consented harness that replays an authenticated session; `adb logcat` reproduces the UI events
   but not the JSON body.
3. Trigger one action at a time with a marker between them: talk press, talk release, a second
   viewer pressing talk while the first holds, and a release after the camera is unplugged.
4. Record per frame only: direction, channel, the command literal, body field **names** and value
   **types**, ordering, and the `SpeakerStatus` value; record a REST verb/path only if a REST call
   actually appears.
5. Redact before writing anything down, then delete the raw captures.
6. Confirm or correct every row of *Facts to confirm*, then update this record, §6 and §15.4, and
   file the follow-up implementation issue.
7. If the hardware has no speaker, record that explicitly — a missing device is not a missing
   command.

## Facts to confirm

| Fact | Observed |
|---|---|
| Modern `speech_control` request body field types | _pending_ |
| Modern `speech_control` response `result` value domain | _pending_ |
| `SPEAKER_CONTROL_STATE` payload shape and event ordering | _pending_ |
| `SpeakerStatus` per-value UI meaning on release | _pending_ |
| Whether the camera accepts a talk track from a second viewer | _pending_ |
| Legacy talk channel wire encoding and codec | _pending_ |
| Whether go2rtc can publish to a Wyze camera at all | _pending_ |

## Redaction rules

Captured frames and bodies are not committed.

- Tokens, bearer values, refresh tokens, session ids, query signatures, account ids and real device
  ids never appear in this record, in the protocol notes, in tests or in git history.
- Placeholders are `<device_id>`-style only, and examples use synthetic identifiers.
- The fixture carries field names and value types only; it quotes no captured value.
- No captured body is quoted in whole or in part.
- If a capture cannot be redacted to that standard it is not committed at all.

## Open questions

- What is the `speech_control` response `result` value domain, and what does each value mean?
- Is `ENABLED` idempotent, or is it a toggle that requires a paired `DISABLED`?
- Does a second `ENABLED` while the speaker reports `OCCUPIED` preempt the first viewer?
- Does the modern lane survive an RTC reconnect or a token renewal mid-session?
- What codec does the legacy talk channel negotiate, and is it fixed per model?
- Can any go2rtc source publish to these cameras, or is go2rtc ingest-only for Wyze?
- Is speaker capability per-model or per-firmware?

## Decision log

- **Date:** 2026-12-02.
- **Modern Agora lane:** NO-GO — the command layer is confirmed; no publish-capable RTC media plane
  can carry the local mic track to the camera speaker.
- **Legacy HL lane:** NO-GO — no HL talk channel is reachable: the bridge exposes `motion_tagging`
  only, and the talk codec is negotiated natively.
- **Media stack:** `none`. The Agora Linux SDK is the only candidate that could carry a mic track,
  and it is not adopted here.
- **Re-open conditions:**
  - (a) a written media-plane decision that adopts a publish-capable RTC bridge shared with SD
    playback;
  - (b) an operator capture of the `speech_control` request/response pair with ordering;
  - (c) a proven path that carries the mic track to a camera speaker.

Re-open when all three hold.
