# Ring Rendering-Control Capture Results (Issue #78)

**Status:** PENDING live validation
**Owner:** CodeLoop implementation (offline mapping layer) / operator (on-device capture)
**Created:** 2026-12-01
**Live-validation deadline:** 2026-12-15
**Protocol reference:** `docs/reverse-engineering/ring-protocol-notes.md` §7, §10.2, §10.4

## Why this record exists

Issue #78 delivers the *mapping* half of Ring motion tagging: a decoder that
turns one already-demultiplexed, name-keyed `RenderingControl` object into typed
`AztState` values and then into domain bounding boxes, plus the ingest seam that
fills detection metrics with truthful Ring provenance. The *wire* half is not
implemented because §7 records the field numbers and the data-channel framing as
unrecovered (`confidence: medium`).

This record is **PENDING**. No on-device capture has been performed yet and no
protocol literal has been invented to fill the gap. No tokens, account ids,
device ids, or raw frames belong in this file or in the repository.

## What is validated offline

| Area | Result | Evidence |
|---|---|---|
| A frozen AztState fixture decodes to the pinned normalized box | PASS (synthetic fixture) | `tests/test_ring_rendering_control.py`, `tests/fixtures/ring_rendering_control/` |
| Pixel-space boxes normalize against the frame's own resolution | PASS | `tests/test_ring_rendering_control.py` |
| A radar_data-wrapped body unwraps to the same boxes | PASS | `tests/test_ring_rendering_control.py` |
| Both snake_case and camelCase spellings decode identically | PASS | `tests/test_ring_rendering_control.py` |
| A feature-off toggle yields no boxes and no log spam | PASS | `tests/test_ring_rendering_control.py` |
| Invalid geometry is dropped, never raised | PASS | `tests/test_ring_rendering_control.py` |
| Box count is capped after flattening | PASS | `tests/test_ring_rendering_control.py` |
| Ingest populates boxes and provenance only with a real frame | PASS | `tests/test_ring_rendering_control.py`, `tests/test_native_ring_ingestion.py` |
| Raw frames never persist; only a count summary survives | PASS | `tests/test_ring_rendering_control.py` |
| The binary wire entry point refuses to guess a field number | PASS | `tests/test_ring_rendering_control.py` |
| No protobuf package is imported anywhere under `src/lookout` | PASS | `tests/test_ring_rendering_control.py` |
| Domain and ports stay free of adapter imports | PASS | `tests/test_architecture.py`, `tests/test_ring_rendering_control.py` |

## Live validation procedure (operator run, post-merge)

Use a throwaway Ring account only. Do not use a primary account.

1. Pick one capture route: extend the #75 capture helper after it merges, use a
   patched throwaway WebRTC client, or instrument `RTCDataChannel` in a scratch
   harness. All routes are operator-local; none ship in this change set.
2. Open a live view and toggle person detection, then subscribe to the
   rendering-control data channel. Capture at least three frames: one with the
   overlay off (`show_radar_data` false), one with a single person box, and one
   with two people.
3. Pipe each decoded JSON object through
   `redact_rendering_control_frame()` before writing anything down. It prints
   field names, counts, and flags only — never a coordinate, a confidence, or an
   arbitrary number.
4. Record only the facts in the table below. Do not record literal coordinate
   values, tokens, account ids, or device ids in this file.
5. Delete every raw frame after extracting the literals.
6. Replace **PENDING** above with **GO** only when the facts are confirmed and
   no secret material is present in this file. Otherwise record **NO-GO** with
   the blocked step and keep `decode_rendering_control_wire` refusing.

## Facts to confirm

| Fact | Why it matters | Observed | Status |
|---|---|---|---|
| Data-channel framing | Which data channel carries `RenderingControl` and how one message is delimited | none | _pending_ |
| Per-message field numbers | Needed for a real protobuf decoder; never guessed | none | _pending_ |
| Coordinate space | Normalized fractions versus pixels, and whether `resolution` is authoritative | none | _pending_ |
| Confidence scale | 0.0–1.0 versus 0–100 | none | _pending_ |
| `message_type` discriminators | The integer or enum values that mark an AztState body | none | _pending_ |
| `azt_bounding_box` cardinality | Repeated field versus singular message | none | _pending_ |

The recovered field names that any capture must account for are
`azt_bounding_box`, `azt_state`, `coordinate_top_left`,
`coordinate_bottom_right`, `confidence`, `show_radar_data`,
`client_device_settings`, `message_type`, `resolution`, `radar_data`,
`person_detected`, and `person_detection_outline`. This table is a checklist,
not a schema: none of these names carries a field number here.

## Value GO/NO-GO table

| Item | Value |
|---|---|
| Throwaway account confirmed | _pending_ |
| Rendering-control data channel observed | _pending_ |
| Data-channel framing confirmed | _pending_ |
| Per-message field numbers confirmed | _pending_ |
| Coordinate space confirmed | _pending_ |
| Confidence scale confirmed | _pending_ |
| `message_type` discriminators confirmed | _pending_ |
| `azt_bounding_box` cardinality confirmed | _pending_ |
| Raw capture files removed after extracting the literals | _pending_ |
| Decision | **PENDING** |

## Decision at deadline

If the live capture is not available by 2026-12-15, set **Decision** to
**NO-GO (wire portion)** and list the blocked step. The offline mapping, the
fixtures, the ingest seam, and the feature-off gate remain independently valid
and tested; `decode_rendering_control_wire` keeps raising
`RenderingControlWireFormatPending`, so no guessed field number can enter the
tree. The issue then closes as research-only for the wire half.

## Rule: no guessed field numbers

No `.proto` block, no `field = N` assignment, and no hand-rolled varint parser
may be committed on the strength of the §7 field *names* alone. Until this
record reads GO, the only legal wire-level code path is the refusal in
`decode_rendering_control_wire`.
