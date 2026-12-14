# Subscription-free local detection

Lookout can detect, classify, and record camera motion locally, without Ring
Protect or Wyze Cam Plus. The local path never reads provider cloud history: it
uses only local snapshot/stream access, the rolling frame buffer, the existing
vision cascade, and the normal `CameraEvent` store.

## Detection mode matrix

Per-camera `detection_mode` controls who owns the trigger:

| Mode | Local sampler | Provider cloud polling |
|---|---|---|
| `cloud` | no | yes |
| `local` | yes | no |
| `both` | yes | yes (`both` is the default when local detection is enabled globally) |

`null`/omitted inherits `continuous_recording.local_detection_enabled`: `true`
resolves to `both`, `false` resolves to `cloud`. `cloud` preserves the historical
behaviour exactly.

Other per-camera controls:

- `detection_interval_seconds` — seconds between samples. `0` uses the provider
  default (6.0 s for Ring snapshots, the buffer cadence for stream cameras).
- `sensitivity` — `0.5` keeps the global `motion_threshold`; higher values lower
  the effective threshold, lower values raise it.
- `detection_cooldown_seconds` — minimum seconds between candidates. `null`
  inherits `continuous_recording.candidate_cooldown_seconds`.
- `detection_clip_seconds` — clip length after a trigger. `null` uses
  `record_duration`.
- `detection_ai_enabled` — when `false`, candidates are stored as unclassified
  motion events and the vision cascade is skipped.

## Ring: snapshot sampling and on-demand clips

Ring cameras are not segmented. The local sampler calls the Ring snapshot lane
(REST when `ring.snapshot_rest` is enabled, otherwise the go2rtc bridge frame)
on a start-to-start cadence. The ~5.8 s snapshot latency is part of the
interval, not added to it, and pressure backoff does not shorten it. A single
snapshot can be enough to trigger (`min_frames` is 1 for Ring) because a 6 s
cadence cannot satisfy a multi-frame streak during a walk-through; AI is the
false-positive filter for that single-frame path.

After a candidate, the clip is an on-demand `record_clip` session. It starts
before AI ingestion and is awaited afterwards, so a slow vision tier does not
delay the post-trigger session. E2EE or stream failures surface as sampling
errors and are counted/backed off; nothing is claimed as a ding.

## Wyze/generic: buffered stream sampling

Stream cameras feed the existing rolling `FrameRing` at `buffer_fps` through the
go2rtc `NativeStreamManager.frame()` path. Each buffered frame is scored, and a
candidate keeps the trigger frame plus the pre/post `clip_window` already in
memory, so the clip includes the approach. Detection does not require
continuous recording: `continuous_recording: false` only removes the FFmpeg
segment supervisor, not the sampler.

## Dedupe

Local candidates are deduped against provider events within
`continuous_recording.dedupe_window_seconds`:

- A local candidate inside the window of an existing provider event is
  suppressed (`deduped` counter).
- A provider event that arrives after a local event adopts the local event id,
  so the repository keeps one row.
- Synthetic local ids are deterministic per camera/timestamp/sequence and
  unique per emitted candidate, including two candidates inside one dedupe
  window.

## Story media alignment

The persisted clip is the source of truth for every story timestamp:

- Manual captures and provider clips probe the saved file (`ffprobe` through
  `ClipFrameExtractor.probe_duration`) and store the actual payload as
  `clip_started_at`, `clip_duration_seconds`, `clip_partial`, and
  `clip_partial_reason`; the requested span is retained separately as
  `clip_requested_duration_seconds` and the resolved span (which activity may
  widen) as `clip_resolved_span_seconds`. A provider clip's timeline starts at
  the event timestamp because that is the only start time the provider API
  exposes.
- A manual clip anchored at "now" fills its requested span from pre-roll and
  ends at the last buffered frame, so it never waits for post media that cannot
  exist. Its reported `window.pre + window.post` equals `clip_duration_seconds`
  exactly. A short buffer is marked `partial` with `buffer_underflow`, and a
  frontier older than `buffer_max_staleness_seconds` with `stale_buffer`;
  event-timestamp anchors keep the pre/post policy and `pre_roll_unavailable`.
- The analysis window is clamped to the media span. A story is `partial` with
  one of `clamped_to_media`, `analysis_window_subset`, `media_bounds_invalid`,
  or `media_duration_unavailable` when it does not cover the full known media.
  Serialization drops timeline actions outside the window and clamps track
  edges, so no story timestamp can lie outside the saved media.
- A `leaves` action requires sustained absence: at least two consecutive
  sampled frames after the track's last observation, spanning at least two
  seconds from the absence onset. The entity must not be detected in the final
  sampled frame, and the action is timestamped at the absence onset rather than
  at the last sighting. An entity still visible at the clip end never "leaves".
- A parked object that is present from the first sampled frame produces no
  entry, stop, approach, or departure action; the story falls back to a neutral
  presence summary such as "A vehicle was tracked for 11 s."
- The summary names every salient entity. A track is salient when
  `frame_count >= 2` or `max_confidence >= 0.5`; if none qualify, all tracks
  are used. Groups are ordered by frame count, then confidence, then first
  appearance, so a person is never silently dropped in favour of a pet.
- Pass 2 derives a best-effort `exits_vehicle` relationship from bbox geometry
  only. A salient person or pet is associated with a vehicle when its **first**
  observation is occupied by that vehicle (at least half of the subject's box
  overlaps it, or its centre is inside the vehicle box) and the subject then
  separates from the vehicle for two consecutive sampled frames. The vehicle
  must still be observed near the separation and must not have moved more than
  0.05 between the emergence and separation samples. A person who merely walks
  past a parked car has no first-frame occupancy and is never said to exit it;
  a car that drives away before the people cannot prove an exit. The vehicle
  track itself receives no motion action from the relationship.
- Subjects associated with the same vehicle render as one grouped clause, with
  counts or names (`2 people and a pet exited a vehicle.`,
  `Alvin and Mochi exited a vehicle.`). Subjects associated with different
  vehicles are never merged, and a track's other actions (for example `leaves`)
  keep their own clause. A matcher-supplied name is used only when the matcher
  actually supplied one; otherwise the narrative stays `A person` / `a vehicle`.
- The detector has **no door class** and no action head, so the story never
  emits a `door`/`door_opens` action. `exits_vehicle` is the only supported
  vehicle-interaction action and is inferred from emergence geometry; a door
  opening is never fabricated. The `to_dict()` payload exposes the derived
  associations as an additive `relationships` list, and both ingest-time
  serialization and the read-time media clamp drop associations outside the
  story window.
- If `ffprobe` is unavailable, captures still succeed but the affected story is
  marked partial instead of claiming a duration the media cannot prove.

## AI toggle

AI runs inside `EventProcessingService.classify_raw_event`, reusing the light-ML
detector, vision cascade, face recognition, and audio path. `detection_ai_enabled:
false` sets a payload-level `skip_ai` only for local candidates; provider
payloads are never affected. The event is still persisted and broadcast as
pass 1, with `metadata["abstain_reason"] == "ai_disabled_for_camera"`, and the
pass-2 enrichment/notification is skipped.

An AI-enabled candidate whose cascade abstains with `no_detections` or
`unmapped_detections` is a no-detection result, not a false positive: it is
dropped before a row, snapshot, clip or SSE broadcast is written, and the
`ai_runs` counter records the pass without a classification. A no-detection
vision result never overrides a meaningful provider tag (`Pet`, `Person`,
`Vehicle`): the result is demoted to an abstention so tag promotion still
resolves the event. `detection_ai_enabled: false` remains the explicit
exception and still stores its unclassified motion event.

## Observability

`/health` and `/api/continuous/status` expose per camera: detection `mode`,
`running`, `sampling_interval_seconds`, `threshold`, `min_frames`,
`cooldown_seconds`, `candidates`, `deduped`, `dropped_busy`, `sampling_errors`,
`consecutive_sampling_failures`, `ai_runs`, `ai_classified`, `ai_skipped`,
`recorded`, `last_motion_at`, `last_ai_at`, `last_recorded_at`,
`last_sampling_error`, `last_sampling_error_at`, `last_successful_sample_at`,
`last_sampling_recovered_at`, `sampling_status`, and `sampling_status_detail`.
The recording summary aggregates `local_candidates`, `deduped`,
`sampling_errors`, `ai_runs`, `ai_classified`, and `recorded`, and the same
detection block is merged into the sibling per-camera payload for the #176
watchdog.

`sampling_errors` is cumulative and monotonic. `last_sampling_error` is the
most recent safe token (for example `MediaCaptureError` or `empty_frame`), never
a URL or credential, and it survives a recovery as history.
`consecutive_sampling_failures` is the current failure streak (reset to `0` on
every successful sample). Recovery is proven by
`last_sampling_recovered_at`/`consecutive_sampling_failures == 0`, while
`sampling_status`/`sampling_status_detail` distinguish `failing`
(`"<n> consecutive capture error(s); last <token> <age> ago; retrying with
backoff"`), `ok` (including `"recovered from <token>"`), and `unknown`
(`"awaiting first sample"`).

The first failure of a streak logs one `WARNING` with the safe token and
"retrying with backoff"; recovery logs one `INFO` with the streak length. The
raw exception, stream URL, and credentials are never logged.

A local-only native camera does not require a native event poller, so a
subscription-free deployment is not marked unhealthy for a missing poller.

## Storage and retention

Local snapshots are written to `snapshots/events/` and clips to `events/` under
the configured persistent media root, using the standard
`/media/snapshots/events/...` and `/media/events/...` URI forms. They are served
by the existing media route and resolved by `media_path_candidates`, so the
existing retention sweep includes them.

## Doorbell fallback

The Ring `push_event`/FCM transport remains out of scope. A doorbell camera
covered by local detection produces a normal local motion event
(`metadata["kind"] == "local_motion"`); no ding event is synthesized or
claimed.

## Tiled inference (opt-in)

For the opt-in tiled local-detector mode (default off), its latency budget, and
the measurement procedure, see
[local-detection-tiled-inference.md](local-detection-tiled-inference.md).
