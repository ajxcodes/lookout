# Ring EVM golden fixtures

Every value in these files is **synthetic**. They exist only to pin the
offline parser shape for `RingEvmClient`; none of them came from a real Ring
account, device or API response.

- `history_events.json` — an `events` envelope with three events: one plain
  MP4 media, one `isE2ee: true` media and one HLS media.
- `event_single.json` — an `event` envelope for a single-event lookup.

The media host is the reserved `media.example.invalid` domain and the query
value is the literal `SYNTHETIC-NOT-A-REAL-SIGNATURE`. Both are used only to
prove that the adapter redacts URLs; neither is a credential.

No real token, bearer header, account id, signature or vendor host appears in
this directory.
