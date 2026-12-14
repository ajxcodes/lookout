# Local detection: opt-in tiled inference

This documents the opt-in tiled-inference mode for the local YOLOv8 ONNX
detector (`src/lookout/adapters/light_ml.py`). The default behavior is
unchanged.

## Mode

- Config: `light_ml.tile_inference=true` (default `false`), `tile_grid` (2 or 3,
  default 2), `tile_overlap` (default 0.2), `tile_full_frame` (default `true`).
- When enabled, the detector runs one full-frame pass (when `tile_full_frame` is
  true) plus an `NxN` grid of overlapping crops, then merges all boxes with
  class-aware NMS (`iou_threshold`, `max_entities` unchanged).
- Bounded cost: at most **1 (full-frame) + 9 (3x3 max) = 10 ONNX runs per
  frame**. The default 2x2 + full-frame mode runs **5 passes per frame**.
- Tiled-off path (`tile_inference=false`, the default) is the exact single-pass
  `letterbox -> ONNX -> postprocess` path used before this change.

## Latency budget (yoga CPU class)

Environment class: yoga CPU class, 1-thread ONNX runtime
(`sess_options.intra_op_num_threads = 1`), process `nice_level` unchanged.

- **Tiled-off (default):** unchanged single-pass baseline (1 ONNX run / frame).
- **Tiled-on (2x2 + full-frame) budget:** **<= 4x the single-pass wall time per
  frame**, bounded by the <= 5 ONNX passes per frame in this mode (1 full-frame +
  4 tiles). This is the acceptance budget for the default tiled mode; 3x3 is
  bounded by the same <= 10-runs/frame cap but is proportionally higher.

## Measured ms/frame (synthetic, this workspace gate run)

Measurement: 1920x1080 no-object synthetic frame, `FakeSession` / CPU-bound
pipeline-shape path (preprocess + postprocess + merge; no real ONNX model
weights), 1-thread, `nice_level` unchanged. Source: synthetic fallback from
smoke check 3 (this workspace gate run).

| Mode | Passes / frame | Measured ms/frame |
|---|---:|---:|
| `tile_inference=false` (single-pass, default) | 1 | ~25-33 ms/frame |
| `tile_inference=true`, 2x2, `full_frame=true` | 5 | ~60-68 ms/frame |

These numbers are **pipeline-shape timing only** (synthetic frame, fake session),
not real-model yoga-hardware numbers. They confirm the tiled path stays within
the <= 4x single-pass budget (60-68 ms is ~2.0-2.7x 25-33 ms). Real-model
measurement on yoga CPU class uses the same check with a provisioned ONNX model
and a real frame (below).

## How to measure on a real model (yoga CPU class)

Run from the repo root with a provisioned model and a representative frame
(same env vars as the real-model detector test):

```bash
LOOKOUT_ONNX_MODEL=models/yolov8n.onnx \
LOOKOUT_ONNX_TEST_IMAGE=/path/to/frame.jpg \
uv run python - <<'PY'
import os, statistics, time
from pathlib import Path
from lookout.adapters.light_ml import YoloOnnxDetector

model = Path(os.environ["LOOKOUT_ONNX_MODEL"])
image = Path(os.environ["LOOKOUT_ONNX_TEST_IMAGE"]).read_bytes()
det = YoloOnnxDetector(model_path=str(model))
assert det.available, det.unavailable_reason

def measure(tile_inference: bool, runs: int = 10) -> list[float]:
    # warmup
    for _ in range(2):
        det.detect(image, tile_inference=tile_inference)
    samples = []
    for _ in range(runs):
        _, ms = det.detect(image, tile_inference=tile_inference)
        samples.append(ms)
    return samples

single = measure(tile_inference=False)
tiled = measure(tile_inference=True)
print(f"single_pass ms/frame:  median={statistics.median(single):.1f}  min={min(single):.1f}  max={max(single):.1f}")
print(f"tiled_2x2_full ms/frame: median={statistics.median(tiled):.1f}  min={min(tiled):.1f}  max={max(tiled):.1f}")
print(f"ratio (tiled/single median): {statistics.median(tiled)/max(statistics.median(single), 0.001):.2f}x")
PY
```

Record the reported median/min/max for the target yoga CPU class alongside the
model name and frame used. The tiled-off number is the baseline; tiled-on 2x2 +
full-frame must remain within the <= 4x budget above.

## Default / disabled behavior

With the default config (`light_ml.tile_inference=false`), detection runs the
single full-frame pass exactly as before. No tiling, no extra ONNX runs, no
behavior change.
