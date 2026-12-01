# Ring `push_event` status (subscription path)

**Status:** PENDING

The SignalR `push_event` subscription path is **documented, not implemented**:
no push transport is implemented in Lookout today, and this issue adds none.
This record pins the envelope, the body fields and the mapping onto the payload
shape the EVM/legacy lanes already emit, so a later transport is a deliberate
change rather than a silent drift.

## Source of truth

`docs/reverse-engineering/ring-protocol-notes.md` §6 describes the in-app
SignalR push channel: signaling messages `push_event`, `push_error`,
`push_subscription_ack` and `push_update_ack`, driven by the client messages
`push_subscribe`, `push_unsubscribe`, `push_update` and `push_heartbeat`.

§11 describes a **separate** OS push system (FCM/ADM payloads, `PushData`,
Android notification channels, Amazon Identity token registration). That system
is tracked in #86 and is not the `push_event` stream documented here; the two
must not be conflated.

## Subscription lifecycle

| Direction | Message | Notes |
|---|---|---|
| client → server | `push_subscribe` | Filters use `doorbotIds` / `filter_identifiers` and `requested_notifications`. |
| client → server | `push_unsubscribe` | Tears down a subscription id. |
| client → server | `push_update` | Changes filters for an existing subscription. |
| client → server | `push_heartbeat` | Keeps the subscription alive. |
| server → client | `push_subscription_ack` | Subscription accepted. |
| server → client | `push_update_ack` | Filter update accepted. |
| server → client | `push_event` | One motion/ding event. |
| server → client | `push_error` | Subscription or parse failure. |

The marshaller logs `Unsupported push_event type=` and `Failed to parse push
event message`; the wire casing of the filter block is unconfirmed (§6 lists
both `doorbotIds` and snake_case spellings elsewhere).

## `push_event` body fields

| Field | Shape | Meaning |
|---|---|---|
| `subscription_id` | string | Subscription the event belongs to. |
| `event` | object | The event body mapped below. |
| `deviceData` / `device_data` | object | Device context; `deviceId`/`device_id`/`id` identifies the camera. |
| `ingestion_time_ms` | epoch millis | Server ingestion time, metadata only. |

## Mapping onto the existing payload keys

`RingEvmClient.event_from_push_body()` is the inert mapper; it returns a typed
`RingEvmEvent`, and `RingNativeAdapter._map_evm_event()` turns that into the
same payload the history lane emits.

| Push field | Payload key |
|---|---|
| `event.eventId` | `event_id` |
| `event.sourceId` (or `event.deviceData.deviceId`) | matched against `CameraConfig.native_device_id` → `camera_id` |
| `event.startTime` | `timestamp` |
| `event.eventType` | `kind` (verbatim) and `event_type` (`_stable_event_type()`) |
| `event.cv.detectionType` | `detection_type` and `cv_properties.detection_type` |
| `event.cv.personDetected` | `cv_properties.person_detected` |
| `event.cv.otherMotion` | `cv_properties.other_motion` |
| `event.cv.detectionDetails` | `cv_properties.detection_details` (present only when carried) |
| `event.cv.profiles` | `metadata["cv"]` only |
| `ingestion_time_ms` | metadata only; never a credential |

## Parity and dedup invariants

A future adapter must emit this same payload shape and hand it to
`NativeEventPoller`, which deduplicates on `(provider, event_id)` through its
bounded in-memory `OrderedDict`. No second store and no new port are added. The
poller also resolves the id from `metadata.event_id`, which is what a
push-shaped payload uses when it has no top-level `event_id`.

Push and polled copies of one event therefore collapse to a single ingest, the
same way an EVM history copy and a `device.async_history()` copy do today.

## Deferral and the flag rule

No push transport, subscription or push config flag is added here, so there is
no runtime path to flag. Any future transport must be **feature-flagged** off
by default, must emit the payload above, and must not add a new port:
`VideoRecorderPort` keeps `poll_events`, `ingest_event`, `capture_snapshot` and
`record_clip`.

## Redaction rules

The synthetic fixture `tests/fixtures/ring_signaling/server/push_event.json`
carries no URL, no token, no `Bearer ` prefix, no `refresh_token=` and no
`synthetic-access-token`. Push bodies are never logged; only the message type
and a fixed error token may be recorded. `event_from_push_body()` is a pure
function that neither logs nor fetches.

## Live-path note

The live consumer is `EventProcessingService.ingest_raw_event`, which receives
`{"metadata": event}` from `NativeEventPoller._handle_event()`. CV fields
therefore land in `CameraEvent.metadata` and do not drive live categorisation
yet; `_category_from()` still categorises only via `ingest_event()`.

## Open questions

1. Whether the `push_event` body uses snake_case or camelCase at the top level.
2. Whether `event` carries media references or only metadata.
3. The exact shape of the `filter_identifiers` / `requested_notifications` filters.
4. The `push_heartbeat` cadence and whether it is required on every reconnect.
5. Whether a subscription must be re-created after a signaling reconnect.
