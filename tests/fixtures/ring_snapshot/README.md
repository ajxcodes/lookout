# Ring snapshot fixture

Every value in this directory is synthetic. The host is the reserved
`media.example.invalid` name, the query value is the literal
`SYNTHETIC-NOT-A-REAL-SIGNATURE`, and the snapshot id is
`synthetic-snapshot-0001`.

No real token, account id, vendor host or signature appears here. The file
exists only to prove that `RingSnapshotClient` parses the candidate
`clients_api/next/{device_id}` envelope and that `redact_url()` strips the
query string before a URL reaches metadata, a log or an HTTP response.
