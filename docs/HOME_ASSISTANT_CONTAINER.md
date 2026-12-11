# Home Assistant Container (Docker / Podman) Deployment Guide

This guide details turnkey deployment of **Lookout** alongside **Home Assistant Container** (standalone Docker or Rootless Podman) installations.

---

## Architectural Constraint: Container vs. Supervised Add-Ons

> [!IMPORTANT]
> **Home Assistant Supervised Add-ons are NOT supported on Home Assistant Container or Core installations.**  
> Add-ons require the Home Assistant Supervisor docker control daemon. In Container deployments, Lookout is deployed as an adjacent standalone container with reverse-proxy TLS termination and embedded via Lovelace iFrame dashboards.

---

## 1. Standalone Docker Compose Deployment

Deploy Lookout and `go2rtc` alongside Home Assistant:

```yaml
services:
  lookout:
    image: ghcr.io/ajxcodes/lookout:latest
    container_name: lookout
    restart: unless-stopped
    init: true
    ports:
      - "8000:8000"
    environment:
      - LOOKOUT_HOST=0.0.0.0
      - LOOKOUT_PORT=8000
      - LOOKOUT_DATA_DIR=/data
    volumes:
      - /opt/lookout/data:/data
      - /opt/lookout/config.yaml:/data/config.yaml:ro
      - /dev/shm:/dev/shm
    devices:
      - /dev/dri/renderD128:/dev/dri/renderD128 # Intel VAAPI QSV offload

  go2rtc:
    image: alexxit/go2rtc:v1.9.14
    container_name: lookout-go2rtc
    restart: unless-stopped
    network_mode: host
    volumes:
      - /opt/lookout/go2rtc.yaml:/config/go2rtc.yaml:ro
```

`latest` tracks the newest CI-published release; operators who need
reproducibility may pin a release tag such as `vX.Y.Z` instead.

### Persistent storage root

The image sets `LOOKOUT_DATA_DIR=/data`, so the relative `./data` storage
defaults in `config.yaml` resolve under the mounted `/data` volume, never the
`/app/data` writable layer. Set `LOOKOUT_DATA_DIR` to another mounted path to
relocate the root, or use absolute `storage.base_path` / `storage.database_path`
values to override either field independently.

If an older container wrote data to `/app/data`, rescue it before recreating the
container and migrate it onto the mount:

```bash
docker stop lookout
docker cp lookout:/app/data ./app-data-rescue
docker run --rm -it \
  -v "$PWD/app-data-rescue:/rescue:ro" \
  -v /opt/lookout/data:/data \
  --entrypoint lookout ghcr.io/ajxcodes/lookout:latest \
  migrate-storage --source /rescue --dest /data
```

The migration copies pre-existing `/data` content into
`/data/backups/pre-migration-<UTC>/` before any destination entry is replaced,
writes a `/data/storage-migration.json` marker, and never modifies the source. If
a step fails it restores the destination and removes the partial backup, staging,
and displaced state, so the destination is left as it was; the safe transaction
needs temporary room for the backup, the staged rescue copy, and the displaced
originals. An unreadable source file is skipped, listed in the backup
`manifest.json`, and reported with a non-zero exit; fix the permissions and re-run
with `--force`. Verify the history via `/api/events` and delete the backup folder
to reclaim space once the new history looks right. `/api/storage/status` and
`/health` both report the resolved `storage_root`, and event clips under `events/`
count toward the media breakdown, quota, and retention.

---

## 1a. Runtime Health, Init and Autostart

The image installs `tini` and uses it as the entrypoint, so the container has a
real reaper even when it is started with a bare `podman run`. Compose adds
`init: true` as belt-and-braces, and `--init` does the same for a manual run:

```bash
docker run -d --init --restart unless-stopped --name lookout \
  -p 8000:8000 -v /opt/lookout/data:/data ghcr.io/ajxcodes/lookout:latest
```

`GET /health` returns `503` when a configured deployment has a missing or
stalled native event poller, stale polls, a camera in backoff, a camera silent
for `runtime_health.max_camera_silence_seconds`, an unwritable database, high PID
usage, zombie processes, or no ingested event for
`runtime_health.max_event_age_seconds`. `GET /api/health` is an exact alias of
`GET /health` (same status code and payload). The payload carries non-secret
per-camera ages plus PID/zombie counts.

AI cascade degradation is additive and distinct from a hard runtime failure.
When any enabled cascade tier records a failure that has not been followed by a
success, `checks.ai` reports `degraded: true`, `degraded_tiers`,
`last_success_tier`, `serving_tier`, `last_success_at`, `last_cycle_at`, and a
per-tier breakdown, and the aggregate `status` becomes `degraded`. A `degraded`
payload is served with **HTTP 200**, so an AI-only outage never makes the
container healthcheck red; only the hard runtime reasons above return `503`.
`GET /api/cameras` also carries an allowlisted per-camera `health` object
(`last_event_at`, `last_event_age_seconds`, `consecutive_failures`,
`retry_after_seconds`, `backoff_active`, `silent`, `status`) with no error text,
stream URL, or credentials. The viewer polls `/api/health` every 30 seconds and
shows a dismissible `AI degraded — using offline heuristics` banner that clears
automatically on recovery. Inspect the baked healthcheck and the
running status:

```bash
podman inspect lookout --format '{{json .Config.Healthcheck}}'
podman inspect lookout --format '{{.State.Health.Status}}'
```

For a rootless Podman deployment that must come back after a host reboot,
install the tracked quadlet unit:

```bash
./scripts/install_quadlet.sh
systemctl --user status lookout.service
```

Boot autostart comes from the unit's `[Install] WantedBy=default.target`, which
the Quadlet generator applies on `daemon-reload`; `systemctl --user enable` is
not needed and fails on Quadlet-generated units (podman 4.9.x).

The unit uses `Restart=always` and `PodmanArgs=--init`.

---

## 2. Reverse Proxy TLS & CSP Configuration (Traefik)

To embed Lookout securely within Home Assistant without browser mixed-content (HTTPS -> HTTP) or clickjacking blocks, Traefik must supply required `Content-Security-Policy: frame-ancestors` headers and route duplex WebSocket and streaming endpoints.

```yaml
# traefik/dynamic/lookout.yml
http:
  middlewares:
    lookout-headers:
      headers:
        customResponseHeaders:
          Content-Security-Policy: "frame-ancestors 'self' https://*.home.ajx.codes https://ha.home.ajx.codes"
          X-Frame-Options: ""

  routers:
    # Main Web Viewer UI & REST API router
    lookout-web:
      rule: "Host(`lookout.home.ajx.codes`)"
      entryPoints:
        - "websecure"
      tls: {}
      middlewares:
        - "lookout-headers"
      service: "lookout-service"

    # WebRTC Signaling, Stream MP4, and Live Frame Ingress router terminating at go2rtc
    lookout-webrtc:
      rule: "Host(`lookout.home.ajx.codes`) && (PathPrefix(`/api/ws`) || PathPrefix(`/api/webrtc`) || PathPrefix(`/api/frame.jpeg`) || PathPrefix(`/api/stream.mp4`) || PathPrefix(`/api/streams`))"
      entryPoints:
        - "websecure"
      tls: {}
      middlewares:
        - "lookout-headers"
      service: "go2rtc-service"

  services:
    lookout-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8000"

    go2rtc-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:1984"
```

---

## 3. Lovelace iFrame Dashboard Embedding

Add Lookout to your Home Assistant sidebar via `configuration.yaml`:

```yaml
panel_iframe:
  lookout:
    title: "Lookout"
    icon: "mdi:cctv"
    url: "https://lookout.home.ajx.codes"
    require_admin: false
```

---

## 4. Native HACS Custom Component Setup

Even in Container mode, the native custom component can be installed into `custom_components/lookout`:
1. Copy `custom_components/lookout` to your HA `config/custom_components/lookout`.
2. Restart Home Assistant Container.
3. In Home Assistant, go to **Settings** → **Devices & Services** → **Add Integration** → **Lookout**.
4. Enter Host (`lookout.home.ajx.codes` or local IP) and Port (`8000`).
5. All `camera.*`, `binary_sensor.*`, `sensor.*`, and `select.*` entities will automatically be registered!
