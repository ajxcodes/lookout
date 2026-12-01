# Ring OS push payload golden fixtures

Every value in these files is **synthetic**. They pin the offline
`lookout.adapters.ring_push_payload` parser for the OS push plane documented in
`docs/reverse-engineering/ring-protocol-notes.md` §11. None of them came from a
real Ring account, device, FCM/ADM registration or captured push.

- `flat_fcm_motion.json` — the flat/namespaced representation: `android_config:*`,
  `analytics:*`, `img:*`, `video:*`, `navigation:*` and `data:*` keys, plus the
  `data:token` and `debug:trace` decoys used to prove redaction and extras.
- `nested_adm_ding.json` — the nested `PushData` representation with camelCase
  `androidConfig`, `analyticsData`, `imgData`, `video`, `navigation` and `data`
  objects.
- `unknown_version.json` — a flat payload whose `version` is `9.9.9`; it must
  still parse every field and produce a typed unknown-version result.
- `malformed.json` — the JSON array `[]`, a valid JSON value that is not a
  mapping; the parser must warn instead of raising.

The only hosts are the reserved `media.example.invalid` and
`app.example.invalid` domains. Identifiers use the literal marker
`SYNTHETIC-NOT-A-REAL-*`, and the media URLs carry
`signature=SYNTHETIC-NOT-A-REAL-SIGNATURE` so the tests can prove query
stripping. No live account, device, token, bearer header or vendor host was
used.
