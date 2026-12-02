# Synthetic Ring device-settings fixtures

Every value in this directory is synthetic. `100000001` is not a real Ring
device id, `synthetic-device-hash` is not a real device hash, and every secret
is the literal marker `SYNTHETIC-NOT-A-REAL-*` (token, signature, firmware).
These fixtures exist only to pin the offline adapter contract; they were not
captured from a live Ring account and contain no personal data.

`device_v1.json` intentionally carries a decoy `refresh_token`, an unknown
`wifi_signal_strength` field and a signed-looking URL so the redaction and
metadata rules are exercised.
