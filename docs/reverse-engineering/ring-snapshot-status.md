# Ring snapshot status

**Status:** PENDING

The typed `RingSnapshotClient` is implemented and offline-validated, but the
exact `SnapshotsApi` path, response envelope and device-id flavour are **not**
confirmed on a real account yet. This record pins the candidate wire shape so a
later on-device check is a deliberate change rather than a silent drift.

## Candidate endpoint

| Method | Path | Purpose |
|---|---|---|
| `GET` | `{api_url}/clients_api/next/{device_id}` | Snapshot reference or inline JPEG for a device |

The path is pinned by `SNAPSHOT_NEXT_PATH` in
`src/lookout/adapters/ring_snapshot.py`. `{device_id}` is the
`CameraConfig.native_device_id` when set, otherwise the cached device's
`device_api_id` / `device_id` / `id`; the adapter never makes a network call
just to resolve it.

## Response aliases

The envelope is accepted as a bare object or under a `snapshot` / `data`
wrapper. Field aliases are deliberately broad:

| Field | Accepted keys |
|---|---|
| URL | `snapshotUrl`, `url`, `snapshot_url` |
| Snapshot id | `snapshotId`, `id`, `snapshot_id` |
| Content type | `contentType`, `fileType`, `content_type` |
| Expiry | `expiresIn`, `ttl`, `expires_in` |

A response that already carries `image/jpeg` bytes is used inline; otherwise
the signed URL is downloaded with `accept: image/jpeg` and **no** bearer token.

## Fallback chain

`capture_snapshot()` implements `REST snapshot → go2rtc bridge frame →
snapshot polling`:

1. **REST snapshot** — only when `RingConfig.snapshot_rest` is `true`. The
   client validates the content type, the `_JPEG_MAGIC` (`\xff\xd8`) prefix and
   the 8 MiB cap before returning bytes.
2. **go2rtc bridge frame** — the existing `exec:` H.264 bridge source,
   `NativeStreamManager.frame()` and its own JPEG magic re-check.
3. **snapshot polling** — when both lanes fail, `MediaCaptureError` propagates,
   no temp file is written, and the existing poller retries on its next tick.

The chain is feature-flagged: `RingConfig.snapshot_rest` defaults to `false`,
and with the flag off no snapshot client is constructed and no snapshot
request is made.

## Invariants

- **Validate before write.** No temp file is written before a `_JPEG_MAGIC`
  check, on either the REST or the go2rtc lane.
- **No file on failure.** If both lanes fail, the temp directory stays empty.
- **Redacted URLs.** `metadata["snapshot_url"]` is always `redact_url()` output
  (scheme/host/path only); a signed query string never reaches the event
  poller, SQLite or an HTTP response.
- **Local-only `snapshot_uri`.** `CameraEvent.snapshot_uri` is set only from an
  already-persisted local `media/` path; a remote snapshot URL can never become
  a persisted URI.
- **Fixed error text.** Client errors carry a constant message plus a reason
  token; logs use `redact_error()` or the token alone.

## Open questions

1. Install the exact `SnapshotsApi` base URL and whether `clients_api/` belongs
   in the path.
2. Whether `{device_id}` is the `device_api_id`, the `device_id` hash or a
   third id flavour.
3. The exact response envelope and whether the snapshot object is nested.
4. Whether the signed URL redirects and whether redirects must be followed.
5. What `expiresIn` means (seconds from issue versus absolute time) and whether
   the reference should be cached.
6. Whether the URL is single-use.

## Secrets

No token, signed URL, account id or response body is recorded here. The golden
fixture uses the synthetic `media.example.invalid` host and the literal
`sig=SYNTHETIC-NOT-A-REAL-SIGNATURE` query only to prove redaction.
