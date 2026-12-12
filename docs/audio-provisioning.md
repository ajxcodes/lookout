# Audio model provisioning (YAMNet ONNX + AudioSet class map)

Lookout classifies acoustic events with a real YAMNet-style ONNX model. The
deployment ships no weights: an operator provisions one ONNX model and its
AudioSet class-map CSV, and Lookout validates the pair before activating it.

> **Never commit model weights.** `.onnx`, `.tflite`, and class-map artifacts are
> ignored by git (`/models/`, `data/`). Keep them on the host's model directory
> or a mounted volume.

## Supported artifacts

| Artifact | Format | Limit | Notes |
|---|---|---|---|
| Model | `.onnx` | 64 MiB | Pre-exported YAMNet ONNX; TensorFlow Lite is rejected |
| Class map | `.csv` | 4 MiB | AudioSet CSV with an `index,mid,display_name` header |

The validation suite rejects a pair unless all of the following pass:

1. The model file exists and ends in `.onnx`.
2. The file does not carry a TensorFlow-Lite (`TFL3`) signature.
3. The class map parses as UTF-8 CSV with at least one display name.
4. The ONNX session loads with the optional `ml` extra
   (`pip install 'lookout[ml]'` / `uv sync --extra ml`).
5. The model's output class count matches the class map, and a zero-signal
   smoke inference returns one finite score per class.

Every failure is reported with a named reason such as `model_not_found`,
`model_format_unsupported`, `model_load_failed`, `class_map_not_found`,
`class_map_invalid`, `class_map_model_mismatch`, `model_inference_failed`, or
`model_output_invalid`. A rejected upload never replaces the working pair.

## Where files live

Lookout resolves the model directory in this order:

1. `LOOKOUT_MODEL_DIR`, when set.
2. `<data root>/models`, where the data root is `LOOKOUT_DATA_DIR`, `/data` when
   mounted, or `./data` in local development.

Uploads are installed under content-addressed names inside that directory
(`yamnet-<hash>.onnx`, `yamnet-class-map-<hash>.csv`). The persisted config value
is always `models/<basename>`, which resolves through the shared model-path
helper in every supported deployment.

## Provisioning from Settings

1. Open **Settings → Audio**.
2. Check the capability badge, active model/class-map paths, and last validation.
3. Choose the `.onnx` model and `.csv` class map.
4. **Validate pair** for a dry run, then **Upload and activate**.
5. Confirm `api/health.checks.audio.available` is `true` and that the badge shows
   the new paths. No restart is required; the classifier is rebound in-process.

Global enable/threshold and the label taxonomy (`sound_label_categories`) are
saved from the same panel. `record_audio` remains an independent per-camera
recording setting.

## Provisioning through the API

```bash
# Upload and activate a validated pair
curl -F model=@yamnet.onnx -F class_map=@yamnet_class_map.csv \
  http://localhost:8080/api/settings/audio/model

# Dry run without installing anything
curl -F model=@yamnet.onnx -F class_map=@yamnet_class_map.csv \
  http://localhost:8080/api/settings/audio/model/validate

# Select files that already exist in the model directory
curl -H 'Content-Type: application/json' \
  -d '{"model_file":"yamnet.onnx","class_map_file":"yamnet_class_map.csv"}' \
  http://localhost:8080/api/settings/audio/model/select
```

When `LOOKOUT_API_KEY`/`api_key` is configured, mutating audio routes require the
same optional API key as the camera settings routes.

## Per-camera opt-out

`PATCH /api/cameras/{id}/settings` accepts
`{"audio_classification_enabled": false}`. The camera's audio block reports
`status: "audio_disabled"` / `reason: "audio_disabled"` while other cameras keep
classifying. An explicit `null` (or omitting the field) inherits the global
`audio_classifier.enabled` switch; a global disable keeps the existing
`audio_classifier_disabled` reason.

## Health and status

`GET /api/health` exposes `checks.audio` with `available`, `reason`,
`class_count`, and a compact `last_validation` summary. `GET /api/settings/audio`
returns the full config, the live capability, the resolved model directory and
paths, and the last validation record (`valid`, `reason`, `detail`,
`class_count`, `smoke_label`, `smoke_confidence`, `checked_at`).
