# Ring EVM history / cloud media status

**Status:** PENDING

The Ring EVM history lane is implemented and offline-validated, but the exact
request body and pagination are **not** confirmed on a real account yet. This
record pins the candidate wire shape so a later on-device check is a deliberate
change rather than a silent drift.

## What is offline-validated

| Behaviour | Notes |
|---|---|
| `POST {api_url}/evm/v3/history/events` | Typed `RingEvmClient.get_events()`; response accepted as a bare array or an `events`/`items`/`data` envelope. |
| `GET {api_url}/evm/v2/history/events/{eventId}` | Typed `RingEvmClient.get_event()`; 404 returns `None`. |
| Media content-type allowlist | `video/mp4` / `application/mp4` (MP4), `application/x-mpegURL` and Apple/audio variants (HLS), `application/dash+xml` (DASH), `video/webm` (WEBM). Only MP4 is downloaded and it must carry the `ftyp` box. |
| E2EE media | `isE2ee: true` is skipped before any HTTP request with the fixed reason `e2ee_unsupported`; nothing is decoded or cached. |
| Fallback chain | Validated cloud MP4 → live go2rtc clip → snapshot. The existing `device.async_history()` mapping stays intact and is merged with EVM events, deduplicated on `eventId`. |
| Local URI invariant | A cloud URL never becomes `CameraEvent.media_uri`; only a `/media/events/...` path written from validated bytes does. |

## Pinned candidate request body

```json
{
  "sourceId": "<device_api_id>",
  "startTime": "<ISO-8601 Z>",
  "limit": 50,
  "offset": 0
}
```

`endTime` is added only when an upper bound is supplied. `offset` is
`page * limit`. The body is pinned by
`test_evm_client_history_request_body_is_pinned_for_open_question`.

## Pagination candidates

`hasMore`/`has_more: true`, a `total` that proves more rows, or a
`nextPageToken`/`next_page_token` all advertise a next offset page. This is a
deliberate, documented guess; deduplication makes an overlapping page harmless.

## Open questions

1. Exact keys and nesting of the `evm/v3/history/events` request body.
2. Whether `startTime` is ISO-8601 or epoch seconds/millis.
3. Offset pagination versus a `nextPageToken` cursor.
4. Whether the event media list is `media` or `medias` (both are accepted).
5. Whether the media `url` is directly downloadable or requires a separate
   playback session.
6. Whether `fileType` carries the MIME type or an internal enum.

## Fail-safe default

`RingConfig.evm_history` defaults to `false`. With the flag off no EVM client is
constructed and no EVM request is made; `device.async_history()`, the go2rtc
clip and the snapshot fallback remain the whole path.

## Secrets

No token, signed URL, account id or response body is recorded here. The golden
fixtures use the synthetic `media.example.invalid` host and the literal
`sig=SYNTHETIC-NOT-A-REAL-SIGNATURE` query only to prove redaction.
