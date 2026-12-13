/**
 * Synchronized multi-camera review.
 *
 * Panes are runtime-created `<video>` elements, each driven by the existing
 * `PlayerController`. One host-clock driven position is the source of truth:
 * wall clock -> camera clock (skew + manual offset) -> media time. A camera in
 * a gap, with no media, or on an unsupported provider therefore only changes
 * its own pane state and can never stall the shared timeline.
 */
import { apiFetch, readErrorDetail } from "../utils/api.js";
import { PlayerController, SEEK_KEY_STEP_SECONDS } from "./player-controller.js";
import { resolveUrl } from "../utils/url.js";
import { formatClockTime } from "../utils/timezone.js";
import {
  MULTI_CAMERA_MAX,
  MULTI_CAMERA_MIN,
  SYNC_PAGE_STEP_SECONDS,
  buildPaneSources,
  laneModel,
  localDayKey,
  planSync,
  resolvePaneCamera,
  reviewLayout,
  sharedRange,
  statusLabel,
} from "../utils/multi-camera-sync.js";

const DEFAULT_TICK_MS = 250;
const DEFAULT_RANGE_MS = 60 * 1000;

function defaultVideoFactory() {
  const video = document.createElement("video");
  video.muted = true;
  video.autoplay = false;
  video.preload = "metadata";
  video.setAttribute("playsinline", "");
  return video;
}

function defaultCreateController({ video, container, surface }) {
  return new PlayerController({
    video,
    container,
    surface,
    dialogOpen: () => false,
  });
}

function toMillis(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

function signedSeconds(value) {
  const number = Number(value);
  const safe = Number.isFinite(number) ? number : 0;
  return `${safe >= 0 ? "+" : "-"}${Math.abs(safe).toFixed(1)}s`;
}

function roundedSeconds(value) {
  return String(Math.round(Number(value) * 1000) / 1000);
}

export class MultiCameraReview {
  constructor({
    root = null,
    fetchImpl = apiFetch,
    cameras = [],
    videoFactory = defaultVideoFactory,
    createController = defaultCreateController,
    storage = null,
    timers = null,
    tickMs = DEFAULT_TICK_MS,
    now = null,
    hostNow = null,
    onClose = null,
  } = {}) {
    this.root = root;
    this.fetchImpl = fetchImpl;
    this.cameras = Array.isArray(cameras) ? cameras.filter(Boolean) : [];
    this.videoFactory = videoFactory;
    this.createController = createController;
    this.storage = storage;
    this.timers = timers;
    this.tickMs = Number.isFinite(Number(tickMs)) && Number(tickMs) > 0 ? Number(tickMs) : DEFAULT_TICK_MS;
    this.now = typeof now === "function" ? now : () => Date.now();
    this.hostNow = typeof hostNow === "function" ? hostNow : () => Date.now();
    this.onClose = typeof onClose === "function" ? onClose : null;

    this.selectedIds = [];
    this.payload = null;
    this.panes = [];
    this.range = null;
    this.positionMs = 0;
    this.playing = false;
    this.activeIndex = 0;
    this.audioCameraId = null;
    this.layout = "grid";
    this.viewportWidth = 0;

    this._timer = null;
    this._anchorPositionMs = 0;
    this._anchorHostMs = 0;
    this._bound = false;

    this._resolveElements();
    this._bindOnce();
    this._showSetup();
    this._renderPicker();
    this._updatePlayButton();
  }

  // -- element wiring -------------------------------------------------------

  _el(id) {
    if (this.root && typeof this.root.querySelector === "function") {
      const found = this.root.querySelector(`#${id}`);
      if (found) return found;
    }
    return typeof document !== "undefined" ? document.getElementById(id) : null;
  }

  _resolveElements() {
    this.pickerEl = this._el("multi-camera-picker");
    this.atInput = this._el("multi-camera-at");
    this.startButton = this._el("multi-camera-start");
    this.setupStatusEl = this._el("multi-camera-setup-status");
    this.setupEl = this._el("multi-camera-setup");
    this.reviewEl = this._el("multi-camera-review");
    this.playButton = this._el("multi-camera-play");
    this.prevButton = this._el("multi-camera-prev");
    this.nextButton = this._el("multi-camera-next");
    this.audioSelect = this._el("multi-camera-audio");
    this.clockEl = this._el("multi-camera-clock");
    this.scrubEl = this._el("multi-camera-scrub");
    this.playheadEl = this._el("multi-camera-scrub-playhead");
    this.lanesEl = this._el("multi-camera-lanes");
    this.tabsEl = this._el("multi-camera-tabs");
    this.panesEl = this._el("multi-camera-panes");
    this.closeButton = this._el("multi-camera-close");
  }

  _bindOnce() {
    if (this._bound) return;
    this._bound = true;
    this._on(this.startButton, "click", () =>
      this.start({ cameraIds: this.selectedIds, at: this.atInput ? this.atInput.value : null }),
    );
    this._on(this.closeButton, "click", () => this.close());
    this._on(this.playButton, "click", () => this.toggle());
    this._on(this.prevButton, "click", () => this.step(-SEEK_KEY_STEP_SECONDS));
    this._on(this.nextButton, "click", () => this.step(SEEK_KEY_STEP_SECONDS));
    this._on(this.audioSelect, "change", () =>
      this.setAudioCamera(this.audioSelect && this.audioSelect.value ? this.audioSelect.value : null),
    );
    this._on(this.scrubEl, "keydown", (event) => this._handleScrubKey(event));
    this._on(this.scrubEl, "click", (event) => this._handleScrubClick(event));
    if (
      typeof globalThis !== "undefined" &&
      globalThis.window &&
      typeof globalThis.window.addEventListener === "function"
    ) {
      globalThis.window.addEventListener("resize", () => this.setLayout(this._viewportWidth()));
    }
  }

  _on(element, type, handler) {
    if (element && typeof element.addEventListener === "function") {
      element.addEventListener(type, handler);
    }
  }

  // -- camera picker / setup ------------------------------------------------

  setCameras(cameras) {
    this.cameras = Array.isArray(cameras) ? cameras.filter(Boolean) : [];
    const known = new Set(this.cameras.map((camera) => camera && camera.id));
    this.selectedIds = this.selectedIds.filter((id) => known.has(id));
    this._renderPicker();
    return this.cameras;
  }

  getSelectedCameraIds() {
    return [...this.selectedIds];
  }

  _renderPicker() {
    const picker = this.pickerEl;
    if (!picker) return;
    picker.innerHTML = "";
    const selected = new Set(this.selectedIds);
    this.cameras.forEach((camera) => {
      if (!camera || !camera.id) return;
      const option = document.createElement("label");
      option.className = "multi-camera-option";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = camera.id;
      input.checked = selected.has(camera.id);
      input.disabled = !input.checked && selected.size >= MULTI_CAMERA_MAX;
      input.addEventListener("change", () => {
        if (input.checked) {
          if (this.selectedIds.length >= MULTI_CAMERA_MAX) {
            input.checked = false;
            this._setSetupStatus(`Select at most ${MULTI_CAMERA_MAX} cameras`);
            return;
          }
          if (!this.selectedIds.includes(camera.id)) this.selectedIds.push(camera.id);
        } else {
          this.selectedIds = this.selectedIds.filter((id) => id !== camera.id);
        }
        this._setSetupStatus("");
        const inputs =
          typeof picker.querySelectorAll === "function" ? picker.querySelectorAll("input") : [];
        inputs.forEach((box) => {
          box.disabled = !box.checked && this.selectedIds.length >= MULTI_CAMERA_MAX;
        });
      });
      const name = document.createElement("span");
      name.textContent = camera.name || camera.id;
      option.appendChild(input);
      option.appendChild(name);
      picker.appendChild(option);
    });
  }

  _setSetupStatus(message) {
    if (!this.setupStatusEl) return;
    this.setupStatusEl.textContent = message || "";
  }

  _showSetup() {
    if (this.setupEl) this.setupEl.hidden = false;
    if (this.reviewEl) this.reviewEl.hidden = true;
  }

  _showReview() {
    if (this.setupEl) this.setupEl.hidden = true;
    if (this.reviewEl) this.reviewEl.hidden = false;
  }

  _datetimeLocalValue(at) {
    const ms = this._instantMs(at);
    const date = new Date(Number.isFinite(ms) ? ms : this.now());
    if (Number.isNaN(date.getTime())) return "";
    const pad = (value) => String(value).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
      date.getDate(),
    )}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  _instantMs(at) {
    if (at instanceof Date) return at.getTime();
    if (typeof at === "number") return at;
    if (typeof at === "string" && at.trim()) {
      const ms = new Date(at).getTime();
      return Number.isFinite(ms) ? ms : NaN;
    }
    return NaN;
  }

  /** Show setup with the picker and start time prefilled; never fetches. */
  open({ cameraIds = [], at = null } = {}) {
    this._stopClock();
    this.playing = false;
    this.positionMs = 0;
    this.range = null;
    this.audioCameraId = null;
    this._teardownPanes();
    const known = new Set(this.cameras.map((camera) => camera && camera.id));
    this.selectedIds = (Array.isArray(cameraIds) ? cameraIds : [])
      .filter((id) => known.has(id))
      .slice(0, MULTI_CAMERA_MAX);
    this._renderPicker();
    if (this.atInput) this.atInput.value = this._datetimeLocalValue(at);
    this._setSetupStatus("");
    this._showSetup();
    this._updatePlayButton();
    return this.getSelectedCameraIds();
  }

  /** Fetch one scan, mount one pane per camera, and start the shared clock. */
  async start({ cameraIds = this.selectedIds, at = this.atInput ? this.atInput.value : null } = {}) {
    const ids = [];
    (Array.isArray(cameraIds) ? cameraIds : []).forEach((id) => {
      if (id && !ids.includes(id)) ids.push(id);
    });
    if (ids.length < MULTI_CAMERA_MIN || ids.length > MULTI_CAMERA_MAX) {
      this._setSetupStatus(`Select ${MULTI_CAMERA_MIN} to ${MULTI_CAMERA_MAX} cameras`);
      return false;
    }
    const atMs = this._instantMs(at);
    if (!Number.isFinite(atMs)) {
      this._setSetupStatus("Choose a valid start time");
      return false;
    }
    this._setSetupStatus("");
    const date = localDayKey(atMs);
    let payload = null;
    try {
      const params = new URLSearchParams();
      ids.forEach((id) => params.append("camera_id", id));
      params.set("date", date);
      const response = await this.fetchImpl(`/api/recordings/sync?${params.toString()}`);
      if (!response || !response.ok) {
        this._setSetupStatus(
          (response ? await readErrorDetail(response) : "") ||
            "Couldn't load synchronized recordings",
        );
        return false;
      }
      payload = await response.json();
    } catch (_error) {
      this._setSetupStatus("Couldn't load synchronized recordings");
      return false;
    }
    if (!payload || typeof payload !== "object") payload = {};
    this.selectedIds = ids;
    this.payload = payload;
    this._buildPanes(ids, payload, atMs);
    this._showReview();
    this.setPosition(atMs, { seek: true });
    this.play();
    return true;
  }

  // -- pane construction ----------------------------------------------------

  _cameraEntry(idsById, cameraId) {
    const row = idsById.get(cameraId);
    if (row) {
      return {
        cameraId,
        name: String(row.name || cameraId),
        supported: row.supported !== false,
        enabled: row.enabled !== false,
        reason: row.reason || null,
        state: String(row.state || ""),
        skewSeconds: Number((row.clock && row.clock.skew_seconds) || 0) || 0,
        segments: Array.isArray(row.segments) ? row.segments : [],
        events: Array.isArray(row.events) ? row.events : [],
      };
    }
    return {
      cameraId,
      name: cameraId,
      supported: true,
      enabled: true,
      reason: null,
      state: "empty",
      skewSeconds: 0,
      segments: [],
      events: [],
    };
  }

  _buildPanes(ids, payload, atMs) {
    this._teardownPanes();
    const idsById = new Map(
      (Array.isArray(payload.cameras) ? payload.cameras : [])
        .filter((row) => row && row.camera_id)
        .map((row) => [row.camera_id, row]),
    );
    const entries = [];
    ids.forEach((cameraId) => {
      const data = this._cameraEntry(idsById, cameraId);
      const sources = buildPaneSources({ segments: data.segments, events: data.events });

      const pane = document.createElement("div");
      pane.className = "multi-camera-pane";
      pane.id = `multi-camera-pane-${cameraId}`;
      pane.setAttribute("role", "tabpanel");
      pane.setAttribute("aria-label", `${data.name} · ${statusLabel("empty")}`);

      const header = document.createElement("div");
      header.className = "multi-camera-pane-header";
      const nameEl = document.createElement("span");
      nameEl.className = "multi-camera-pane-name";
      nameEl.textContent = data.name;
      const headerStatus = document.createElement("span");
      headerStatus.className = "multi-camera-pane-status";
      header.appendChild(nameEl);
      header.appendChild(headerStatus);

      const stage = document.createElement("div");
      stage.className = "multi-camera-stage";
      const video = this.videoFactory();
      if (video) {
        video.muted = true;
        stage.appendChild(video);
      }
      const statusEl = document.createElement("div");
      statusEl.className = "multi-camera-status";
      statusEl.setAttribute("role", "status");
      statusEl.setAttribute("aria-live", "polite");
      stage.appendChild(statusEl);

      const meta = document.createElement("div");
      meta.className = "multi-camera-pane-meta";
      const clockEl = document.createElement("span");
      clockEl.className = "multi-camera-pane-clock";
      clockEl.textContent = "—";
      const offsetEl = document.createElement("span");
      offsetEl.className = "multi-camera-pane-offset";
      const back = document.createElement("button");
      back.type = "button";
      back.className = "multi-camera-offset";
      back.textContent = "−1s";
      back.setAttribute("aria-label", `Move ${data.name} 1 second earlier`);
      back.addEventListener("click", () => this.nudgeOffset(cameraId, -1));
      const forward = document.createElement("button");
      forward.type = "button";
      forward.className = "multi-camera-offset";
      forward.textContent = "+1s";
      forward.setAttribute("aria-label", `Move ${data.name} 1 second later`);
      forward.addEventListener("click", () => this.nudgeOffset(cameraId, 1));
      meta.appendChild(clockEl);
      meta.appendChild(offsetEl);
      meta.appendChild(back);
      meta.appendChild(forward);

      pane.appendChild(header);
      pane.appendChild(stage);
      pane.appendChild(meta);
      if (this.panesEl) this.panesEl.appendChild(pane);

      const entry = {
        cameraId,
        name: data.name,
        supported: data.supported,
        enabled: data.enabled,
        reason: data.reason,
        skewSeconds: data.skewSeconds,
        offsetSeconds: this.offsetFor(cameraId),
        segments: data.segments,
        events: data.events,
        sources,
        element: pane,
        video,
        stage,
        headerStatusEl: headerStatus,
        statusEl,
        clockEl,
        offsetEl,
        controller: null,
        status: "empty",
        mediaSeconds: null,
        loadedKey: null,
        pendingSeek: false,
        laneTrack: null,
        laneStatusEl: null,
      };

      if (video) {
        entry.controller = this.createController({
          video,
          container: pane,
          surface: stage,
          seekInput: null,
          timeLabel: null,
        });
        const controller = entry.controller;
        if (controller && typeof controller.setMode === "function") controller.setMode("event");
        if (controller && typeof controller.setSourceKind === "function") {
          controller.setSourceKind("segment");
        }
        if (controller && typeof controller.setSeekable === "function") controller.setSeekable(true);
        if (controller && typeof controller.setMuted === "function") controller.setMuted(true);
        const clearPending = () => {
          entry.pendingSeek = false;
        };
        ["seeked", "loadeddata", "canplay"].forEach((type) => {
          if (typeof video.addEventListener === "function") video.addEventListener(type, clearPending);
        });
      }
      entries.push(entry);
    });
    this.panes = entries;
    this.range = this._resolveRange(payload, entries, atMs);
    this.activeIndex = 0;
    this.layout = "grid";
    this.audioCameraId = null;

    this._renderLanes();
    this._renderTabs();
    this._fillAudioOptions();
    this.setLayout(this._viewportWidth());
    this._renderTimelineUI();
  }

  _resolveRange(payload, entries, atMs) {
    const apiRange = payload && payload.range ? payload.range : null;
    const start = apiRange ? toMillis(apiRange.start) : NaN;
    const end = apiRange ? toMillis(apiRange.end) : NaN;
    if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
      return { startMs: start, endMs: end };
    }
    const shared = sharedRange(entries);
    if (shared && shared.endMs > shared.startMs) return shared;
    const origin = Number.isFinite(atMs) ? atMs : this.now();
    return { startMs: origin, endMs: origin + DEFAULT_RANGE_MS };
  }

  _renderLanes() {
    const lanes = this.lanesEl;
    this.panes.forEach((entry) => {
      if (!lanes) return;
      const lane = document.createElement("div");
      lane.className = "multi-camera-lane";
      const name = document.createElement("span");
      name.className = "multi-camera-lane-name";
      name.textContent = entry.name;
      const track = document.createElement("div");
      track.className = "multi-camera-lane-track";
      const model = laneModel(
        {
          camera_id: entry.cameraId,
          name: entry.name,
          status: entry.status,
          segments: entry.segments,
        },
        { startMs: this.range.startMs, endMs: this.range.endMs },
      );
      model.buckets.forEach((value) => {
        const bucket = document.createElement("span");
        bucket.className = "multi-camera-lane-segment";
        if (value > 0) bucket.setAttribute("data-recorded", "");
        track.appendChild(bucket);
      });
      const status = document.createElement("span");
      status.className = "multi-camera-lane-status";
      status.textContent = statusLabel(entry.status);
      lane.appendChild(name);
      lane.appendChild(track);
      lane.appendChild(status);
      lanes.appendChild(lane);
      entry.laneTrack = track;
      entry.laneStatusEl = status;
    });
  }

  _renderTabs() {
    const tabs = this.tabsEl;
    if (!tabs) return;
    tabs.innerHTML = "";
    this.panes.forEach((entry, index) => {
      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = "multi-camera-tab";
      tab.id = `multi-camera-tab-${entry.cameraId}`;
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-controls", `multi-camera-pane-${entry.cameraId}`);
      tab.setAttribute("aria-selected", "false");
      tab.setAttribute("tabindex", "-1");
      tab.textContent = entry.name;
      tab.addEventListener("click", () => this.setActivePane(index));
      tab.addEventListener("keydown", (event) => this._handleTabKey(event, index));
      tabs.appendChild(tab);
    });
  }

  _fillAudioOptions() {
    const select = this.audioSelect;
    if (!select) return;
    select.innerHTML = "";
    const muted = document.createElement("option");
    muted.value = "";
    muted.textContent = "Muted";
    select.appendChild(muted);
    this.panes.forEach((entry) => {
      const option = document.createElement("option");
      option.value = entry.cameraId;
      option.textContent = entry.name;
      select.appendChild(option);
    });
    select.value = "";
  }

  // -- shared clock ---------------------------------------------------------

  _timers() {
    if (this.timers && typeof this.timers.setInterval === "function") return this.timers;
    if (typeof globalThis !== "undefined") {
      return {
        setInterval: globalThis.setInterval ? globalThis.setInterval.bind(globalThis) : null,
        clearInterval: globalThis.clearInterval ? globalThis.clearInterval.bind(globalThis) : null,
      };
    }
    return {};
  }

  _startClock() {
    this._stopClock();
    const timers = this._timers();
    if (typeof timers.setInterval !== "function") return;
    this._timer = timers.setInterval(() => this.tick(), this.tickMs);
  }

  _stopClock() {
    if (this._timer === null || this._timer === undefined) return;
    const timers = this._timers();
    if (typeof timers.clearInterval === "function") timers.clearInterval(this._timer);
    this._timer = null;
  }

  _currentPosition() {
    if (!this.playing) return this.positionMs;
    const elapsed = Math.max(0, this.hostNow() - this._anchorHostMs);
    return this._anchorPositionMs + elapsed;
  }

  _clampPosition(ms) {
    const value = Number(ms);
    if (!Number.isFinite(value)) return this.positionMs;
    if (!this.range) return value;
    return Math.min(this.range.endMs, Math.max(this.range.startMs, value));
  }

  play() {
    if (!this.panes.length) return false;
    if (!this.playing) {
      this._anchorPositionMs = this.positionMs;
      this._anchorHostMs = this.hostNow();
      this.playing = true;
      this._startClock();
      this._updatePlayButton();
    }
    this.tick({ advance: false });
    return true;
  }

  pause() {
    if (this.playing) {
      this.positionMs = this._clampPosition(this._currentPosition());
      this._anchorPositionMs = this.positionMs;
      this._anchorHostMs = this.hostNow();
    }
    this.playing = false;
    this._stopClock();
    this._updatePlayButton();
    this.tick({ advance: false });
    return true;
  }

  toggle() {
    return this.playing ? this.pause() : this.play();
  }

  step(delta) {
    return this.setPosition(this._currentPosition() + Number(delta || 0) * 1000, { seek: true });
  }

  setPosition(ms, { seek = true } = {}) {
    const target = this._clampPosition(ms);
    this.positionMs = target;
    this._anchorPositionMs = target;
    this._anchorHostMs = this.hostNow();
    this.tick({ advance: false, seek });
    this._renderTimelineUI();
    return target;
  }

  /** One shared tick: resolve every pane, apply sync, then paint text only. */
  tick({ advance = true, seek = true } = {}) {
    if (!this.panes.length) {
      this._renderTimelineUI();
      return;
    }
    if (advance && this.playing) this.positionMs = this._currentPosition();
    this.positionMs = this._clampPosition(this.positionMs);
    this.panes.forEach((entry) => {
      const resolved = resolvePaneCamera({
        instantMs: this.positionMs,
        sources: entry.sources,
        supported: entry.supported,
        enabled: entry.enabled,
        reason: entry.reason,
        skewSeconds: entry.skewSeconds,
        offsetSeconds: entry.offsetSeconds,
        range: this.range,
      });
      const mediaLoaded = this._mediaLoaded(entry.video);
      const actualSeconds =
        mediaLoaded && Number.isFinite(Number(entry.video && entry.video.currentTime))
          ? Number(entry.video.currentTime)
          : NaN;
      const plan = planSync(resolved, {
        loadedKey: entry.loadedKey,
        actualSeconds,
        pendingSeek: entry.pendingSeek && mediaLoaded,
      });
      entry.status = resolved.status;
      if (seek) {
        if (plan.action === "swap") {
          this._swapPane(entry, resolved.source, plan.mediaSeconds);
        } else if (plan.action === "seek") {
          this._applySeek(entry, plan.mediaSeconds);
        }
      }
      if (plan.mediaSeconds !== null && plan.mediaSeconds !== undefined) {
        this._mirrorMediaSeconds(entry, plan.mediaSeconds);
      }
      this._applyPaneState(entry, resolved);
    });
    this._renderTimelineUI();
  }

  _mediaLoaded(video) {
    if (!video) return false;
    if (Number(video.readyState) >= 1) return true;
    const duration = Number(video.duration);
    return Number.isFinite(duration) && duration > 0;
  }

  _swapPane(entry, source, mediaSeconds) {
    if (!source) return;
    entry.loadedKey = source.key;
    entry.pendingSeek = true;
    const video = entry.video;
    if (!video) return;
    try {
      video.src = resolveUrl(source.mediaUri);
    } catch (_error) {
      video.src = source.mediaUri;
    }
    if (entry.controller && typeof entry.controller.bindRecorded === "function") {
      entry.controller.bindRecorded({ durationSeconds: source.durationSeconds });
    }
    if (typeof video.load === "function") {
      try {
        video.load();
      } catch (_error) {
        // A refused load degrades to the pane's own state, never a rejection.
      }
    }
    this._applySeek(entry, mediaSeconds);
    if (!this._mediaLoaded(video)) entry.pendingSeek = false;
    this._setPlayback(entry);
  }

  _mirrorMediaSeconds(entry, mediaSeconds) {
    const seconds = Number(mediaSeconds);
    if (!Number.isFinite(seconds)) return;
    entry.mediaSeconds = seconds;
    if (entry.element) entry.element.dataset.mediaSeconds = roundedSeconds(seconds);
  }

  _applySeek(entry, mediaSeconds) {
    const seconds = Number(mediaSeconds);
    if (!Number.isFinite(seconds)) return null;
    this._mirrorMediaSeconds(entry, seconds);
    const video = entry.video;
    if (!video) return null;
    const duration = Number(video.duration);
    const target =
      Number.isFinite(duration) && duration > 0
        ? Math.min(duration, Math.max(0, seconds))
        : Math.max(0, seconds);
    try {
      video.currentTime = target;
    } catch (_error) {
      // Some codecs refuse seeks; the pane keeps its mirrored target.
    }
    return target;
  }

  _setPlayback(entry) {
    const controller = entry.controller;
    if (!controller) return;
    if (this.playing && entry.status === "playing") {
      if (!entry.video || entry.video.paused) controller.play();
    } else {
      controller.pause();
    }
  }

  _applyPaneState(entry, resolved) {
    const status = resolved.status;
    const instantMs = Number.isFinite(Number(resolved.effectiveMs))
      ? Number(resolved.effectiveMs)
      : this.positionMs;
    const label = statusLabel(status, { instantMs: this.positionMs });
    entry.element.dataset.state = status;
    entry.element.setAttribute("aria-label", `${entry.name} · ${label}`);
    if (entry.headerStatusEl) entry.headerStatusEl.textContent = label;
    if (entry.statusEl) {
      entry.statusEl.textContent = status === "playing" ? "" : label;
      entry.statusEl.hidden = status === "playing";
    }
    if (entry.clockEl) entry.clockEl.textContent = formatClockTime(new Date(instantMs));
    if (entry.offsetEl) {
      entry.offsetEl.textContent = `offset ${signedSeconds(
        entry.offsetSeconds,
      )} · skew ${signedSeconds(entry.skewSeconds)}`;
    }
    if (entry.video) {
      entry.video.muted = this.audioCameraId !== entry.cameraId;
      entry.element.dataset.audio = entry.video.muted ? "off" : "on";
    }
    if (entry.laneStatusEl) entry.laneStatusEl.textContent = label;
    this._setPlayback(entry);
  }

  // -- scrubber / layout ----------------------------------------------------

  _viewportWidth() {
    if (typeof globalThis !== "undefined" && globalThis.window) {
      const width = Number(globalThis.window.innerWidth);
      if (Number.isFinite(width) && width > 0) return width;
    }
    return this.viewportWidth;
  }

  _renderTimelineUI() {
    if (this.clockEl) {
      this.clockEl.textContent = formatClockTime(new Date(this.positionMs));
    }
    const range = this.range;
    const span = range ? range.endMs - range.startMs : 0;
    const fraction =
      span > 0 ? Math.min(1, Math.max(0, (this.positionMs - range.startMs) / span)) : 0;
    if (this.scrubEl) {
      this.scrubEl.setAttribute("aria-valuemin", "0");
      this.scrubEl.setAttribute("aria-valuemax", "1000");
      this.scrubEl.setAttribute("aria-valuenow", String(Math.round(fraction * 1000)));
      this.scrubEl.setAttribute(
        "aria-valuetext",
        formatClockTime(new Date(this.positionMs)),
      );
    }
    if (this.playheadEl && this.playheadEl.style && typeof this.playheadEl.style.setProperty === "function") {
      this.playheadEl.style.setProperty("--sync-playhead", `${(fraction * 100).toFixed(3)}%`);
    }
  }

  _handleScrubKey(event) {
    if (!event || event.defaultPrevented) return;
    switch (event.key) {
      case "ArrowLeft":
        event.preventDefault();
        this.step(-SEEK_KEY_STEP_SECONDS);
        break;
      case "ArrowRight":
        event.preventDefault();
        this.step(SEEK_KEY_STEP_SECONDS);
        break;
      case "PageUp":
        event.preventDefault();
        this.step(-SYNC_PAGE_STEP_SECONDS);
        break;
      case "PageDown":
        event.preventDefault();
        this.step(SYNC_PAGE_STEP_SECONDS);
        break;
      case "Home":
        event.preventDefault();
        this.setPosition(this.range ? this.range.startMs : 0, { seek: true });
        break;
      case "End":
        event.preventDefault();
        this.setPosition(this.range ? this.range.endMs : 0, { seek: true });
        break;
      default:
        break;
    }
  }

  _handleScrubClick(event) {
    if (!event || !this.range) return;
    const span = this.range.endMs - this.range.startMs;
    if (span <= 0) return;
    let fraction = NaN;
    let rect = null;
    if (this.scrubEl && typeof this.scrubEl.getBoundingClientRect === "function") {
      rect = this.scrubEl.getBoundingClientRect();
    }
    if (rect && rect.width > 0 && Number.isFinite(Number(event.clientX))) {
      fraction = (Number(event.clientX) - rect.left) / rect.width;
    } else if (rect && rect.width > 0 && Number.isFinite(Number(event.offsetX))) {
      fraction = Number(event.offsetX) / rect.width;
    }
    if (!Number.isFinite(fraction)) return;
    const clamped = Math.min(1, Math.max(0, fraction));
    this.setPosition(this.range.startMs + clamped * span, { seek: true });
  }

  _handleTabKey(event, index) {
    if (!event || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
    if (typeof event.preventDefault === "function") event.preventDefault();
    const total = this.panes.length;
    if (!total) return;
    const delta = event.key === "ArrowRight" ? 1 : -1;
    const next = (index + delta + total) % total;
    this.setActivePane(next);
    if (this.tabsEl && typeof this.tabsEl.querySelectorAll === "function") {
      const tabs = this.tabsEl.querySelectorAll(".multi-camera-tab");
      if (tabs[next] && typeof tabs[next].focus === "function") tabs[next].focus();
    }
  }

  setActivePane(index) {
    const info = reviewLayout({
      count: this.panes.length,
      viewportWidth: this._viewportWidth(),
      activeIndex: index,
    });
    this.layout = info.layout;
    this.activeIndex = info.activeIndex;
    this._applyLayout();
    return this.activeIndex;
  }

  setLayout(viewportWidth) {
    this.viewportWidth = Number.isFinite(Number(viewportWidth))
      ? Number(viewportWidth)
      : this._viewportWidth();
    const info = reviewLayout({
      count: this.panes.length,
      viewportWidth: this.viewportWidth,
      activeIndex: this.activeIndex,
    });
    this.layout = info.layout;
    this.activeIndex = info.activeIndex;
    this._applyLayout();
    return info;
  }

  _applyLayout() {
    if (this.panesEl) {
      this.panesEl.dataset.layout = this.layout;
      this.panesEl.dataset.count = String(this.panes.length);
    }
    this.panes.forEach((entry, index) => {
      if (!entry.element || !entry.element.classList) return;
      if (typeof entry.element.classList.toggle === "function") {
        entry.element.classList.toggle("is-active", index === this.activeIndex);
      }
    });
    if (this.tabsEl && typeof this.tabsEl.querySelectorAll === "function") {
      const tabs = this.tabsEl.querySelectorAll(".multi-camera-tab");
      tabs.forEach((tab, index) => {
        const selected = index === this.activeIndex;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
      });
    }
  }

  // -- audio / offsets ------------------------------------------------------

  setAudioCamera(cameraId) {
    const next =
      cameraId && this.panes.some((entry) => entry.cameraId === cameraId) ? cameraId : null;
    this.audioCameraId = next;
    this.panes.forEach((entry) => {
      if (entry.video) entry.video.muted = next !== entry.cameraId;
      entry.element.dataset.audio = next === entry.cameraId ? "on" : "off";
    });
    if (this.audioSelect) this.audioSelect.value = next || "";
    return next;
  }

  offsetFor(cameraId) {
    if (!this.storage || typeof this.storage.getItem !== "function") return 0;
    try {
      const raw = this.storage.getItem(`lookout_multicam_offset_${cameraId}`);
      const value = Number(raw);
      return Number.isFinite(value) ? value : 0;
    } catch (_error) {
      return 0;
    }
  }

  _storeOffset(cameraId, seconds) {
    if (!this.storage || typeof this.storage.setItem !== "function") return;
    try {
      this.storage.setItem(`lookout_multicam_offset_${cameraId}`, String(seconds));
    } catch (_error) {
      // Private modes can throw; the offset stays session-memory only.
    }
  }

  nudgeOffset(cameraId, delta) {
    const entry = this.panes.find((row) => row.cameraId === cameraId);
    if (!entry) return 0;
    const next = Number(entry.offsetSeconds || 0) + Number(delta || 0);
    entry.offsetSeconds = next;
    this._storeOffset(cameraId, next);
    entry.pendingSeek = false;
    this.tick({ advance: false, seek: true });
    return next;
  }

  // -- lifecycle ------------------------------------------------------------

  _updatePlayButton() {
    if (!this.playButton) return;
    this.playButton.setAttribute(
      "aria-label",
      this.playing ? "Pause synchronized review" : "Play synchronized review",
    );
    this.playButton.textContent = this.playing ? "⏸" : "▶";
  }

  _teardownPanes() {
    this.panes.forEach((entry) => {
      try {
        if (entry.controller && typeof entry.controller.pause === "function") entry.controller.pause();
      } catch (_error) {
        // Teardown is best effort.
      }
      try {
        if (entry.controller && typeof entry.controller.destroy === "function") {
          entry.controller.destroy();
        }
      } catch (_error) {
        // Teardown is best effort.
      }
    });
    this.panes = [];
    if (this.panesEl) this.panesEl.innerHTML = "";
    if (this.tabsEl) this.tabsEl.innerHTML = "";
    if (this.lanesEl) this.lanesEl.innerHTML = "";
  }

  /** Pause every pane, clear sources, mute, and return to setup. */
  close() {
    this._stopClock();
    this.playing = false;
    this.audioCameraId = null;
    this.panes.forEach((entry) => {
      try {
        if (entry.controller && typeof entry.controller.pause === "function") entry.controller.pause();
      } catch (_error) {
        // Best effort.
      }
      if (entry.video) {
        entry.video.muted = true;
        try {
          if (typeof entry.video.removeAttribute === "function") {
            entry.video.removeAttribute("src");
          } else {
            entry.video.src = "";
          }
          if (typeof entry.video.load === "function") entry.video.load();
        } catch (_error) {
          // Best effort.
        }
      }
      entry.loadedKey = null;
      entry.pendingSeek = false;
    });
    if (this.audioSelect) this.audioSelect.value = "";
    this._showSetup();
    this._updatePlayButton();
    if (this.onClose) {
      try {
        this.onClose();
      } catch (_error) {
        // A closing callback cannot fail the teardown.
      }
    }
    return true;
  }

  destroy() {
    this.close();
    this._stopClock();
    this._teardownPanes();
    this.selectedIds = [];
  }
}
