# Ring rendering-control fixtures

Every file in this directory is **synthetic**. Its keys are the §7 field
*names* recovered from
`docs/reverse-engineering/ring-protocol-notes.md`; the numeric values are
invented so the mapping has something exact to assert against. No on-device
capture body, account identifier, token, coordinate, or confidence value from a
real device is copied here.

Each file is shaped `{"synthetic": true, "notes": "...", "message": {...}}`,
matching `tests/fixtures/ring_signaling/`.

| File | Shape |
|---|---|
| `azt_state_person.json` | one normalized person box, `confidence` 0.93 |
| `azt_state_dual_person.json` | two person boxes in frame order, 0.93 then 0.41 |
| `azt_radar_data_wrapped.json` | the same person box nested under `radar_data` |
| `azt_state_pixel_coordinates.json` | a 1920x1080 pixel box plus `resolution` |
| `azt_state_feature_off.json` | `show_radar_data` false with a valid-looking box |
| `azt_state_invalid_geometry.json` | inverted, confidence-less, and unnormalizable boxes |

## What is not here

There is **no** captured binary frame and **no** `.proto` schema. The exact
protobuf field numbers and the data-channel framing of `RenderingControl` were
not recovered by static analysis, so a binary decoder is gated behind
`docs/reverse-engineering/ring-rendering-control-capture-results.md`, which is
still `PENDING`. Do not invent field numbers: the wire entry point refuses to
decode until the capture confirms them.

The fixtures deliberately tolerate both snake_case and camelCase spellings;
they do not choose one. The capture decides which casing is real.
