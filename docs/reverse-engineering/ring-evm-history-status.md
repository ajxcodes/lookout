# Ring EVM history / cloud media status

**Status:** MEASURED
**Decision:** GO
**Accepted history candidate:** none
**Accepted feed candidate:** feed_repro

The Ring EVM lane is implemented and offline-validated. The live measurement
ran on 2026-12-01 against the operator's live host with the container stopped,
the refresh token rotated and handed back, and the container restarted
(`consecutive_failures: 0`). The **activity feed is accepted**: every feed `GET`
candidate returned HTTP 200 with `application/json`, including `bare`, which is
the exact #77 request; the one `POST` candidate (`feed_post`) measured 405. The
**history event-query paths are `UNAVAILABLE`**: every `POST`/`GET` candidate on
`evm/v3/history/events`, `evm/v2/history/events`, `evm/v2/events` and
`evm/v3/history/devices/{id}` was contract-rejected, so
`PINNED_HISTORY_PROBE_CANDIDATE` is `None`. The only 2xx history path is
`GET evm/v2/history/locations/{device_id}` (200, JSON, zero events in the
window). **`Decision: GO` therefore applies to the activity feed only; it is
not a history GO.**

The feed's blocking defect was the **response envelope**, not the request: the
live body is `{"events": {"<event-id>": {...}, ...}, ...}` — `events` is a
mapping keyed by event id, and media lives under
`visualizations_with_context.visualizations.cloud_media_visualization.media`
(and `local_media_visualization`). The parser now accepts that one measured
mapping shape and lifts the nested media; the post-fix re-run therefore
reported `accepted` with 50 and 100 events instead of `empty_payload`, and the
live deploy ingested a real event through it (see
[Live end-to-end verification](#live-end-to-end-verification)).

## Probe

`scripts/ring_evm_probe.py` is operator-only (not packaged). It issues one
request per candidate and records a redacted row. Credential sources:

1. `RING_ACCESS_TOKEN` / `RING_HARDWARE_ID` / `RING_DEVICE_ID` for a dev
   account.
2. `--config <lookout-config.yaml>` with `--persist-token <same path>`: the
   configured refresh token is exchanged **exactly once**, and the rotated
   refresh token is written back atomically (temp file in the same directory,
   mode `0600`, `os.replace`) **before any probe request**. `--config` refuses
   to start without `--persist-token`; no token or OAuth response is printed.

```bash
# Full matrix (env credentials).
uv run python scripts/ring_evm_probe.py --group control
uv run python scripts/ring_evm_probe.py --group history_headers
uv run python scripts/ring_evm_probe.py --group history_shape
uv run python scripts/ring_evm_probe.py --group feed

# Config-mode hand-back (run only with the lookout container stopped).
uv run python scripts/ring_evm_probe.py \
    --config /data/config.yaml --persist-token /data/config.yaml --group control
```

Offline modes need no credential and no network:

```bash
uv run python scripts/ring_evm_probe.py --dry-run
uv run python scripts/ring_evm_probe.py --self-check
```

The report is one JSON object per line at
`$HOME/.local/state/lookout/ring-evm-probe/probe-<utc>.jsonl` (directory
`0700`, file `0600`); `--out` inside the repository is refused. Each row records
the candidate id, method, path template, header **names**, param names, body key
names, status, content type, content length, a redacted `location`, a bounded
body **shape** (keys/types/lengths, max depth 6, max 200 nodes), event count and
verdict. No token, refresh token, hardware id, device id, signed URL or response
value is recorded. Requests are sequential with `--delay 1.5`, capped at
`--max-requests 30`, and the run stops on HTTP 429.

Exit codes: `0` ok, `2` missing environment/arguments, `3` a control request
failed (or the run could not start), `4` stopped on HTTP 429, `5` Ring rejected
the credential.

## Candidate matrix

Controls run first; a control that is not 2xx aborts the run with exit code `3`.

| ID | Method | Path | Profile | Isolates |
|---|---|---|---|---|
| `control_doorbot_history` | GET | `clients_api/doorbots/{device_id}/history` | `legacy_star` | Token/account control that must be 200. |
| `control_ring_devices` | GET | `clients_api/ring_devices` | `legacy_star` | Account reachability control. |
| `history_repro` | POST | `evm/v3/history/events` | `bare` | Exact #77 deploy request. |
| `history_hardware` | POST | `evm/v3/history/events` | `hardware` | Adds `hardware_id` only. |
| `history_legacy` | POST | `evm/v3/history/events` | `legacy` | Adds the working UA profile. |
| `history_legacy_version` | POST | `evm/v3/history/events` | `legacy_version` | Adds `client-api-version: 11`. |
| `history_star_accept` | POST | `evm/v3/history/events` | `legacy_star` | `accept: */*` parity. |
| `history_minimal` | POST | `evm/v3/history/events` | `legacy` | Required fields from a 400 body. |
| `history_limit_offset` | POST | `evm/v3/history/events` | `legacy` | No time window. |
| `history_epoch_start` | POST | `evm/v3/history/events` | `legacy` | Time format. |
| `history_source_int` | POST | `evm/v3/history/events` | `legacy` | Identifier type. |
| `history_doorbot_id` | POST | `evm/v3/history/events` | `legacy` | Identifier key. |
| `history_v2_post` | POST | `evm/v2/history/events` | `legacy` | Version path. |
| `history_v2_events_post` | POST | `evm/v2/events` | `legacy` | Event-query path. |
| `history_v3_get` | GET | `evm/v3/history/events` | `legacy` | Verb. |
| `history_v3_devices_get` | GET | `evm/v3/history/devices/{device_id}` | `legacy` | Device-scoped path. |
| `history_v2_locations_get` | GET | `evm/v2/history/locations/{device_id}` | `legacy` | Known EVM v2 family. |
| `feed_repro` | GET | `evm/v2/activity_feed/events` | `bare` | Exact #77 feed request. |
| `feed_legacy` | GET | `evm/v2/activity_feed/events` | `legacy` | Header set. |
| `feed_legacy_version` | GET | `evm/v2/activity_feed/events` | `legacy_version` | Version header. |
| `feed_no_params` | GET | `evm/v2/activity_feed/events` | `legacy` | Accepted envelope with no filters. |
| `feed_source_only` | GET | `evm/v2/activity_feed/events` | `legacy` | Required parameters. |
| `feed_device_id` | GET | `evm/v2/activity_feed/events` | `legacy` | Identifier key. |
| `feed_post` | POST | `evm/v2/activity_feed/events` | `legacy` | Verb. |

Profiles: `bare` = `accept: application/json` + bearer + `android:com.ringapp`;
`hardware` = `bare` + `hardware_id`; `legacy` = `accept: application/json` +
bearer + `android:com.ringapp:6.62.0` + `hardware_id`; `legacy_star` = `legacy`
with `accept: */*`; `legacy_version` = `legacy` + `client-api-version: 11`. A
JSON body always adds `content-type: application/json`.

## Measured status

Measured on 2026-12-01 against the operator's live host (live account,
container stopped for each batch, rotated token handed back before restart).
Values below are status / content-type / verdict / event count only, copied
from the redacted JSONL.

The `control_doorbot_history` control was observed at 404 with no recorded
content type because the config `device_id` is not the `device_api_id`. Because
a plain `--group` batch aborts with exit `3` when a control is not 2xx, the
candidates were run with `--only` and the 2xx account control instead:

```bash
# History batch; control_ring_devices (200) is the 2xx control, while
# control_doorbot_history (404) is listed in the table but never used to gate.
uv run python scripts/ring_evm_probe.py --only \
  control_ring_devices,history_repro,history_hardware,history_legacy,\
history_legacy_version,history_star_accept,history_minimal,history_limit_offset,\
history_epoch_start,history_source_int,history_doorbot_id,history_v2_post,\
history_v2_events_post,history_v3_get,history_v3_devices_get,\
history_v2_locations_get

# Feed batch, same 2xx control.
uv run python scripts/ring_evm_probe.py --only \
  control_ring_devices,feed_repro,feed_legacy,feed_legacy_version,\
feed_no_params,feed_source_only,feed_device_id,feed_post
```

That is why the table below carries every candidate even though
`control_doorbot_history` was rejected: it was measured in its own exploratory
`--only` run, not as the gate for the batches.

| ID | Status | Content-Type | Verdict | Events |
|---|---|---|---|---|
| `control_doorbot_history` | 404 | - | contract_rejected | - |
| `control_ring_devices` | 200 | application/json | empty_payload | — |
| `history_repro` | 400 | text/html | contract_rejected | — |
| `history_hardware` | 400 | text/html | contract_rejected | — |
| `history_legacy` | 400 | text/html | contract_rejected | — |
| `history_legacy_version` | 400 | text/html | contract_rejected | — |
| `history_star_accept` | 400 | text/html | contract_rejected | — |
| `history_minimal` | 400 | text/html | contract_rejected | — |
| `history_limit_offset` | 400 | text/html | contract_rejected | — |
| `history_epoch_start` | 400 | text/html | contract_rejected | — |
| `history_source_int` | 400 | text/html | contract_rejected | — |
| `history_doorbot_id` | 400 | text/html | contract_rejected | — |
| `history_v2_post` | 404 | (none) | contract_rejected | — |
| `history_v2_events_post` | 400 | text/html | contract_rejected | — |
| `history_v3_get` | 405 | (none) | contract_rejected | — |
| `history_v3_devices_get` | 404 | (none) | contract_rejected | — |
| `history_v2_locations_get` | 200 | application/json | accepted_empty | 0 |
| `feed_repro` | 200 | application/json | accepted | 50 |
| `feed_legacy` | 200 | application/json | accepted | 50 |
| `feed_legacy_version` | 200 | application/json | accepted | 50 |
| `feed_no_params` | 200 | application/json | accepted | 100 |
| `feed_source_only` | 200 | application/json | accepted | 100 |
| `feed_device_id` | 200 | application/json | accepted | 100 |
| `feed_post` | 405 | (none) | contract_rejected | — |

Verdicts: `accepted` (2xx JSON list with ≥1 event), `accepted_empty` (2xx JSON
list, zero events), `empty_payload` (2xx JSON without a recognised list),
`auth_rejected` (401/403), `contract_rejected` (other 4xx), `rate_limited`
(429), `upstream_error` (5xx), `non_json` (2xx non-JSON), `redirect` (3xx),
`network_error`, `not_run`. The first feed measurement recorded `empty_payload`
because the probe's counter at measurement time did not yet recognise the
mapping envelope; the request itself was accepted (200, `application/json`)
with each feed candidate's assigned profile (`bare`, `legacy` and
`legacy_version`). The probe's counter now counts the mapping envelope, so the
post-fix re-measurement reported `accepted`: `feed_repro`, `feed_legacy` and
`feed_legacy_version` each returned 50 events, while `feed_no_params`,
`feed_source_only` and `feed_device_id` each returned 100 events. The `POST`
feed candidate (`feed_post`) remained 405.

## Accepted contract

**Activity feed (GO):** `GET {api_url}/evm/v2/activity_feed/events`, the
`feed_repro` candidate and the exact #77 request. Header profile `bare`:
`accept: application/json`, bearer authorization and
`user-agent: android:com.ringapp`. Query params are `sourceId`, `limit`,
`offset` and `startTime`; the measured response was HTTP 200
`application/json` for the profiles the feed candidates actually use —
`bare`, `legacy` and `legacy_version`. No feed candidate uses the `hardware` or
`legacy_star` profile.

Measured envelope (keys only, no values):

```text
{
  "events": {
    "<event-id>": {
      "id": string,
      "start_time": string,
      "end_time": string,
      "type": string,
      "subtype": string,
      "deletion_status": string,
      "favorite_status": string,
      "affected_entities": array,
      "visualizations_with_context": {
        "visualizations": {
          "cloud_media_visualization": {"media": array, "schema": string},
          "local_media_visualization": {"media": array, "schema": string},
          "map_visualization": object,
          "potential_gap_visualization": object,
          "radar_visualization": object
        }
      }
    }
  }
}
```

`events` is a mapping keyed by event id, not a list. Media URLs are read only
from `visualizations_with_context.visualizations.cloud_media_visualization.media`
and `local_media_visualization.media`; they are never rendered in a diagnostic.

**History (UNAVAILABLE):** none. Every event-query candidate was rejected, so
`PINNED_HISTORY_PROBE_CANDIDATE` stays `None` and the client keeps its
offline-validated history candidate until a new path is measured.

## What is offline-validated

| Behaviour | Notes |
|---|---|
| `POST {api_url}/evm/v3/history/events` | Typed `RingEvmClient.get_events()`; response accepted as a bare array or an `events`/`items`/`data` envelope. A row whose present `sourceId` names another device is dropped. The measured live contract rejects this path (see above); the mapper is retained as a dormant, documented library. |
| `GET {api_url}/evm/v2/activity_feed/events` | Typed `RingEvmClient.get_activity_feed()`; the second source used when history returns no rows, including after a history error. Query params are `limit`, `offset`, optional `sourceId`, optional `startTime`. The measured response accepts the `events` mapping envelope, and media is lifted from `visualizations_with_context.visualizations.cloud_media_visualization.media` / `local_media_visualization.media`. Rows whose `sourceId` names a different device are dropped. |
| `GET {api_url}/evm/v2/history/events/{eventId}` | Typed `RingEvmClient.get_event()`; 404 returns `None`. |
| Media content-type allowlist | `video/mp4` / `application/mp4` (MP4), `application/x-mpegURL` and Apple/audio variants (HLS), `application/dash+xml` (DASH), `video/webm` (WEBM). Only MP4 is downloaded and it must carry the `ftyp` box. |
| E2EE media | `isE2ee: true` is skipped before any HTTP request with the fixed reason `e2ee_unsupported`; nothing is decoded or cached. |
| Fallback chain | Validated cloud MP4 → live go2rtc clip → snapshot. The existing `device.async_history()` mapping stays intact and is merged with EVM events, deduplicated on `eventId`. |
| Local URI invariant | A cloud URL never becomes `CameraEvent.media_uri`; only a `/media/events/...` path written from validated bytes does. |
| `cv_properties` | Always carries `detection_type`, `person_detected` and `other_motion`; `detection_details` is added only when the response carried `detectionDetails`/`detection_details`. `cv.profiles` stays in the raw `metadata["cv"]` dump. |
| Non-destructive CV merge | De-duplicating a legacy event against an EVM event overlays only non-`None` EVM CV values, so a legacy value is never erased. |
| `event_type` | A stable transport trigger (`ding`, `package`, `vehicle`, `animal`, `person`, `motion`, `unknown`) derived from `kind` + `detection_type`; `kind` still keeps the wire `eventType` verbatim. |
| Typed diagnostics | `RingEvmError` carries `reason`, `status_code` and `content_type`; messages keep their fixed prefixes and never include a URL, body, token or device id. |
| Redirect visibility | API calls do not follow redirects; a 3xx raises `RingEvmResponseError` with `reason="redirected"`. `fetch_media()` still follows signed CDN redirects. |
| Header parity | The client sends `hardware_id` when the token envelope carries it and the active profile user agent; `client-api-version` only when configured. `RingConfig.api_user_agent` keeps precedence. |

## Lane independence

`RingConfig.evm_history` (default `false`) gates the whole EVM lane. When it is
on, the EVM lane runs independently of `device.async_history()`: a legacy
transport error or an exhausted authz-profile rotation does not block EVM
results. Legacy history stays the fallback when EVM is off or yields nothing.
If both lanes fail, the legacy error is raised instead of reporting a silent
empty success. With the flag off no EVM client is constructed and the legacy
path is byte-identical. The failed EVM request logs only the exception type,
status and reason.

## Push pointer

The in-app SignalR `push_event` path is documented, not implemented, in
`docs/reverse-engineering/ring-push-event-status.md`. A future transport must
emit the same payload shape into `NativeEventPoller` and be feature-flagged off
by default.

## Open questions

1. Which history event-query endpoint (path, verb and body/params) Ring accepts.
   Every measured candidate on the current event-query paths was rejected; the
   only 2xx path was `GET evm/v2/history/locations/{device_id}`, which carried
   zero events in the window.
2. Why `POST evm/v3/history/events` returns 400. The response was `text/html`
   from the edge. The privacy-safe probe retained no body, so the 400 remains
   unexplained beyond the measured `400` / `text/html` edge response.
3. How the config `device_id` maps to the `device_api_id` the doorbot control
   expects (the control 404 is consistent with that mismatch).
4. Media-kind mapping for EVM rows. The live EVM event's media object carried
   `file_type: THUMBNAIL`, but the ingested row mapped `media.kind` to
   `unknown`. Mapping EVM media kinds is a follow-up; it did not block ingestion
   or the feed lane.

## Fail-safe default

`RingConfig.evm_history` defaults to `false`. With the flag off no EVM client is
constructed and no EVM request is made; `device.async_history()`, the go2rtc
clip and the snapshot fallback remain the whole path.

## Secrets

No token, refresh token, signed URL, account id, hardware id, device id or
response body is recorded here. The probe's JSONL report and this record contain
shape metadata only. The golden fixtures use the synthetic
`media.example.invalid` host and the literal
`sig=SYNTHETIC-NOT-A-REAL-SIGNATURE` query only to prove redaction.

## Decision

`GO` for the activity feed, `UNAVAILABLE` for the history event-query paths.

The measured feed contract is accepted and pinned to `feed_repro`; the parser
accepts its mapping envelope and nested media. The history event-query paths
are not accepted, so no history candidate is pinned and the history request
mapper remains offline-only. `RingConfig.evm_history` still defaults to `false`:
the probe proved the contract, not that production is enabled. Enabling the
flag enables the feed lane; a missing history endpoint is not a reason to
remove the flag or the dormant history code. Re-measure when a history endpoint
is proposed; until then this record does not guess one.

`Decision: GO` covers the **activity feed only**. The history event-query paths
remain `UNAVAILABLE`; this is not a history GO. The live end-to-end run (see
below) confirmed the enabled feed lane ingests a real EVM event, so AC3's first
branch is satisfied; the flag still ships default `false` (opt-in).

## Live end-to-end verification

The operator ran a post-fix live deploy from this worktree on the operator's
live host, re-measured the feed contract, then enabled the lane against the
real Ring account.

- **Date of the run:** 2026-12-01 (UTC), early hours.
- **Image digest or tag:** `localhost/lookout:issue126`, image id
  `1b632e50b33c39a3e2616f68a5b64494f89e72e87f1f56492fa65cb575b26fa2`, built
  from branch `task/126` at this diff and deployed as container `lookout-126`.
- **Config toggle used:** `ring.evm_history: true` in the deployed config,
  reverted to `false` after the measurement window.
- **Event count observed:** the EVM lane ingested one real Ring event for
  `front_door` with `metadata.metadata.sources == ["evm"]` and event id
  `7714177261674549617`. The media object carried `file_type: THUMBNAIL` and
  `is_e2ee: false`; the event was fetched through this diff's parser.
- **Reverted state after the run:** `ring.evm_history: false`, the original
  `lookout` container restarted, zero `EVM history unavailable` lines, Ring
  configured and no Ring auth errors.

During the enabled window the new typed logging reported, for both `front_door`
and `backyard`:

```text
Ring EVM history unavailable for '<camera>': RingEvmResponseError (status=400 reason=http_rejected)
```

That matches the measured `POST evm/v3/history/events` 400. The activity-feed
fallback then ran and the feed was accepted: the post-fix re-measurement
recorded `feed_repro` (the shipped `GET evm/v2/activity_feed/events` contract)
at 200 `application/json` with `event_count: 50`, verdict `accepted`. The same
re-measurement recorded `feed_legacy` and `feed_legacy_version` at 50 events and
`feed_no_params`, `feed_source_only` and `feed_device_id` at 100 events, all
`accepted`; `feed_post` remained 405.

`ring.evm_history` returned an event on a real account, so AC3's first branch is
satisfied. The flag remains default `false` (opt-in), and the history
`POST evm/v3/history/events` path stays `UNAVAILABLE`.
