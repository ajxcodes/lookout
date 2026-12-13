# Lookout Architecture Guide

This document provides a comprehensive overview of Lookout's system architecture, design principles, module boundaries, and guidelines for extending the platform with custom ports and adapters.

---

## 1. Architectural Philosophy

Lookout adheres strictly to **Hexagonal Architecture** (also known as Ports and Adapters). The core objective is decoupling domain business logic from infrastructure, storage backends, external APIs, and presentation layers.

```
       +-------------------------------------------------------+
       |                  Presentation / Ingress               |
       |  FastAPI REST API  |  Web Viewer SPA  |  SSE Hub      |
       +-------------------------------------------------------+
                                   |
                                   v  (uses Ingress Port)
       +-------------------------------------------------------+
       |                    Lookout Domain                     |
       |                                                       |
       |   Models: CameraEvent, ThreatLevel, CascadeResult     |
       |   Services: EventProcessingService                    |
       +-------------------------------------------------------+
                                   |
                                   v  (calls Egress Port)
       +-------------------------------------------------------+
       |                   Infrastructure / Egress             |
       |  SQLite WAL Repo  |  FFmpeg  |  AI Cascade  |  HA Bus |
       +-------------------------------------------------------+
```

### Core Invariants & Boundaries
1. **Zero External I/O in Domain**:
   - `lookout.domain` must NEVER import `fastapi`, `starlette`, `httpx`, `sqlite3`, `subprocess`, `requests`, or any adapter module.
   - All external communication occurs strictly through protocols defined in `lookout.ports`.
2. **Ports are Runtime-Checkable Protocols**:
   - Every port in `lookout.ports.ingress` and `lookout.ports.egress` is a `@runtime_checkable typing.Protocol`.
   - Adapters implement these protocols implicitly via structural typing.
3. **No Sibling Adapter Cross-Imports**:
   - An adapter in `lookout.adapters` must not directly import another sibling adapter (e.g. `adapters.sqlite` must never import `adapters.web`).
   - Adapters interact solely via domain services or through dependency injection.

---

## 2. Directory Layout & Layer Responsibilities

```
src/lookout/
├── domain/                    # Pure business logic and domain entities
│   ├── models.py              # CameraEvent, ThreatLevel, EventCategory, etc.
│   └── service.py             # EventProcessingService orchestration
├── ports/                     # Protocol boundary contracts
│   ├── ingress.py             # EventIngressPort
│   └── egress.py              # EventRepositoryPort, VisionInferencePort, etc.
├── adapters/                  # Concrete infrastructure implementations
│   ├── sqlite/                # SQLite WAL repository and FTS5 search
│   ├── ai_cascade.py          # Multi-tier local/remote inference cascade
│   ├── ffmpeg.py              # Video transcoding and snapshot extraction
│   ├── go2rtc.py              # go2rtc stream hub integration
│   ├── home_assistant.py      # HA REST event bus and logbook egress
│   ├── ring.py                # Ring stream integration
│   └── web/                   # FastAPI ASGI server, routes, SSE hub, SPA
└── config/                    # Pydantic schema validation and YAML loader
    ├── schema.py              # LookoutConfig schema
    └── loader.py              # File loader with env var substitution
```

---

## 3. Port Protocols Specification

### Ingress Ports (`src/lookout/ports/ingress.py`)
- **`EventIngressPort`**:
  - `ingest_raw_event(camera_id: str, payload: bytes | dict[str, Any]) -> CameraEvent`
  - `process_event(event: CameraEvent) -> CameraEvent`

### Egress Ports (`src/lookout/ports/egress.py`)
- **`EventRepositoryPort`**: Persistence, querying, filtering, and deletion of camera events.
- **`VisionInferencePort`**: Scene analysis, bounding boxes, category classification, and confidence scoring.
- **`FaceRecognitionPort`**: Known face matching against enrolled resident gallery.
- **`AudioClassifierPort`**: model-backed acoustic classification with an explicit unavailable state (glass break, siren, alarm, pet vocalization).
- **`MediaAudioPort`**: bounded audio extraction from stored event media; returns the real audio extent or a named unavailable reason.
- **`VideoRecorderPort`**: Snapshot capture and clip recording.
- **`MediaTranscoderPort`**: Video transcoding (e.g. RTSP to MP4 H.264/AAC).
- **`NotificationPort`**: Alert dispatch to external endpoints (ntfy, Home Assistant, Pushover).

---

## 4. Extending Lookout: Step-by-Step Tutorials

### How to Add a New Camera Adapter
1. **Define Adapter Class**:
   Create a new module in `src/lookout/adapters/my_camera.py`:
   ```python
   from lookout.ports.egress import VideoRecorderPort


   class MyCameraAdapter(VideoRecorderPort):
       def __init__(self, host: str, token: str) -> None:
           self.host = host
           self.token = token

       async def capture_snapshot(self, camera_id: str) -> str:
           # Capture snapshot image and return file path or URI
           return f"/data/snapshots/{camera_id}_snapshot.jpg"

       async def record_clip(self, camera_id: str, duration: float = 10.0) -> str:
           # Record short video clip and return file path or URI
           return f"/data/clips/{camera_id}_clip.mp4"
   ```

2. **Verify Protocol Conformance**:
   Add a test in `tests/test_ports_and_adapters.py`:
   ```python
   from lookout.ports.egress import VideoRecorderPort
   from lookout.adapters.my_camera import MyCameraAdapter


   def test_my_camera_implements_video_recorder_port():
       adapter = MyCameraAdapter(host="camera.local", token="secret")
       assert isinstance(adapter, VideoRecorderPort)
   ```

3. **Wire into Application**:
   Expose configuration in `lookout.config.schema` and inject into `EventProcessingService`.

---

### How to Add a New AI Inference Adapter
1. **Implement `VisionInferencePort`**:
   ```python
   from lookout.ports.egress import VisionInferencePort
   from lookout.domain.models import EventCategory, DetectionMetrics, InferenceProvenance


   class CoralEdgeTpuVisionAdapter(VisionInferencePort):
       async def analyze_scene(
           self, image_bytes: bytes
       ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
           # Run hardware-accelerated model inference
           metrics = DetectionMetrics(confidence=0.95, bounding_boxes=[])
           provenance = InferenceProvenance(
               provider="coral_edge_tpu",
               model_name="mobilenet_ssd_v2",
               latency_ms=12.4,
               confidence=0.95,
           )
           return EventCategory.UNKNOWN_VISITOR, metrics, provenance
   ```

2. **Run Boundary Tests**:
   Run `uv run pytest tests/test_architecture.py` to ensure no illegal imports were introduced.

---

## 5. Architectural Fitness Tests

Architecture rules are automatically verified in CI using `tests/test_architecture.py`. These tests parse AST syntax trees to guarantee:
- `test_domain_has_no_adapter_or_external_imports`
- `test_ports_are_runtime_checkable`
- `test_ports_have_no_adapter_imports`
- `test_adapters_do_not_cross_import_siblings`
- `test_domain_has_no_web_framework_imports`
- `test_web_adapter_boundary_isolation`

For comprehensive testing documentation and details on the 3-tier Home Assistant testing architecture, see [docs/TESTING.md](TESTING.md).

---

## 6. Boundary Audit (Issue #157)

This audit classified every top-level package into one of five layers and
verified the dependency direction. The arrow means "may depend on":

```
domain (core)  <--  ports (contracts)  <--  config (shared models/IO)  <--  adapters / providers (infrastructure)
                                                                     <--  api.py / cli.py / __main__.py (composition roots)
```

### Enforced rules

| Rule | Statement | Enforcement |
|---|---|---|
| R1 | `lookout.domain` imports only `lookout.domain.*`, `lookout.ports.*` and the stdlib (static **and** dynamic imports) | `test_domain_imports_stay_within_core` |
| R2 | `lookout.ports` imports only `lookout.ports.*`, `lookout.domain.*` (typing) and the stdlib | `test_ports_imports_stay_within_core` |
| R3 | `lookout.config` must not import `lookout.adapters` or `lookout.providers` (it may import `lookout.domain`) | `test_config_does_not_import_outer_layers` |
| R4 | `lookout.adapters.memory` and `lookout.adapters.sqlite` are leaf adapters: no other adapter imports | `test_memory_and_sqlite_adapters_are_isolated` |
| R5 | Top-level `lookout.adapters.*` sibling imports are frozen to the documented register | `test_top_level_adapter_cross_imports_are_tracked` |
| R6 | `lookout.providers` must not import `lookout.adapters` beyond the documented register | `test_provider_adapter_imports_are_tracked` |

`lookout.adapters.web` is the presentation/composition adapter: it is allowed to
compose other adapters and provider drivers (it is the web composition root).
`api.py`, `cli.py` and `__main__.py` are composition roots and may import every
layer.

### Verified boundaries

- `lookout.domain.models` and `lookout.domain.sd_coverage`: stdlib only.
- `lookout.ports.egress` / `ingress`: stdlib plus `lookout.domain.models` under `TYPE_CHECKING` only.
- `lookout.config`: no `lookout.adapters` / `lookout.providers` imports.
- `lookout.adapters.memory`, `lookout.adapters.sqlite`: no imports of any other adapter.
- All mock/real adapters checked by the runtime-checkable port tests still satisfy their ports.

### Violations found

| ID | Violation | Location | Resolution |
|---|---|---|---|
| V1 | Domain dynamically imports an adapter: `importlib.import_module("lookout.adapters.audio_classifier")` | `src/lookout/domain/service.py` | **Fixed**: the taxonomy moved to `lookout.domain.acoustic` |
| V2 | Domain imports a web framework and an HTTP client: `importlib.import_module("fastapi")`, `importlib.import_module("httpx")` | `src/lookout/domain/ptz_service.py` | **Fixed**: the domain raises `lookout.domain.errors.DomainError` subclasses; `lookout.adapters.web.errors` owns the HTTP mapping |
| V3 | Domain performs config-file I/O: `import yaml` + `Path(...).write_text(...)` | `src/lookout/domain/ptz_service.py` | **Fixed**: persistence goes through `ConfigStorePort`; `lookout.adapters.config_store.AtomicConfigStore` implements it |
| V4 | A port depends on the config schema: `from lookout.config.schema import CameraConfig, LookoutConfig` | `src/lookout/ports/sidecar_provider.py` | **Fixed**: the provider SPI moved to `lookout.providers.base` |
| V5 | Package cycle `providers` <-> `adapters` (8 provider->adapter edges) | `providers/auth_service.py`, `providers/credential_probe.py`, `providers/ring/authenticator.py`, `providers/ring/device_settings.py` | **Tracked** (see below) |
| V6 | 46 top-level adapter sibling imports | `src/lookout/adapters/*.py` | **Tracked** (see below) |

### Tracked exceptions

V5 and V6 are frozen by ratchet tests instead of being removed in this change.
Both registers live in `tests/test_architecture.py`
(`TRACKED_PROVIDER_ADAPTER_IMPORTS` and `TRACKED_SIBLING_ADAPTER_IMPORTS`) and
are compared for **equality**: a new leak fails, and a silently fixed leak also
fails until the register and this document are updated.

- **V5 (providers <-> adapters cycle):** the Ring/Wyze provider drivers own
  token/session primitives that currently live in `adapters/ring_auth.py` and
  `adapters/ring_native.py`, while the HTTP adapter and sidecar registry consume
  provider drivers. Breaking the cycle means relocating the vendor transport
  modules into `providers/<vendor>/` - a dedicated follow-up. The ratchet
  freezes the exact 8 edges so no new cycle edge can appear.
- **V6 (adapter sibling imports):** the 46 edges are intra-vendor composition
  (Ring transport family, Wyze transport family, native stream family), shared
  utility leaves (`tempfile`, `subprocess_utils`), and thin alias modules
  (`fastapi` -> `fastapi_ingress`, `ntfy_dispatcher` -> `ntfy`,
  `home_assistant_egress` -> `home_assistant`). The `ai_cascade` -> `light_ml`
  edge is the cascade's local tier composing the ONNX YOLOv8 detector.
  Splitting the adapter families into separate packages is a dedicated
  follow-up. The audio pipeline now shares `lookout/audio_probe.py` and receives
  the muxer and segment lookup from `adapters/web/app.py`, so the four 0.10.3
  audio edges are gone (#278).

### Adding a new adapter

1. Implement the port: a class with the protocol methods, nothing more.
2. Verify conformance: `assert isinstance(adapter, Port)` in a test.
3. Wire it only in a composition root (`adapters/web/app.py`, `api.py`,
   `cli.py`, `__main__.py`), never in `domain` or `ports`.
4. Never import an outer layer from `domain`/`ports`; if the core needs new
   behaviour, add a port in `lookout.ports` and implement it in an adapter.
5. Update a ratchet register only with a documented reason in this section.

## 7. Presentation Boundary (Issue #174)

The CSS design system is **not** a hexagonal layer. The hexagon (domain <- ports
<- config <- adapters) describes where behaviour lives; the presentation
boundary describes how the web adapter paints itself. `lookout.domain` and
`lookout.ports` never know that CSS, classes or static files exist.

```
tokens.css -> primitives.css -> components.css -> viewer.css / setup.css
```

| Layer | File | Owns | May consume |
|---|---|---|---|
| tokens | tokens.css | custom properties only | nothing |
| primitives | primitives.css | unstyled building blocks (.btn, .badge, .status-pill) | tokens |
| components | components.css | composed widgets (provider auth, discovery, timeline) | tokens + primitive classes |
| page | viewer.css / setup.css (unlayered) | page composition and page-only overrides | all three layers |

`viewer.css` and `setup.css` declare `@layer tokens, primitives, components;`
before their imports, and each layer file wraps its rules in one matching
`@layer <name> { }` block. Page rules stay unlayered, so a page override still
wins over a layered component rule, matching the pre-existing cascade order.
Components consume tokens; they never declare custom properties.

The boundary is enforced by `tests/test_presentation_boundary.py`:

- layer order and wrapper shape (`test_entry_stylesheets_declare_layer_order`, `test_design_system_files_are_wrapped_in_their_layer`);
- token-only primitives/components (`test_components_and_primitives_have_no_raw_token_values`, `test_design_system_layers_only_use_tokens_defined_in_tokens_css`);
- no new inline layout (`test_no_undeclared_inline_layout_assignments`); the 127 legacy `style.display` toggles are a frozen debt register;
- domain/ports asset isolation (`test_domain_and_ports_do_not_reference_web_assets`).

`tests/test_css_class_coverage.py` remains the rendered-class coverage guard from
issue #173, and `tests/test_architecture.py` remains the hexagon guard.

## 8. Viewer Event Filter Contract (Issue #195)

`lookout.domain.event_filters` owns the viewer filter vocabulary. Every chip id
is a canonical token resolved server-side by `resolve_event_filter()`; the list
route, the counts route and the SSE stream consume the same predicate, so the
list, the counts and live additions cannot disagree. `filter` and `category`
together are rejected with HTTP 400, a blank token counts as absent, and an
unknown token (or an out-of-range `min_threat`) returns HTTP 400 instead of an
unfiltered page.

| Chip token | Predicate |
|---|---|
| `all` | any category except `false_positive` (default) |
| `all_events` | any category, including `false_positive` |
| `doorbell` | not `false_positive`, and `metadata.kind` or `metadata.trigger` is `ding` |
| `person` | `unknown_visitor` |
| `resident` | `verified_resident` |
| `vehicle` | `vehicle` |
| `courier` | `courier_delivery` |
| `food` | `food_delivery` |
| `package` | `package_event` |
| `pet` | `known_pet` or `pet_elimination` (an overlap, not a partition) |
| `known_pet` | `known_pet` |
| `pet_elimination` | `pet_elimination` |
| `wildlife` | `animal_wildlife` |
| `threat` | not `false_positive`, and `threat_level >= MEDIUM` (no fake category) |
| `audio` | `acoustic_anomaly` |
| `manual_capture` | `manual_capture` |
| `ignored` | `false_positive` (the audit path) |

Exact `EventCategory` values and the legacy aliases `false_positive` -> `ignored`
and `manual` -> `manual_capture` stay accepted at the resolver boundary, so a
cached pre-fix viewer keeps filtering. Only the 17 rows above are rendered.

`GET /api/events` returns events matching the active token together with `total`,
the filtered count for the same predicate (the page size caps the returned rows,
not the reported total). It also returns `has_more` and an opaque `next_cursor`;
following that cursor yields rows strictly older than the page's last
`(timestamp, id)`, so an insert at the head or a retention delete cannot shift a
page. `offset` is still accepted for legacy clients, but `cursor` wins. Row order
is the total `(timestamp DESC, id DESC)`, so equal timestamps cannot duplicate or
skip a row across pages. `GET /api/events/camera-counts` takes the same predicate
parameters (camera scope, chip, time window, query, zone, entity) and returns
`{"counts": {<camera_id>: <int>, ...}, "total": <int>}`: the switcher badges are
server-side scope totals, not counts of the loaded page. `GET /api/events/histogram`
requires `start_time`, `end_time` and an optional `buckets` (1-288, default 48)
and returns `{"start", "end", "bucket_seconds", "total", "buckets": [...]}`; the
buckets are half-open `[start, end)` except the last, which includes `end`, so
their sum equals the filtered window total the scrubber draws. `GET /api/events/counts`
returns `{"counts": {<chip>: <int>, ...}, "scope_total": <int>}` for the current camera
(`camera_id` / repeated `camera_ids`), time, query, zone and entity scope. The
active chip is deliberately not a counts parameter: counts are membership counts,
so `doorbell` and `threat` can overlap other chips and `all` is not the sum of
the remaining rows. The stream (`/api/events/stream?filter=<token>`) reconnects
per filter and drops events that do not match the active predicate, including
false positives on the default stream; it also accepts `camera_id` and repeated
`camera_ids` and drops events outside that camera scope.

## 9. Reference-Photo Re-identification (Issue #259)

Saved pets and vehicles can carry reference photos through
`lookout.adapters.photo_recognition.PhotoRecognitionAdapter`. The Settings entity
row uploads a file to `POST /api/entities/{id}/photos`, which
stores it under `data/entities/<id>/`, appends `/media/entities/<id>/<file>` to
the members repository, the runtime catalog, the in-memory config entry, and the
live matcher, and serves it from the normal `/media/{path}` route. Delete removes
both the file and every catalog reference. Startup hydration re-registers
persisted pet/vehicle members into the matcher; resident rows are skipped.

The evidence flow is the #258 contract, unchanged: the adapter crops each
detection box, scores the crop against the enrolled references of that box's
class, and emits `{entity_id: score}` only when the best score clears
`entity_matching.photo_similarity_threshold`. The matcher merges those scores
with any other `EntityIdentityEvidence` and still requires `min_confidence` and
an `ambiguity_margin` lead over the runner-up. A miss, an ambiguous pair, an
unreadable frame/reference, a flat image, or an unavailable backend leaves the
box unnamed, so event copy says `unknown vehicle` / `unknown pet`. The
`allow_singleton_match` prior is never consulted by photo matching.

No trained image encoder is bundled. The shipped baseline is a documented
colour-layout (saturation-weighted soft-binned chromaticity) plus 12x12 average
hash descriptor behind an injectable `PhotoDescriptorBackend`; it is an
appearance heuristic, not biometric recognition, and a real CLIP/ONNX encoder can
replace the backend without changing the matcher contract. Resident face
recognition stays separate, and `FaceRecognitionAdapter`'s deterministic
pseudo-embedding remains a placeholder: it is not evidence for pets or vehicles
until a real face extractor is configured.

## 10. Match Explanation (Issue #294)

The event payload and the player can explain *why* a name was applied without
changing the decision. `lookout.domain.match_explanation` projects the matcher's
ranked candidates into `metadata["identity_match"]`, which serialization exposes
as `match_explanation`:

```json
{
  "version": 1,
  "status": "matched",
  "min_confidence": 0.6,
  "ambiguity_margin": 0.1,
  "photo_threshold": 0.85,
  "boxes": [
    {
      "box_index": 0,
      "label": "dog",
      "entity_type": "pet",
      "status": "matched",
      "entity_name": "Mochi",
      "score": 0.9123,
      "source": "reference_photo",
      "threshold": 0.85,
      "threshold_met": true,
      "margin_met": true,
      "reference": "/media/entities/pet-mochi/ref.png",
      "catalog_url": "api/entities/pet-mochi",
      "candidates": []
    }
  ]
}
```

* **Additive.** The five-tuple `match_entities_for_boxes(...)` and the
  `{box_index: {entity_id: score}}` photo map are unchanged; the detailed entry
  points (`match_entities_detailed`, `match_boxes_detailed`) are projections of
  the same inputs. `record_explanation` merges by box and never downgrades a
  scored Pass 1 match in Pass 2.
* **Allowlisted.** Sources are `face_embedding`, `reference_photo`,
  `attributes`, `catalog`, `singleton_opt_in`, and `provider`. Reasons are
  `below_threshold`, `ambiguous`, `no_catalog`, `no_evidence`,
  `unscoped_evidence`, and `photo_unavailable`. Scores are rounded to four
  decimals and clamped to `[0, 1]`; names are control-stripped and capped; ids
  reject `/`, `\`, `?`, and `#`, so they cannot become a URL path.
* **Verified references.** A stored reference survives only when it is a
  relative `/media/` URI with no `..`, `?`, `#`, or `//`. `serialize_event_for_read`
  re-confirms the file inside the media root with `reference_media_url` and
  otherwise falls back to the catalog index photo. The matched-reference
  thumbnail uses that same verified file.
* **No photo for a rejected candidate.** `reference` is emitted only on a
  matched box; candidate objects have no photo/reference field at all. An
  unknown detection shows the named rejection reason and the evaluated
  candidates, never a saved resident's, pet's, or vehicle's image.

The player renders the explanation in both the AI details card and the story
panel via `utils/match-explanation.js`. Matched boxes show the score, source,
threshold, ambiguity margin, thumbnail, a catalog link, and (when the story has
an action for that entity) "Correct this match", which posts the existing story
correction. Unknown boxes list the candidates with no `<img>`. The catalog
anchor defaults to `?open=settings&section=entity-catalog&entity=<id>` and is
intercepted by `SettingsModal.openEntity(id)` when JavaScript is wired, so the
control works with and without the callback.

## 11. Synchronized Multi-Camera Review (Issue #295)

`GET /api/recordings/sync?camera_id=a&camera_id=b&date=YYYY-MM-DD` serves the
review. One `collect_segments(base, camera_id=None, day=date)` scan is grouped by
`span.camera_id`, so 1–4 cameras share one index pass. The response is a day
envelope plus per camera:

```json
{
  "date": "2026-12-12",
  "day_start": "2026-12-12T00:00:00-06:00",
  "day_end": "2026-12-13T00:00:00-06:00",
  "range": {"start": "…", "end": "…"},
  "overlap": {"start": "…", "end": "…"} | null,
  "initial_position": "…",
  "cameras": [{
    "camera_id": "front-door",
    "name": "Front door",
    "supported": true, "enabled": true, "state": "idle", "reason": null,
    "segments": [], "events": [],
    "coverage": {"start": "…", "end": "…", "intervals": [], "gaps": [], "gap_count": 0},
    "summary": {"segments": 3, "recorded_seconds": 180.0, "event_clips": 0},
    "clock": {"skew_seconds": 4.0, "skew_source": "measured"}
  }]
}
```

`range` is the union of every camera's coverage window; `overlap` is the
intersection and is `null` unless at least two cameras have media. Unknown,
unsafe, and fifth-plus camera ids and a malformed date are `400` with a precise
`detail`; segment paths and media URIs stay relative.

**One clock, many decoders.** `components/multi-camera-review.js` advances one
host-clock position (`anchorPosition + (hostNow() - anchorHost)`), never a
media element's `timeupdate`. Each pane resolves independently, so a gap, an
empty day, or an unsupported provider can only change that pane's state and can
never pause or stall the shared timeline.

**Wall clock -> camera clock -> media time.** The `utils/multi-camera-sync.js`
model maps the shared instant as
`cameraTime = sharedTime + (skewSeconds + offsetSeconds) * 1000` and
`mediaSeconds = (cameraTime - source.startMs) / 1000`. Positive skew means the
recorder clock leads the storage clock, so the pane shows a frame stamped later
than the shared instant. The manual offset is a per-browser preference stored
under `lookout_multicam_offset_<cameraId>`.

**Skew is measured, not invented.** `domain.recordings.clock_skew_seconds`
takes the median `end - mtime` over closed spans, excluding the newest span
(the index derives its end from that same `mtime`), skipping naive timestamps,
and rejecting samples beyond ±300 s. One-segment cameras therefore report
`0.0` with `skew_source: "unmeasured"`.

**Continuous wins, clips fill holes.** Source resolution is two-pass: a covering
continuous segment always beats an event clip at the same instant, and a clip is
used only when continuous media is absent. Panes are runtime-created `<video>`
elements bound to the existing `PlayerController`; `index.html` keeps exactly one
static `<video>`, and the component writes no inline layout styles. Audio is
muted on every pane by default and the selector unmutes exactly one camera.
Desktop renders a grid keyed by `data-count`; below 960 px the review renders one
pane plus a tab switcher.
