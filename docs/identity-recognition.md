# Identity Recognition (Residents, Pets, and Vehicles)

Lookout runs local, CPU-only ONNX identity recognition for residents, pets,
and vehicles. No model weights are bundled or downloaded at runtime; operators
provision the `.onnx` files and the system gracefully abstains until they are
present.

## Models and provisioning

| Purpose | Config field | Default file |
|---|---|---|
| Face detector (YuNet) | `face_recognition.detector_model_path` | `models/yunet.onnx` |
| Face embedding (MobileFaceNet/ArcFace) | `face_recognition.embedding_model_path` | `models/mobilefacenet.onnx` |
| Visual photo embedding (MobileNetV3-Small / OSNet-x0.25) | `photo_recognition.model_path` | `models/mobilenetv3_small.onnx` |

Relative paths resolve in this order, matching `lookout.model_paths`:

1. `$LOOKOUT_MODEL_DIR/<basename>`
2. `$LOOKOUT_DATA_DIR/models/<basename>`
3. `<data root>/models/<basename>` (for example `/data/models/yunet.onnx` in the container)
4. paths relative to the current working directory and the repository root

The YuNet export must use the 12-output OpenCV Zoo 2023mar layout
(`cls_*`, `obj_*`, `bbox_*`, `kps_*` at strides 8/16/32). The face embedding
model takes a square `112x112` RGB crop normalized as
`(pixel - 127.5) / 128.0`. The photo embedding model takes a square `224x224`
RGB crop with ImageNet normalization. Configure
`face_recognition.detector_input_size`, `face_recognition.embedding_input_size`,
or `photo_recognition.input_size` when using a different export size.

## CPU-only budget

Every identity ONNX session is created with:

- `providers=["CPUExecutionProvider"]` only (no CUDA/TensorRT/OpenVINO)
- `intra_op_num_threads=1` and `inter_op_num_threads=1`
- `enable_cpu_mem_arena=False`

The detector runs at its small fixed input and the embedding model only sees a
detector-provided face crop, so full-frame embedding passes are avoided. The
target host is an Intel Core i5-3339Y (2C/4T, AVX1-only, no AVX2/FMA) with 8 GB
RAM; no AVX2/FMA-specific code path is required.

## Abstention reasons

Missing weights or an unavailable runtime never crash and never produce a
false match:

- Face recognition `status()` reports `available: false`, `backend:
  "unavailable"`, and a top-level `reason` of `not_configured` (missing model
  file), `onnxruntime_unavailable`, `model_load_failed`, or
  `face_recognition_disabled`. Per-model `detector_reason` and
  `embedding_reason` preserve the specific failure (`model_not_found`,
  `model_format_unsupported`, `onnxruntime_unavailable`, `model_load_failed`).
- Photo recognition tries the ONNX backend when `photo_recognition.backend` is
  `auto` (the default) or `onnx`, then falls back to the documented
  `pillow-appearance` baseline and records `fallback_reason`. Setting
  `backend: pillow` selects the baseline directly.

`GET /api/settings/vision` and `GET /health` expose these statuses plus model
provisioning/existence details. The Settings AI panel shows them read-only.

## Enrollment auto-crop sidecars

Uploaded entity reference photos are auto-cropped to a tight subject crop at
enrollment time using the YuNet face detector for residents and the real ONNX
object detector (`light_ml`) for pets and vehicles. The original upload is
unchanged and remains the catalog reference and UI thumbnail. The crop is
stored as a sidecar:

```
<data root>/crops/<relative original path>
```

For example `/media/entities/pet-mochi/ref.png` is cropped to
`<data root>/crops/entities/pet-mochi/ref.png`. Sidecars are never listed in
catalog `enrolled_photos`/`enrolled_faces`, and deleting the original removes
both files. If cropping is unavailable, fails, or finds no matching subject,
recognition scores the original image and any stale sidecar is removed.

## Immich wiring

`ImmichGalleryAdapter` is instantiated only when `immich.enabled` is true,
`immich.url` is a valid `http://` or `https://` URL with a host, and
`immich.api_key` is a non-empty string. When wired, a best-effort background
task synchronizes the gallery at startup and every `immich.sync_interval_hours`
and is cancelled on shutdown. Immich sync only registers a person when the
real face extractor returns embeddings; empty extraction abstains and leaves
the gallery untouched.
