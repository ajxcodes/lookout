# Home Assistant Integration

Lookout publishes cameras to Home Assistant (HA) through MQTT auto-discovery and can use the HA REST API for optional cleanup/reconciliation. The goal is **zero-config onboarding**: in the common Traefik-proxied / HA-ingress deployment you do not need to enter any credential to get entities into HA.

## Zero-config auto-detection

Lookout derives its HA connection settings from configuration that already exists:

| Setting | Auto-detection order |
| --- | --- |
| HA Base URL | explicit `home_assistant.base_url` (when set to something other than the default `http://localhost:8123`) → top-level `home_assistant_url` → `http://localhost:8123` |
| MQTT broker host/port | explicit `home_assistant.mqtt_host` / `home_assistant.mqtt_port` → top-level `mqtt.host` / `mqtt.port` |
| MQTT credentials | explicit `home_assistant.mqtt_username` / `home_assistant.mqtt_password` → top-level `mqtt.username` / `mqtt.password` |
| Ingress URL | explicit `home_assistant.ingress_url` → top-level `home_assistant_url` → detected base URL |

The effective values are returned by `GET /api/home-assistant/config` so the settings screen can prefill them. This means a typical deployment only needs:

```yaml
home_assistant_url: "https://ha.example.com"   # also used for notification links
mqtt:
  enabled: true
  host: "mqtt.example.com"
  port: 1883
  username: "lookout"
  password: "********"

home_assistant:
  enabled: true
  # base_url / mqtt_* are auto-detected — no need to repeat them here
```

You can still override any of the detected values explicitly under `home_assistant:`:

```yaml
home_assistant:
  enabled: true
  base_url: "http://homeassistant:8123"
  ingress_url: "https://ha.example.com/api/hassio_ingress/lookout"
  mqtt_host: "mqtt.example.com"
  mqtt_port: 1883
  mqtt_username: "lookout"
  mqtt_password: "********"
  access_token: "long-lived-access-token"   # optional; see modes below
```

Per-camera settings (enabled, entity name, unique id, device class, icon, event granularity) are available on each camera's settings page and are saved with the existing camera-settings PATCH.

## Operating modes

`GET /api/home-assistant/status` reports a `mode` field:

- **`mqtt-only`** — no HA access token (or trusted proxy credential) is configured. Lookout publishes and clears MQTT discovery topics only; it makes **no** HA REST call. `POST /api/home-assistant/test` returns an actionable success message (`"MQTT-only mode — no HA credentials configured"`) instead of an HTTP 401. This is the default and recommended mode for the common deployment.
- **`rest`** — a long-lived access token is configured under `home_assistant.access_token`, or a proxy/Remote-User credential is supplied to the sync manager. In this mode `test_connection()` performs a real `GET /api/` health check against the HA REST API and REST-based cleanup/reconciliation is available.

The access token and MQTT password live in a collapsed **Advanced (access token)** disclosure in the UI, closed by default. Masked values are never returned unmasked, and submitting a masked or empty secret does not overwrite the stored value.

## Proxy / Remote-User mode

When Lookout is embedded in HA (ingress) behind a reverse proxy such as Traefik, HA authenticates the browser session and forwards the identity as `Remote-User` / `Remote-*` headers. In that topology the browser-facing side is already authenticated by HA, so no per-user Lookout credential is needed for deep links. If the deployment also supplies a trusted proxy credential to the sync manager (e.g. `remote_user` / `use_proxy_auth`), the manager runs in `rest` mode and can call the HA REST API without embedding a long-lived token in `config.yaml`. Otherwise the safe `mqtt-only` fallback applies.

## Manual captures

Manual snapshots and clips create a `manual_capture` timeline event and are
broadcast to connected viewers over SSE as a `camera_event` frame. By default
they are **viewer/SSE-only**:

- No notification target is called (no ntfy/HA push), and the clip-ready
  notification hook is never invoked.
- No HA event API/logbook entry is posted.
- The MQTT event entity state topic is **not** published or changed; HA sync
  only initializes that topic at discovery time.
- Manual media is cleaned up under the normal INFO/routine retention policy.

Making manual captures visible to HA (push or event-state publishing) would be
an explicit future opt-in; it is not enabled by default.

## Pet elimination alerts

Pet-elimination detection is evidence-based: a pet bounding box alone is never
enough. Without structured pose keypoints, a detected or catalog-matched pet is
classified as `known_pet`, and the classifier records provenance
(`model_name: pet-posture`) with the source and reason for the decision. A real
elimination requires sustained, consecutive confirmed evidence across sampled
clip frames.

- Copy is neutral and shared by ntfy, the Home Assistant payload, the API
  serializer, and the timeline badge: `Pet elimination detected`, optionally
  suffixed with the matched pet name and configured zone display name.
- Notifications are explicit opt-in. Set `pet_elimination_notifications: true`
  **and** add `pet_elimination` to the camera's `notification_event_types`;
  either missing piece keeps the event silent on both passes.
- The HA adapter refuses pet-elimination sends unless constructed with
  `allow_pet_elimination=True`. There is no independent HA/MQTT alert path for
  elimination; MQTT publishes only benign discovery state, so the shared
  notification gate is authoritative.
- Historical rows keep their stored text in SQLite, but the serializer and
  adapters normalize them to the neutral copy when they are displayed.

## Local-control API key

The local-control routes (snapshot, clip, PTZ, stream restart/toggle) allow
requests without a key by default. Set the optional top-level `api_key` in
`config.yaml` or export `LOOKOUT_API_KEY` to require one; the viewer stores the
entered key in `sessionStorage` and sends it as `X-API-Key`. `GET
/api/config/public` reports only `api_key_required` and never leaks the key.

## MQTT broker

Lookout publishes retained discovery topics under `homeassistant/<component>/<unique_id>/config` for `camera`, `binary_sensor` (motion), `sensor` (threat level, latency) and `event` entities, grouped under one HA device per camera. Removing or disabling a camera clears those retained topics (and, in `rest` mode, cleans up via the REST API). Put the broker settings in the existing `mqtt:` block and Lookout will reuse them automatically.

## Ingress deep links

Both ntfy notifications and MQTT discovery entities share **one** deep-link base, resolved in this order (highest priority first):

1. `home_assistant.ingress_url` — the HA ingress URL for the Lookout panel;
2. `<home_assistant_url>/lookout/viewer` — when only the top-level HA URL is set;
3. `public_url` — when no HA is configured (a plain Lookout browser link);
4. otherwise there is no base: Home Assistant entities keep the relative `/lookout/viewer` fallback, while ntfy notifications omit their `Click`/`Actions` links (the notification still delivers).

The base always points at the Lookout **viewer panel**. Links are formed with viewer query parameters only — no path segments such as `/cameras/...` or `/events/...`:

- Camera entity `configuration_url`: `<base>?camera_id=<id>&live=true`
- Event entity `configuration_url` / `link` / `url` and its state payload: `<base>?camera_id=<id>`

This keeps existing ntfy notification links working when the same base is reused for HA entities. Set `home_assistant.ingress_url` (or `home_assistant_url`) to the HA ingress base URL so the links open inside the HA chrome.

`public_url` is editable in Settings → Home Assistant (Notification link base) and in the setup wizard's Alerts step. It must be an absolute `http://` or `https://` URL; Lookout never falls back to `localhost` for notification links.

### HA panel_iframe

Expose Lookout as a sidebar panel in `configuration.yaml` at the `lookout/viewer` path. The trailing `?camera_id=...&live=true` / `?camera_id=...` query parameters are appended to this path by the deep links above:

```yaml
panel_iframe:
  lookout:
    title: Lookout
    icon: mdi:security-camera
    url: /api/hassio_ingress/<token>/lookout/viewer
```

When using a reverse proxy instead of the HA ingress add-on, point the panel at the proxied `lookout/viewer` path (for example `https://ha.example.com/lookout/viewer`).

### Traefik route

Route the `lookout/viewer` path prefix to the Lookout service and strip the prefix before forwarding so the SPA receives the paths it expects:

```yaml
http:
  routers:
    lookout-viewer:
      rule: "PathPrefix(`/lookout/viewer`)"
      service: lookout
      entryPoints: [websecure]
      tls: {}
  services:
    lookout:
      loadBalancer:
        servers:
          - url: "http://lookout:8000"
  middlewares:
    lookout-strip-prefix:
      stripPrefix:
        prefixes:
          - /lookout/viewer
```

Attach `lookout-strip-prefix` to the `lookout-viewer` router (`middlewares: [lookout-strip-prefix]`). With `home_assistant_url: "https://ha.example.com"` configured, the shared base becomes `https://ha.example.com/lookout/viewer`, so both ntfy links and HA entity links resolve through this route.

### No Home Assistant configured

When neither `home_assistant.ingress_url` nor `home_assistant_url` is configured, both consumers fall back to `public_url` (for example `https://lookout.example.com`). Notifications and HA sync entities then link directly to the standalone Lookout browser UI instead of an HA panel — no HA chrome and no `/lookout/viewer` path is added.

## Notification controls

Settings → Notifications (and `GET/POST/PUT/DELETE /api/settings/notification-targets`) manages notification targets directly: add, edit, disable, remove, and send a real test push. Every enabled target receives its own disposition; `min_threat_level` is enforced per target, so one HIGH target never receives a MEDIUM event even when a LOW target does.

Quiet hours, rate limits, and global filters live under `notifications` in `config.yaml` and the same Settings panel:

- `quiet_hours` are local-time windows (cross-midnight supported, e.g. `23:00`–`07:00`). `timezone` defaults to `display_timezone`, then the host zone. A push inside a window is suppressed, counted, and still recorded on the stored event.
- `max_per_hour` and `cooldown_seconds` cap real POST attempts per target (a target may override them). Suppressed pushes increment the suppressed counter and never extend the budget; delivery resumes automatically once old attempts age out.
- `event_types` is a global allowlist (`motion`, `sound`, `person`, `ding`); a per-camera `notification_event_types` list is intersected with it and can only narrow it. `min_confidence` gates low-confidence detections while the event is still stored.

`GET /health` exposes `checks.notifications.targets` with per-target last success/failure timestamps and a redacted last error, plus `checks.notifications.suppressed` counters. Suppression never degrades notification health.

All links continue to use the single deep-link base described above: `home_assistant.ingress_url` still wins over `home_assistant_url`, which wins over `public_url`. Multi-target fan-out reuses that same base for every target; `public_url` behavior from #252 is unchanged.

## Status API

| Endpoint | Purpose |
| --- | --- |
| `GET /api/home-assistant/status` | `mode`, last sync, last error, per-camera published timestamps/topics |
| `GET /api/home-assistant/config` | Effective (auto-detected) connection values with masked secrets, for UI prefill |
| `PUT /api/home-assistant/config` | Save connection settings (masked/empty secrets are ignored) |
| `POST /api/home-assistant/test` | Connection test; returns the `mqtt-only` message when no token is configured |
| `POST /api/home-assistant/sync` | Trigger an immediate best-effort reconcile |
| `GET /api/home-assistant/cameras/{id}` | Per-camera sync status and last published time |
