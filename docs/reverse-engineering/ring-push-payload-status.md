# Ring OS push payload status (FCM/ADM)

**Status:** research-only.

`docs/reverse-engineering/ring-protocol-notes.md` §11 describes Ring's OS push
system. It is **separate** from the SignalR in-app `push_event` stream pinned by
#77 (`lookout.adapters.ring_evm.event_from_push_body`) and must not be
conflated with it. The OS path is `PushNotificationSDK` → `PushServiceConsumer`
→ `PushNotificationParser` → `PushNotificationManagerImpl` /
`RingNotificationMapper`, with `PushTransport = FCM | ADM`.

This issue ships an **inert, offline** parser, `lookout.adapters.ring_push_payload`.
Nothing in Lookout subscribes to FCM/ADM, registers a token, or consumes a live
push. The parser exists for parity, fixture tests and debugging captured
payloads.

## No version-to-format mapping is committed

No on-device OS push payload was recovered (§11.7 caveat 1 and
`docs/reverse-engineering/README.md` record that the disposable
`/tmp/opencode/ring/dump_*.txt` material was not recovered). There is therefore
**no version-to-format mapping** in this code: a payload's representation is
detected **structurally**, not from its `version`.

This is the research-only disposition authorised by **#86** under its parent
**#67**. A future on-device capture is what would justify committing a
version-to-format table; guessing one today is exactly what the issue forbids.

## Both representations

The parser accepts the two shapes seen in `PushNotificationParser`:

- **Flat / namespaced keys** — `android_config:title`, `analytics:server_id`,
  `img:snapshot_url`, `video:animation_url`, `navigation:deeplink`, `data:id`, …
  Flat keys are split with `key.partition(":")`, so an unobserved leaf such as
  `data:event:type` stays one leaf instead of being silently split again.
- **Nested objects** — top-level `version`, `android_config`, `analytics`,
  `img`, `video`, `navigation`, `data` (typed sub-models; camelCase spellings
  are normalised before validation).

Detection is structural: nested wins when a canonical namespace maps to an
object, flat when a key has a canonical namespace prefix, both becomes `MIXED`,
and neither becomes `EMPTY`. Nested values win on merge and flat leaves only
fill gaps. Unknown namespaces and un-namespaced keys are preserved in
`RingPushPayload.extra` after redaction.

## Version tolerance

`version` is stored verbatim (`str | int | float | None`) and a known string
maps to `PayloadVersion` (`2.0.0`, `2.0.1`, `2.1.0`, `2.2.0`, `2.3.0`, `2.4.0`).
A missing, `None` or empty version records `ParseWarning.MISSING_VERSION`; an
unknown string, integer, boolean or container records
`ParseWarning.UNKNOWN_VERSION`. Both produce `PayloadVersion.UNKNOWN`, and field
extraction continues, so an unrecognised future version can never stop ingest.
The parser never raises for bad input: JSON strings, non-mappings and unexpected
failures become typed empty payloads with `INVALID_JSON`, `NOT_A_MAPPING` or
`PARSE_FAILED`.

## Redaction

Every URL field (`img.url`, `img.snapshot_url`, `video.animation_url`,
`video.animation_base_url`, `data.url`, URL-shaped `navigation.*`) keeps only
scheme, host and path: userinfo, query and fragment are dropped, which removes
signed-URL credentials. Values whose key name carries a credential marker
(`token`, `signature`, `authorization`, `cookie`, `credential`, `password`,
`secret`) are dropped before storage and again in `redacted_dump()`; text
length, item count and recursion depth are bounded. The parser never logs
payload content.

## Channel and category table

`CHANNEL_MAPPINGS` covers all 25 `RingNotificationChannel$Id` names from §11.3
and labels every row with a confidence:

| Normalised channel | Egress hint | Confidence |
|---|---|---|
| `motion` | `motion` | high |
| `ding` | `ding` | high |
| `call` | `ding` | medium |
| `alarm`, `alarm_critical` | — | medium |
| `sensor_alert`, `device_status`, `device_status_critical` | — | medium |
| `smart_lighting`, `geofence`, `key_delivery`, `community`, `search_party`, `search_party_critical` | — | low |
| `vehicle_routine`, `vehicle_security` | — | low |
| `watchwright`, `daily_highlights`, `first_party_apps`, `mailbox_sensor`, `memorable_moments`, `miscellaneous`, `other`, `shared_user_access`, `unlock` | — | low |

An unmapped channel normalises to `None`, `channel_mapping()` returns `None`,
and `egress_event_types()` returns an empty frozenset: no egress hint. The
egress vocabulary is restricted to the four values
`EventProcessingService.classify_event_types()` already emits (`motion`, `ding`,
`person`, `sound`). This is parity metadata for Lookout's **existing** ntfy /
Home Assistant configuration — no Android `NotificationManager` channel, no
fallback-channel policy and no notification API is created.

`category_hint()` uses token matching (not substring matching), so `cat` maps
to `ANIMAL_WILDLIFE` while `category` abstains. Only confirmed semantics are
mapped: `package` → `PACKAGE_EVENT`, `courier`/`delivery` → `COURIER_DELIVERY`,
`vehicle`/`car` → `VEHICLE`, `animal`/`pet`/`dog`/`cat` → `ANIMAL_WILDLIFE`,
`person`/`human` → `UNKNOWN_VISITOR`; everything else, including `motion`,
`ding` and `alarm`, abstains.

## CameraEvent mapping

`to_camera_event()` uses only existing `CameraEvent` fields. It requires the
Lookout `camera_id` and the event id from the caller; it never infers a camera
from `data.zid`/`data.device` or an event id from `analytics.server_id`.
`CameraEvent.id` is `ring-push-<event_id>`, `threat_level` is always
`ThreatLevel.LOW` (an unverified push category is never elevated), and the
summary is `Ring push: <title>` or `Ring push notification`.

Only local `media/...` paths are accepted for `snapshot_uri`/`media_uri`; an
`http(s)://` value is discarded so a signed URL can never leak. Metadata is
`{"source": "ring_push", "push": <redacted dump>, "push_media": {...},
"push_reference": <server_id or data.id>, "push_channel": <normalised id|None>,
"push_category": <raw category>}`. It deliberately carries no `event_id` or
`kind` key and no credential.

## Token registration is not reproducible or needed

FCM/ADM token registration is **Amazon Identity**, not Ring REST:
`auth/tiv/push_notification?token=` is constructed inside
`com.amazon.identity.auth.device.q7`/`x7`. The FCM registration token is
device/app-scoped and is **not reproducible** from a self-hosted integration,
nor is it needed: Lookout cannot reuse another app's device token, and this
issue adds no Amazon Identity or FCM/ADM SDK dependency.

## EVM polling remains authoritative

The `NativeEventPoller` / EVM polling path from #77 is unchanged and remains the
authoritative event source. This parser is not wired into the poller, the Ring
adapter, the event service or the egress adapters, so there is no runtime
surface to feature-flag. EVM polling remains authoritative for Lookout events;
the push parser exists only for parity, fixture tests and debugging captured
payloads.

## Fixtures

`tests/fixtures/ring_push/` holds synthetic golden payloads for the flat and
nested forms, the unknown-version case and a malformed non-mapping. Every value
is synthetic (`SYNTHETIC-NOT-A-REAL-*`, `media.example.invalid`,
`app.example.invalid`) and carries no real device id, token or credential. They
are kept separate from the #77 `tests/fixtures/ring_signaling/` fixtures so the
two push planes cannot be mixed.
