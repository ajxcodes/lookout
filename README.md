# Lookout

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![Architecture: Hexagonal](https://img.shields.io/badge/architecture-hexagonal-green.svg)](docs/ARCHITECTURE.md)

**Lookout** is a lightweight, multi-modal, privacy-first smart home camera intelligence platform designed for edge and self-hosted environments. It runs entirely on local infrastructure with zero cloud dependencies, orchestrating multi-tier AI inference cascades, real-time event streaming, and native Home Assistant integration.

---

## Table of Contents
- [Architecture Overview](#architecture-overview)
- [5-Minute Quickstart](#5-minute-quickstart)
- [Container Images & Registries](#container-images--registries)
- [Docker Compose Deployments](#docker-compose-deployments)
  - [Standalone Deployment](#standalone-deployment)
  - [Sidecar Camera Ecosystem](#sidecar-camera-ecosystem)
- [Home Assistant Integration](#home-assistant-integration)
  - [Native Add-On & Ingress](#native-add-on--ingress)
  - [Lovelace Dashboard Cards](#lovelace-dashboard-cards)
  - [Sidebar Ingress Panel](#sidebar-ingress-panel)
  - [Camera Motion Automation Blueprint](#camera-motion-automation-blueprint)
- [Configuration Reference](#configuration-reference)
  - [Backup & restore](#backup--restore)
- [Troubleshooting & FAQs](#troubleshooting--faqs)
- [Contributing & Developer Guide](#contributing--developer-guide)

---

## Architecture Overview

Lookout is built on **Hexagonal Architecture** (Ports and Adapters), guaranteeing strict separation between core domain business rules and external I/O adapters:

```
               +-------------------------------------------+
               |              Lookout Domain               |
               |                                           |
               |   CameraEvent   ThreatLevel   Cascades    |
               +-------------------------------------------+
                        ^                         |
           (Ingress)    |                         | (Egress)
    +-------------------+----+               +----+-------------------+
    |     FastAPI / Web      |               |  SQLite / WAL Repo     |
    |  REST API & Ingress    |               |  FFmpeg Transcoder     |
    |  SSE Broadcast Hub     |               |  CascadeVisionAdapter  |
    |  Setup Wizard SPA      |               |  HomeAssistantEgress   |
    +------------------------+               +------------------------+
```

For in-depth architectural specifications and tutorials on adding custom adapters, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## 5-Minute Quickstart

Get Lookout running locally in under 5 minutes:

### Prerequisites
- Python 3.12+ and [uv](https://github.com/astral-sh/uv) **OR** [Docker](https://docs.docker.com/engine/install/) & Docker Compose.
- FFmpeg installed locally (if running outside Docker).

### Option A: Running with Docker (Recommended)
```bash
# Clone the repository
git clone https://github.com/ajxcodes/lookout.git
cd lookout

# Launch Lookout standalone container
docker compose up -d

# Open the Web Viewer SPA or Setup Wizard
open http://localhost:8000
```

### Option B: Running with Python & UV
```bash
git clone https://github.com/ajxcodes/lookout.git
cd lookout

# Sync dependencies into virtual environment
uv sync --extra dev

# Launch Lookout ASGI server
uv run python -m lookout
```

If no configuration file exists at startup, Lookout automatically redirects you to the interactive Setup Wizard at `http://localhost:8000/setup` to configure your cameras, AI models, and storage directories.

### Setup Wizard entry contexts

The wizard is one shared surface with three explicit launch contexts:

- `?source=onboarding` (default) — the five-step first-run flow.
- `?source=admin` — credentials-only provider management launched from **System Administration → Integrations**. Saving happens immediately, and **Done** returns to `/?open=settings&section=integrations`.
- `?source=reauth&reauth=<provider>&return=<path>` — a forced provider reauthentication launched from camera settings. The provider's credential modal opens in rotate mode and returns to `<path>` (the camera/viewer) when finished. The legacy `?reauth=<provider>` query is accepted as an alias.

An onboarding draft is kept in `sessionStorage` for the tab, so leaving and re-entering `/setup` restores the current step and values instead of resetting to step 1. A successful finalize clears the draft. Admin and reauth launches never write a draft and never re-run first-run finalization, so entering them on an already-configured system cannot reset the app.

Reopening `/setup` on a configured system prefills the current cameras and settings. Credential fields show whether a secret is already configured; leaving one blank preserves the stored secret, so finalizing only writes the values you changed.

---

## Container Images & Registries

Lookout publishes official multi-architecture (`linux/amd64`, `linux/arm64`) OCI container images to both **GitHub Container Registry (GHCR)** and **Docker Hub**:

| Distribution | GHCR Image | Docker Hub Image | Architectures |
|---|---|---|---|
| **Standalone Lookout** | `ghcr.io/ajxcodes/lookout` | `ajxcodes/lookout` | `linux/amd64`, `linux/arm64` |
| **Home Assistant Add-On** | `ghcr.io/ajxcodes/lookout-ha-addon` | `ajxcodes/lookout-ha-addon` | `linux/amd64`, `linux/arm64` |

### Supported Version Tags
- `:latest` — Latest stable release from `main`
- `:vX.Y.Z` — Exact semantic release tag (e.g., `:v0.1.0`)
- `:X.Y.Z` — Bare SemVer release tag matching Home Assistant Supervisor lookup (e.g., `:0.1.0`)
- `:X.Y` — Floating minor version tag (e.g., `:0.1`)
- `:sha-<short>` — Immutable commit digest from `main`

### Versioning policy
`package.json` is the **single source of truth** for the Lookout version. Every other version occurrence is a generated token, not a hand-maintained declaration.

- **Bump** `package.json` first — it is the only version you edit by hand. Python packaging (`pyproject.toml`), `lookout.__version__`, FastAPI `app.version` / OpenAPI, `/health`, and the viewer assets all derive from it automatically.
- **Regenerate** the consumers with `python3 scripts/sync_version.py` and commit the generated files: `ha-addon/config.yaml`, `custom_components/lookout/manifest.json`, the `?v=` cache-busters in `src/lookout/adapters/web/static/index.html`, and the generated fallback blocks in `Dockerfile` and `ha-addon/Dockerfile`.
- **Detect drift** with `python3 scripts/sync_version.py --check` (also run by CI's `Version drift guard` step). It exits non-zero and prints `DRIFT: <path> — expected …, found …` when any generated token diverges from `package.json`.
- **Releases** are derived by `ajxcodes/auto-tag@v1` (`default-bump: patch`, `package-json: "true"`): a newer `package.json` version drives the tag, otherwise conventional commits drive a patch bump. CI writes the resulting tag version back into `package.json`, re-runs `sync_version.py --write`, and commits the regenerated files; the `Validate release tag matches package.json` step in `container-publish` fails if a `v*` tag disagrees with `package.json`.
- **Local builds**: a plain `docker build .` labels the image with the canonical version via the generated `ENV RELEASE_VERSION="${RELEASE_VERSION:-…}"` fallback. An explicit `--build-arg RELEASE_VERSION=…` (as supplied by CI) still takes precedence.

### Quick Pull & Run
```bash
# Pull from GitHub Container Registry (GHCR)
docker pull ghcr.io/ajxcodes/lookout:latest

# Or pull from Docker Hub
docker pull ajxcodes/lookout:latest

# Run Standalone Lookout container
# --init gives the container a real PID 1 reaper; --restart unless-stopped
# brings it back after a host reboot.
docker run -d --init --restart unless-stopped --name lookout -p 8000:8000 -v $(pwd)/data:/data ghcr.io/ajxcodes/lookout:latest
```

---

## Docker Compose Deployments

### Standalone Deployment
Use `docker-compose.yml` for a zero-configuration single-container deployment:

```yaml
services:
  lookout:
    image: lookout:latest
    build:
      context: .
      dockerfile: Dockerfile
    container_name: lookout
    restart: unless-stopped
    init: true
    ports:
      - "8000:8000"
    environment:
      - LOOKOUT_CONFIG=/data/config.yaml
      - PYTHONUNBUFFERED=1
    volumes:
      - ./data:/data
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://localhost:8000/health"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 60s
```

Run with:
```bash
docker compose up -d
```

### Runtime health and the no-event watchdog

`GET /health` is deep for a configured deployment and returns `503` when any
runtime check trips: native event poller missing/not running, a stale last poll
or success, a camera backing off/at its failure threshold, an unwritable SQLite
database, PID usage over `runtime_health.max_pid_percent`, zombie processes over
`runtime_health.max_zombie_processes`, no event ingested for
`runtime_health.max_event_age_seconds`, or a single native camera silent for
`runtime_health.max_camera_silence_seconds` (default 4 hours). The response
includes non-secret per-camera ages, failure counts and process/PID totals
(never tokens or provider URLs). Unconfigured installs keep the shallow
three-key liveness contract.

Per-camera silence uses `runtime_health.max_camera_silence_seconds` (default
`14400.0`), is measured from the camera's last ingested event (falling back to
its first poll attempt), and adds a `camera_silent:<camera_id>` reason plus a
`watchdog.cameras` entry to the payload. The existing global no-event watchdog
is unchanged.

`GET /health` and `GET /api/health` are equivalent: the alias returns the exact
same status code and JSON payload, so monitors can point at either path.

```bash
# Inspect the healthcheck baked into the image and the live container status
docker inspect lookout --format '{{json .Config.Healthcheck}}'
docker inspect lookout --format '{{.State.Health.Status}}'

# Podman equivalents
podman inspect lookout --format '{{json .Config.Healthcheck}}'
podman inspect lookout --format '{{.State.Health.Status}}'
```

`max_event_age_seconds` must be greater than zero; disable the deep checks with
`runtime_health.enabled: false` instead of setting it to `0`.

### Autostart after reboot

Both compose files use `restart: unless-stopped` and `init: true`. For a bare
Podman deployment, install the tracked quadlet unit so the container survives a
host reboot with an init reaper:

```bash
./scripts/install_quadlet.sh
systemctl --user status lookout.service
```

Boot autostart is provided by the unit's `[Install] WantedBy=default.target`,
which the Quadlet generator applies automatically. Do not run
`systemctl --user enable lookout.service`: the unit is generated by Quadlet and
`enable` fails with "unit is transient or generated" on podman 4.9.x.

### Sidecar Camera Ecosystem
Native Wyze and Ring ingestion is the default: Lookout talks directly to the vendor cloud APIs
and streams media through an embedded go2rtc process that ships with the container. No sidecar
is required, and `go2rtc.binary_path` / `LOOKOUT_GO2RTC_BINARY` can point at another binary.

Native polling re-queries a configurable history window on every tick and deduplicates events by
provider event id, so delayed cloud rows are ingested exactly once. Native idempotency is also
durable at the storage layer: `camera_events` carries a partial unique index on
`(native_provider, native_event_id)`, so a restart that replays the lookback overwrites the same
media instead of adding duplicate rows or files. The window is 600 seconds by
default because Ring history can appear about 70 seconds (or more) after the event timestamp.
Use the `native:` section of `config.example.yaml` to tune `poll_interval_seconds` (15 s),
`lookback_seconds` (600 s), provider page sizes, and the bounded event queue; per-camera
fetched/deduped/filtered/ingested/dropped counters are reported by `/health` and
`/api/native/status`, where `filtered` is split into `filtered_stale` (rows older than the
lookback window) and `filtered_kind` (rows rejected by kind or as live sessions).
`runtime_health.max_poll_age_seconds` is independent of the lookback: it
only flags stale poll attempts.

**Embedded go2rtc RTSP port.** The embedded go2rtc RTSP listener is loopback-only
and feeds continuous recording. Its default port `8554` is commonly owned by a
host-network legacy `wyze-bridge`/go2rtc. Lookout verifies the actual listener
from the child log; when `go2rtc.native_rtsp_port` is occupied and
`go2rtc.native_rtsp_port_auto_fallback` is enabled (the default) it selects a
free port from the reserved `19554-19574` range. `api/native/status` and
`health` (`checks.stream_manager`) expose `requested_rtsp_port`, `rtsp_port`,
`rtsp_port_source`, `rtsp_bound`, `rtsp_port_conflict` and a redacted
`last_bind_error`. A failed bind reports the `rtsp_port_in_use` health reason
and the recorder reports `failure_reason: rtsp_port_conflict` instead of a
generic 404; a verified fallback reports `rtsp_port_fallback` (degraded).
While on a fallback port, the manager re-probes the preferred port in the
background with bounded exponential backoff (capped at 300 s) and, once it is
free, performs one single-flight restart to rebind. After a successful rebind
`rtsp_port_source` is `configured`, `rtsp_port_conflict` is false and the
`rtsp_port_fallback` reason clears without a container restart. A persistent
conflict stays truthfully reported as fallback and never claims the configured
port is bound; stop the legacy bridge or pin `go2rtc.native_rtsp_port` to a free
port to resolve it.

Sidecars remain supported as an optional fallback for deployments that already run them. Use
`docker-compose.sidecar.yml` to link Lookout with external stream ingestors:
- **alexxit/go2rtc**: WebRTC gateway and low-latency media hub.
- **idisposable/docker-wyze-bridge**: Wyze local RTSP bridge (using the `idisposable` fork with host networking).
- **tsightler/ring-mqtt**: Ring RTSP and MQTT bridge.

```bash
docker compose -f docker-compose.sidecar.yml up -d
```

---

## Home Assistant Integration

### Native Add-On & Ingress
Lookout can be installed as a native Home Assistant Add-on:
1. In Home Assistant, open **Settings** -> **Add-ons** -> **Add-on Store**.
2. Add repository: `https://github.com/ajxcodes/lookout`.
3. Select **Lookout**, click **Install**, and check **Show in sidebar**.
4. Access the web interface directly via Ingress without separate authentication.

### Lovelace Dashboard Cards
To embed live event viewer cards in your Lovelace dashboard, import the template from `templates/home_assistant_lovelace.yaml`:

```yaml
type: iframe
url: "http://lookout.local:8000"
title: "Lookout Camera Viewer"
aspect_ratio: "16:9"
```

### Sidebar Ingress Panel
If running Lookout standalone on your network, add this snippet to your `configuration.yaml` in Home Assistant:

```yaml
panel_iframe:
  lookout:
    title: "Lookout"
    icon: "mdi:cctv"
    url: "http://lookout.local:8000"
    require_admin: false
```

### Camera Motion Automation Blueprint
Import `templates/home_assistant_motion_blueprint.yaml` into Home Assistant to automatically trigger Lookout scene analysis when PIR or camera motion is detected.

The automation executes a REST command to Lookout:
```yaml
rest_command:
  lookout_trigger_event:
    url: "http://lookout.local:8000/api/v1/events/trigger"
    method: POST
    headers:
      Content-Type: "application/json"
    payload: '{"camera_id": "{{ camera_id }}", "source": "home_assistant_automation"}'
```

---

## Configuration Reference

Lookout is configured via a YAML file (default `config.yaml` or `/data/config.yaml`):

```yaml
system_name: "Lookout Smart Home"

storage:
  base_path: "./data"
  database_path: "./data/events.db"
  retention_days: 30

cascade:
  tiers:
    - "local_edge"
    - "ollama"
    - "opencode_go"
    - "gemini"
    - "opencode_free"
    - "offline"
  total_timeout_seconds: 25.0
  fallback_category: "abstained"

ollama:
  # Blank host skips Ollama as not_configured; set a LAN URL to opt in.
  host: ""
  model: "moondream"
  timeout_seconds: 5.0
  enabled: true

light_ml:
  enabled: true
  model_path: "models/yolov8n.onnx"
  confidence_threshold: 0.45
  iou_threshold: 0.45
  input_size: 640
  execution_provider: "auto"
  max_entities: 20

cameras:
  - id: "front-porch"
    name: "Front Porch"
    stream_url: "rtsp://localhost:8554/front_porch"
    enabled: true
    tier: "critical"
    # Optional viewer-only display emoji (distinct from `ha_icon`, the Home
    # Assistant `mdi:` icon). Blank/missing falls back to name/location inference.
    icon: "🚪"

  - id: "backyard"
    name: "Backyard"
    stream_url: "rtsp://localhost:8554/backyard"
    enabled: true
    tier: "standard"
```

The cascade's `local_edge` tier is the default primary tier and runs a YOLOv8 ONNX
model in-process, so it needs no cloud account or network access. Provision
`models/yolov8n.onnx` (or point `light_ml.model_path` at a mounted file such as
`/data/models/yolov8n.onnx`); when the model or the `ml` runtime extra is missing, the
tier abstains with a stable reason instead of guessing `false_positive`. Remote VLM
tiers (`ollama`, `opencode_go`, `gemini`, `opencode_free`) escalate only when
explicitly configured and enabled: a blank `ollama.host` or missing/blank cloud
`api_key` marks the tier `not_configured` and skips it with no HTTP calls.

### Acoustic classification (barking, glass break, alarms, sirens)

Acoustic events are classified by a real YAMNet-style ONNX model, never by probing
byte contents. Provision `models/yamnet.onnx` plus the AudioSet class map
`models/yamnet_class_map.csv` (neither is committed) and install the optional runtime
with `pip install 'lookout[ml]'` (or the equivalent `uv` extra). Relative paths are
resolved through `LOOKOUT_MODEL_DIR`, `LOOKOUT_DATA_DIR/models`, the data-root
`models` directory, the working directory, then the repository root.

Operators can also provision both files from **Settings → Audio**: choose an
`.onnx` model and its `.csv` class map, validate the pair, and upload it. The
classifier is rebound live (no restart) and the same panel shows the active paths,
effective capability, and last validation. Uploads are content-addressed inside
`LOOKOUT_MODEL_DIR` (or `<data root>/models`); model weights are never committed
to git. See [docs/audio-provisioning.md](docs/audio-provisioning.md) for the full
validation reasons, API examples, and per-camera opt-out.

```yaml
audio_classifier:
  enabled: true
  model_path: "models/yamnet.onnx"
  class_map_path: "models/yamnet_class_map.csv"
  confidence_threshold: 0.5
```

`GET /api/settings/audio` reports the effective config and capability
(`status.available`, `status.reason`). `/health` exposes the same snapshot under
`checks.audio`, and every event stores an `audio_classification` block with the
label, confidence, analyzed span, and pet-vocalization flag. A confident emergency
label (glass break, siren, gunshot) escalates to `acoustic_anomaly`; bark and other
pet vocalizations stay benign and never page as a sound alarm.

Honest limitation: if no model is provisioned, the app still starts and events still
process, but the capability reports `model_not_found` and no audio label is emitted.
Clips from sources without an audio track report `audio_unavailable` with a reason
instead of being presented as silent-and-classified.

### Storage path resolution

Lookout resolves `storage.base_path` and `storage.database_path` under a single
persistent data root so event history survives a container recreate:

1. `LOOKOUT_DATA_DIR`, when set to a non-blank value, wins.
2. Otherwise `/data` is used when it exists as a directory (the container mount).
3. Otherwise the local development root `./data` is used.

Relative values are anchored to that root, and a leading `data` / `./data`
segment denotes the root itself. The legacy defaults therefore resolve to
`<root>` and `<root>/lookout.db`, not `/app/data`. Absolute per-field overrides
are preserved unchanged, and `database_path: ":memory:"` stays in memory.

> [!WARNING]
> Never use `/app/data` for storage. It is the container writable layer: a
> `docker compose down/up`, image update, or container recreate wipes the SQLite
> database, event clips, snapshots, and sidecar env files.

### Backup & restore

Lookout exports `config.yaml` and a consistent SQLite snapshot into one versioned
archive, with secrets redacted by default. Export, inspect, and offline restore
are CLI maintenance commands; the web UI offers export plus archive validation in
**Settings → Storage**. Restore validates the whole archive before writing,
creates a `backups/pre-restore-<UTC>/` backup first, and rolls back on failure.
See [Backup & restore](docs/BACKUP_RESTORE.md) for the archive layout, the
`INCLUDE-SECRETS` confirmation, and the supported version window.

### Upgrading from 0.8.5: move data onto `/data`

Versions before 0.8.6 wrote all runtime data to `/app/data`, so a container
recreate destroyed the event history. The mounted `/data` may also still contain
a stale database and clips that the API no longer serves. Migrate once:

```bash
# 1. Stop the old container, then rescue the writable-layer data.
docker stop lookout
docker cp lookout:/app/data ./app-data-rescue

# 2. Run the 0.9.0 image one-off against the persistent mount. The migration
#    backs up the stale /data content first, then installs the rescue copy.
docker run --rm -it \
  -v "$PWD/app-data-rescue:/rescue:ro" \
  -v /opt/lookout/data:/data \
  --entrypoint lookout ghcr.io/ajxcodes/lookout:0.9.0 \
  migrate-storage --source /rescue --dest /data

# 3. Verify history, then remove the old container and recreate normally.
curl -s http://localhost:8000/api/storage/status
curl -s http://localhost:8000/api/events
docker rm lookout && docker compose up -d
```

The migration is stdlib-only and runs standalone inside a container as well:
`python /tmp/data_migration.py --source /app/data --dest /data`. Use `--dry-run`
to preview the copy, and `--force` only if you deliberately want a second run.

Pre-existing destination data (the stale `/data` DB, `events/`, `snapshots/`,
and `sidecars/`) is copied into `/data/backups/pre-migration-<UTC>/` before any
destination entry is replaced; a `manifest.json` and the
`/data/storage-migration.json` idempotency marker are written. The source tree is
never modified. If any step fails, the migration restores the destination and
removes its partial backup, staging, and displaced state, so the destination is
left as it was. Because the safe transaction keeps the destination backup, the
staged rescue copy, and the displaced originals at the same time, make sure the
volume temporarily has room for roughly twice the data size.

An unreadable source file (for example a mode-600 sidecar) does not abort the
migration: it is skipped, listed in the backup `manifest.json`, and reported with
a non-zero exit. Fix the permissions and re-run with `--force` to pick it up. The
stale history (about 3,895 events and ~1.7 GB of clips) remains restorable from
that backup folder; after verifying the new history, delete it to reclaim the
space:

```bash
rm -rf /data/backups/pre-migration-*
```

`/api/storage/status` includes `events/` clips in its media breakdown, total,
quota percentage, runway, and FIFO retention, and both `/api/storage/status` and
`/health` report the resolved `storage_root`.

### Continuous recording (explicit opt-in)

Continuous recording is **off by default**. Enable it explicitly per camera (or globally) only for supported sources:

```yaml
continuous_recording:
  enabled: false          # global default (off)
  segment_seconds: 60     # on-disk FFmpeg segment length
  buffer_enabled: true    # in-memory rolling frame buffer
  buffer_seconds: 45      # memory retention per camera (>= pre + max side)
  buffer_fps: 2.0         # frames sampled per second
  buffer_max_bytes: 50331648
  buffer_max_staleness_seconds: 5.0
  window_pre_seconds: 5.0
  window_post_seconds: 5.0
  window_max_side_seconds: 30.0
  window_step_seconds: 5.0
  window_quiet_seconds: 5.0
  window_max_samples: 12
  local_detection_enabled: false
  # Auto-recovery for supervised stream recordings (Ring stays unsupported)
  restart_backoff_min_seconds: 1.0      # minimum jittered backoff delay
  restart_backoff_max_seconds: 120.0    # maximum jittered backoff delay
  restart_jitter_fraction: 0.2          # +/- fraction applied around base delay
  restart_circuit_failure_threshold: 5  # rapid failures before breaker opens
  restart_circuit_probe_seconds: 60.0   # probe interval while breaker is open
  restart_stream_recycle_threshold: 2   # consecutive failures before stream recycle

cameras:
  - id: "front-porch"
    name: "Front Porch"
    stream_url: "rtsp://localhost:8554/front_porch"
    continuous_recording: true   # explicit per-camera opt-in
```

In-memory frame retention is controlled by `buffer_seconds` / `buffer_max_bytes`
(the ring evicts oldest frames under age, count, or byte pressure). On-disk
segment retention remains `retention_days` / `max_storage_gb` with the existing
FIFO sweep.

Supervised stream recordings self-heal after transient disconnects. A failed
FFmpeg process is restarted with bounded, jittered exponential backoff:
`restart_backoff_min_seconds` (default `1.0`) doubles per consecutive failure
up to `restart_backoff_max_seconds` (default `120.0`), with
`restart_jitter_fraction` (default `0.2`) spreading each delay within the
documented bounds. After `restart_circuit_failure_threshold` (default `5`)
consecutive rapid failures a per-camera circuit breaker opens and blocks spawns
until a periodic `probe_stream` every `restart_circuit_probe_seconds` (default
`60.0`) succeeds; the first fresh segment then closes the breaker. After
`restart_stream_recycle_threshold` (default `2`) consecutive failures the
camera's go2rtc stream registration is deleted and re-registered (single-flight
under the stream manager lock) before the next FFmpeg spawn. Ring cameras
remain unsupported and are never supervised or restarted.

Provider support matrix:

| Provider/source | Continuous recording | Notes |
|---|---|---|
| Generic / Wyze / RTSP cameras | Supported (opt-in) | Requires ffmpeg to segment the camera's RTSP source. |
| Ring | Unsupported | Ring live bridge sessions are on-demand and cannot be continuously segmented safely. Ring cameras are never preloaded/retried for continuous recording. |

Status is reported by `GET /api/continuous/status` (aliases: `/api/recordings/status`). The status shows real segment path/bytes/time when healthy, and a clear `unsupported`/`unhealthy` state with `last_error` when not. Each entry also reports `restart_count`, `backoff_seconds`, `next_retry_at`, `last_recovery_at`, and `circuit_state` (mirrored in `/health` under `checks.recording.cameras`), plus `buffer` (frames, bytes, pressure, latest frame age) and `local_detection` (candidates, deduped) counters. Unhealthy or unsupported cameras are not preloaded; supported streams retry with bounded backoff while unsupported Ring cameras are never retried.

When the buffer is fresh, `GET/POST /api/cameras/{id}/snapshot` serves the newest buffered JPEG (falling back to the on-demand path) and `POST /api/cameras/{id}/record` returns an MP4 assembled from the buffered 5 s pre + 5 s post window. Local motion candidates are deduped against provider cloud events by camera and time.

---

## Troubleshooting & FAQs

### Container fails health check (`/health` returns error)
- Ensure port 8000 is not blocked by another service.
- Verify container logs with `docker logs lookout`.
- Run curl manually inside container: `docker exec -it lookout curl -v http://localhost:8000/health`.

### Setup wizard keeps appearing
- Lookout enters setup wizard mode when `LOOKOUT_CONFIG` points to a non-existent file or when configuration fails to parse.
- Complete the onboarding wizard at `/setup` or ensure valid `config.yaml` is mounted at `/data/config.yaml`.

### Home Assistant Ingress shows blank page
- Verify that `ingress: true` and `ingress_port: 8000` are configured in `ha-addon/config.yaml`.
- Ensure reverse proxy headers (`X-Ingress-Path`) are forwarded.

---

## Testing & Local Smoke Tests

Lookout enforces a 3-tier Home Assistant testing architecture (Add-on linting, Core schema validation, and runtime network ingress verification).

You can run automated local smoke tests using Docker or Podman:
```bash
# Run local container and Home Assistant schema smoke tests
./scripts/smoke_ci.sh

# Validate local multi-architecture (linux/amd64, linux/arm64) Buildx / Podman manifest builds
./scripts/smoke_ci.sh --multiarch

# Run quality gates (Ruff, Mypy) and Playwright E2E browser suite
./scripts/smoke_ci.sh --e2e

# Simulate GitHub Actions workflow locally with nektos/act
./scripts/smoke_ci.sh --act
```

For complete documentation on quality gates and Home Assistant test fixtures, see [docs/TESTING.md](docs/TESTING.md). For Playwright browser E2E setup, debug commands, and CI details, see [Playwright E2E Browser Tests](docs/TESTING.md#playwright-e2e-browser-tests) and the [E2E coverage map](docs/E2E_COVERAGE.md).

For Home Assistant setup, see [docs/HOME_ASSISTANT.md](docs/HOME_ASSISTANT.md).

---

## Contributing & Developer Guide
Contributions are welcome! Please review [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/TESTING.md](docs/TESTING.md) to understand port-and-adapter boundaries and testing protocols before submitting a pull request.
