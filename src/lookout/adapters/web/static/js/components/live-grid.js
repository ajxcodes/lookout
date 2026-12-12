/**
 * Multi-camera Live Grid View component with density selector and lifecycle governance.
 */
import { infer_camera_icon } from "./switcher.js";
import { resolveUrl } from "../utils/url.js";
import { apiFetch } from "../utils/api.js";
import { buildCameraManagementControls } from "./camera-management.js";
import {
  LIVE_MAX_ATTEMPTS,
  LIVE_MEDIA_READY_TIMEOUT_MS,
  LIVE_RECONNECT_GRACE_MS,
  LIVE_STABLE_RESET_MS,
  liveUnavailableControlTitle,
  liveUnavailableMessage,
  retryDelayForAttempt,
  SNAPSHOT_FALLBACK_POLL_MS,
} from "../utils/live-health.js";
import {
  LiveTileStateMachine,
  streamStateForTileState,
  surfacesForState,
  TileState,
  tileStateBadge,
} from "../utils/live-tile-state.js";
import {
  formatClockTime,
  formatClockTitle,
  formatLocalClockTitle,
} from "../utils/timezone.js";
import { resolveEmptyState } from "./empty-state.js";
import {
  computeGridFit,
  GRID_DENSITY_COLUMNS,
  GRID_GAP,
  GRID_MIN_STAGE_HEIGHT,
  GRID_MIN_STAGE_WIDTH,
  GRID_MOBILE_BREAKPOINT,
  GRID_TILE_CHROME_HEIGHT,
} from "../utils/grid-fit.js";

function resolveWsUrl(path) {
  if (!path) return path;
  if (path.startsWith("ws://") || path.startsWith("wss://")) {
    return path;
  }
  const resolved = resolveUrl(path);
  const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  if (resolved.startsWith("http://")) {
    return "ws://" + resolved.slice("http://".length);
  }
  if (resolved.startsWith("https://")) {
    return "wss://" + resolved.slice("https://".length);
  }
  const host = window.location.host;
  const clean = resolved.startsWith("/") ? resolved : "/" + resolved;
  return `${wsProto}//${host}${clean}`;
}

/**
 * Node timers keep a process alive; browser timers are numeric and ignore
 * unref(). The headless DOM harnesses rely on this so a rendered tile cannot
 * hold node open.
 */
function unrefTimer(timer) {
  if (timer && typeof timer.unref === "function") timer.unref();
  return timer;
}

// camera-gear-btn moved to focus view per AC20
export class LiveGrid {
  constructor({
    container,
    densitySelector,
    onFocusCamera,
    onRemoveCamera,
    onReauthenticateCamera,
    cameraManagementLabels,
    onLiveStateChange,
    captureController = null,
  }) {
    this.container = container;
    this.densitySelector = densitySelector;
    this.onFocusCamera = onFocusCamera;
    // One shared controller drives Grid and Focus capture; the tile menu only
    // renders its in-flight state and never fires a capture directly.
    this.captureController = captureController;
    // AC10: management bar callbacks are injected by the app so the controls
    // are built directly into each rendered tile (no fragile post-hoc selector).
    this.onRemoveCamera = onRemoveCamera;
    this.onReauthenticateCamera = onReauthenticateCamera;
    this.cameraManagementLabels = cameraManagementLabels;
    // Notified when a tile gains or loses playable media so the header's
    // global pause button can disable itself when no tile can be paused.
    this.onLiveStateChange = onLiveStateChange || null;
    this.cameras = [];
    this.camerasLoaded = false;
    this.loadError = null;
    this._onRetry = null;
    // Close PTZ <details> when clicking outside (critique suggestion).
    if (!LiveGrid._ptzOutsideBound) {
      LiveGrid._ptzOutsideBound = true;
      document.addEventListener("click", (e) => {
        document.querySelectorAll(".tile-controls").forEach((wrapper) => {
          const menu = wrapper.querySelector(".tile-menu");
          if (menu && !menu.contains(e.target)) {
            menu.hidden = true;
            const button = wrapper.querySelector(".tile-menu-btn");
            if (button) button.setAttribute("aria-expanded", "false");
          }
        });
      });
      document.addEventListener("keydown", (e) => {
        if (e.key !== "Escape") return;
        document.querySelectorAll(".tile-controls").forEach((wrapper) => {
          const menu = wrapper.querySelector(".tile-menu");
          if (menu) menu.hidden = true;
          const button = wrapper.querySelector(".tile-menu-btn");
          if (button) button.setAttribute("aria-expanded", "false");
        });
      });
    }
    try {
      this.density = localStorage?.getItem("lookout_grid_density") || "auto";
    } catch (_) {
      this.density = "auto";
    }
    try {
      const stored = localStorage?.getItem("lookout_grid_selected_cameras");
      this.selectedCameraIds = stored ? JSON.parse(stored) : null;
    } catch (_) {
      this.selectedCameraIds = null;
    }
    // Container-fit state. The observer measures the grid SECTION, not the
    // viewport, and geometry is applied through CSS variables so streams and
    // tile state survive a resize. The guards are load-bearing: the headless
    // state-machine shim constructs LiveGrid with a parentless container, no
    // ResizeObserver and a plain-object style. Fitting is resolved lazily so a
    // LiveGrid constructed before its container is attached can still enable
    // fitting once it lands in the document.
    this._gridFitKey = null;
    this._gridFitFrame = null;
    this._gridResizeObserver = null;
    this._fitEnabled = false;
    this._ensureGridFit();
    this.streamPlayers = new Map(); // cameraId -> record (state machine owns the surfaces)
    this.intersectionObserver = null;
    this.isTabVisible = !document.hidden;
    // Session-only playback state. Effective paused = globalPaused
    //   ? !resumedSet.has(id)
    //   : explicitlyPausedSet.has(id).
    // A global toggle clears both override sets; a per-tile resume while
    // globally paused exempts only that camera. No persistence, no renegotiation.
    this.globalPaused = false;
    this.explicitlyPausedSet = new Set();
    this.resumedSet = new Set();
    // Tiles start muted; the map records only user changes (memory only).
    this.cameraMutedState = new Map();

    this.initLifecycle();
  }

  initLifecycle() {
    // Visibility state tab freeze
    document.addEventListener("visibilitychange", () => {
      this.isTabVisible = !document.hidden;
      if (!this.isTabVisible) {
        this.freezeAllStreams();
      } else {
        this.resumeVisibleStreams();
      }
    });

    // Viewport culling via IntersectionObserver
    if ("IntersectionObserver" in window) {
      this.intersectionObserver = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            const cameraId = entry.target.dataset.cameraId;
            if (!cameraId) return;
            if (entry.isIntersecting) {
              this.resumeCameraStream(cameraId);
            } else {
              this.pauseCameraStream(cameraId);
            }
          });
        },
        { threshold: 0.1 }
      );
    }

    if (this.densitySelector) {
      this.densitySelector.value = this.density;
      this.densitySelector.addEventListener("change", (e) => {
        this.setDensity(e.target.value);
      });
    }
  }

  setDensity(density) {
    this.density = density;
    try {
      localStorage?.setItem("lookout_grid_density", density);
    } catch (_) {}
    if (this.container) {
      this.container.className = `live-grid-container density-${density}`;
    }
    this._scheduleGridFit();
  }

  /** Does this DOM support the section observer and variable writes? */
  _canFit() {
    return Boolean(
      this.container &&
      this.container.parentElement &&
      typeof ResizeObserver !== "undefined" &&
      this.container.style &&
      typeof this.container.style.setProperty === "function"
    );
  }

  /** Resolve fitting lazily so construction before attach cannot disable it. */
  _ensureGridFit() {
    if (this._fitEnabled) return true;
    if (!this._canFit()) return false;
    this._fitEnabled = true;
    this._gridResizeObserver = new ResizeObserver(() => this._scheduleGridFit());
    this._gridResizeObserver.observe(this.container.parentElement);
    return true;
  }

  /**
   * Coalesce fit work to one geometry write per frame. The observer and the
   * render/density paths all funnel through here.
   */
  _scheduleGridFit() {
    if (!this._ensureGridFit()) return;
    if (this._gridFitFrame !== null) return;
    if (typeof requestAnimationFrame !== "function") {
      this._applyGridGeometry();
      return;
    }
    this._gridFitFrame = requestAnimationFrame(() => {
      this._gridFitFrame = null;
      this._applyGridGeometry();
    });
  }

  /** Measure the section box, the tile count, the gap and the tile chrome. */
  _measureGrid() {
    const section = this.container.parentElement;
    if (!section) return null;
    const width = Math.floor(section.clientWidth || 0);
    const height = Math.floor(section.clientHeight || 0);
    const count = this.container.querySelectorAll(".camera-grid-tile").length;
    const containerStyle =
      typeof getComputedStyle === "function" ? getComputedStyle(this.container) : null;
    const gap = (containerStyle && parseFloat(containerStyle.columnGap)) || GRID_GAP;
    let chromeHeight = GRID_TILE_CHROME_HEIGHT;
    const tile = this.container.querySelector(".camera-grid-tile");
    if (tile) {
      const measure = (selector) => {
        const el = tile.querySelector(selector);
        return el && typeof el.getBoundingClientRect === "function"
          ? el.getBoundingClientRect().height
          : 0;
      };
      const sum =
        measure(".tile-header") +
        measure(".tile-controls") +
        measure(".camera-management-controls") +
        2;
      if (sum > 0) chromeHeight = Math.round(sum);
    }
    return { width, height, count, gap, chromeHeight };
  }

  /**
   * Turn the section box into grid variables. Never rebuilds tiles and never
   * writes inline height/grid-template so the mobile media query can win.
   */
  _applyGridGeometry() {
    if (!this._ensureGridFit()) return;
    const measured = this._measureGrid();
    if (!measured) return;
    const { width, height, count, gap, chromeHeight } = measured;
    if (width <= 0) return;
    if (count <= 0) {
      this.container.dataset.gridFit = "empty";
      this.container.style.removeProperty("--grid-cols");
      this.container.style.removeProperty("--grid-rows");
      this.container.style.removeProperty("--grid-tile-chrome");
      this._gridFitKey = null;
      return;
    }

    const locked = GRID_DENSITY_COLUMNS[this.density] ?? null;
    const belowMobile = window.innerWidth < GRID_MOBILE_BREAKPOINT;

    // Below the mobile breakpoint Auto-Fit is exactly one 16:9 column; the
    // stylesheet owns that layout, so drop the custom properties.
    if (belowMobile && locked === null) {
      this.container.dataset.gridFit = "single";
      this.container.style.removeProperty("--grid-cols");
      this.container.style.removeProperty("--grid-rows");
      this.container.style.removeProperty("--grid-tile-chrome");
      this._gridFitKey = null;
      return;
    }

    // An explicit density is the user's choice at every viewport width. Below
    // the mobile breakpoint the section is content-sized (the page stacks), so
    // there is no definite height to fill; honour the chosen columns and fall
    // back to the documented 158px scrolling rows instead of a zero-height
    // stage. At 960px and above the normal fit policy applies.
    if (!belowMobile && height <= 0) return;
    const fit = computeGridFit({
      width,
      height,
      count,
      gap,
      chromeHeight,
      lockedColumns: locked,
      forceScroll: belowMobile && locked !== null,
    });
    const key = `${fit.columns}x${fit.rows}:${fit.fitted}:${width}x${height}:${chromeHeight}:${
      locked ?? "auto"
    }`;
    if (key === this._gridFitKey) return;
    this._gridFitKey = key;
    this.container.style.setProperty("--grid-cols", String(fit.columns));
    this.container.style.setProperty("--grid-rows", String(fit.rows));
    this.container.style.setProperty("--grid-tile-chrome", `${chromeHeight}px`);
    this.container.dataset.gridFit = fit.fitted ? "fit" : "scroll";
    this._scheduleGridVerify(key);
  }

  /**
   * Correct the one error the pre-switch estimate cannot see: a narrower
   * column count can wrap the tile header and grow the chrome. Measure the
   * real stages one frame later and fall back to scrolling if they miss the
   * floor.
   */
  _scheduleGridVerify(key) {
    const verify = () => {
      if (key !== this._gridFitKey) return;
      const stages = this.container.querySelectorAll(".tile-stage");
      if (!stages || stages.length === 0) return;
      let minWidth = Infinity;
      let minHeight = Infinity;
      stages.forEach((stage) => {
        const rect = stage.getBoundingClientRect();
        minWidth = Math.min(minWidth, rect.width);
        minHeight = Math.min(minHeight, rect.height);
      });
      if (minWidth < GRID_MIN_STAGE_WIDTH - 1 || minHeight < GRID_MIN_STAGE_HEIGHT - 1) {
        this.container.dataset.gridFit = "scroll";
        this._gridFitKey = key;
      }
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(verify);
    else verify();
  }

  setSelectedCameras(cameraIds) {
    this.selectedCameraIds = cameraIds;
    try {
      localStorage?.setItem("lookout_grid_selected_cameras", JSON.stringify(cameraIds));
    } catch (_) {}
    this.render();
  }

  setCameras(cameras) {
    // Keep the full list so the empty state can explain a disabled or empty
    // catalog; disabled cameras are skipped when the tiles are rendered.
    this.cameras = Array.isArray(cameras) ? cameras : [];
    this.camerasLoaded = true;
    this.render();
  }

  /** Render a load failure instead of the empty/disabled-camera message. */
  setLoadError(message) {
    this.loadError = message || null;
    this.render();
  }

  setOnRetry(fn) {
    this._onRetry = typeof fn === "function" ? fn : null;
  }

  _renderLoadError() {
    const wrapper = document.createElement("div");
    wrapper.className = "grid-load-error";
    wrapper.setAttribute("role", "alert");
    const text = document.createElement("span");
    text.className = "grid-load-error-text";
    text.textContent = this.loadError || "Couldn't load cameras.";
    wrapper.appendChild(text);
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn btn-sm list-error-retry";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => {
      if (this._onRetry) this._onRetry();
    });
    wrapper.appendChild(retry);
    this.container.appendChild(wrapper);
  }

  render() {
    if (!this.container) return;
    this.cleanup();
    this.container.innerHTML = "";
    this.container.className = `live-grid-container density-${this.density}`;
    if (this.captureController) {
      this._captureUnsubscribe = this.captureController.subscribe((cameraId) =>
        this._syncCaptureControls(cameraId)
      );
    }

    const enabledCameras = this.cameras.filter((c) => c.enabled !== false);
    const visibleCameras =
      this.selectedCameraIds !== null
        ? enabledCameras.filter((c) => this.selectedCameraIds.includes(c.id))
        : enabledCameras;

    if (this.loadError) {
      this._renderLoadError();
      if (visibleCameras.length === 0) {
        this.container.dataset.gridFit = "empty";
        if (this._fitEnabled) {
          this.container.style.removeProperty("--grid-cols");
          this.container.style.removeProperty("--grid-rows");
          this.container.style.removeProperty("--grid-tile-chrome");
        }
        this._gridFitKey = null;
        return;
      }
    }

    if (visibleCameras.length === 0) {
      const selectedCameraCount =
        this.selectedCameraIds !== null ? visibleCameras.length : enabledCameras.length;
      const resolved = resolveEmptyState({
        surface: "grid",
        camerasLoaded: this.camerasLoaded,
        cameraCount: this.cameras.length,
        enabledCameraCount: enabledCameras.length,
        selectedCameraCount,
      });
      const emptyDiv = document.createElement("div");
      emptyDiv.className = "text-muted grid-empty-message";
      emptyDiv.textContent =
        resolved && resolved.message
          ? resolved.message
          : "No cameras selected — choose a camera in the Cameras menu to see events";
      this.container.appendChild(emptyDiv);
      this.container.dataset.gridFit = "empty";
      if (this._fitEnabled) {
        this.container.style.removeProperty("--grid-cols");
        this.container.style.removeProperty("--grid-rows");
        this.container.style.removeProperty("--grid-tile-chrome");
      }
      this._gridFitKey = null;
      return;
    }

    visibleCameras.forEach((cam) => {
      const tile = document.createElement("div");
      tile.className = "camera-grid-tile";
      tile.dataset.cameraId = cam.id;
      tile.tabIndex = 0;
      tile.setAttribute("aria-label", `${cam.name || cam.id} live tile (Enter to open, Space to pause or resume)`);

      const icon = cam.icon || infer_camera_icon(cam.name || cam.location);
      const provider = (cam.provider_badge || (cam.camera_type === "ring" ? "ring" : (cam.camera_type === "wyze" ? "wyze" : "generic"))).toLowerCase();
      const streamMode = cam.stream_mode || (provider === "ring" ? "on_demand" : "live_rtc");

      // Header built with DOM APIs: camera names are no longer injected as
      // HTML, and the status badge can be driven by the state machine.
      const header = document.createElement("div");
      header.className = "tile-header";

      const title = document.createElement("div");
      title.className = "tile-title";
      const iconEl = document.createElement("span");
      iconEl.className = "cam-icon";
      iconEl.title = "Camera icon (decorative)";
      iconEl.setAttribute("aria-hidden", "true");
      iconEl.textContent = icon;
      const nameEl = document.createElement("span");
      nameEl.className = "cam-name";
      nameEl.textContent = cam.name || cam.id;
      title.appendChild(iconEl);
      title.appendChild(nameEl);
      header.appendChild(title);

      const badges = document.createElement("div");
      badges.className = "tile-badges";
      const providerBadge = document.createElement("span");
      providerBadge.className = `badge-provider ${provider}`;
      providerBadge.title = "Provider badge";
      providerBadge.textContent = provider.charAt(0).toUpperCase() + provider.slice(1);
      badges.appendChild(providerBadge);

      // Mode metadata only: never a live-status claim.
      const modeBadge = document.createElement("span");
      modeBadge.className = `badge-stream ${streamMode}`;
      modeBadge.title = "Stream mode";
      modeBadge.textContent = streamMode === "live_rtc" ? "RTC" : "On-demand";
      badges.appendChild(modeBadge);

      const statusBadge = document.createElement("span");
      statusBadge.className = "badge-status";
      statusBadge.textContent = tileStateBadge(TileState.CONNECTING);
      badges.appendChild(statusBadge);

      header.appendChild(badges);
      tile.appendChild(header);

      const stage = document.createElement("div");
      stage.className = "tile-stage";

      const snapUrl = resolveUrl(`/api/cameras/${encodeURIComponent(cam.id)}/snapshot?t=${Date.now()}`);

      const video = document.createElement("video");
      video.className = "tile-video";
      video.autoplay = true;
      video.playsInline = true;
      video.muted = this.isMuted(cam.id);
      video.poster = snapUrl;
      stage.appendChild(video);

      const overlay = document.createElement("div");
      overlay.className = "tile-overlay";
      overlay.style.backgroundImage = `url("${snapUrl}")`;

      // Every tile owns a retry control; the state machine decides visibility
      // and label. On-demand tiles use it to start, failed tiles to recover.
      const liveBtn = document.createElement("button");
      liveBtn.className = "tile-live-btn";
      liveBtn.textContent = "▶ Start Live";
      liveBtn.type = "button";
      liveBtn.hidden = true;
      liveBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const clickRecord = this.streamPlayers.get(cam.id);
        if (clickRecord) clickRecord.machine.attempts = 0;
        this.startTileLiveWebRTC(cam, video, overlay, this._liveStreamSource(cam));
      });
      overlay.appendChild(liveBtn);

      const liveStatus = document.createElement("div");
      liveStatus.className = "tile-live-status";
      liveStatus.setAttribute("role", "status");
      liveStatus.hidden = true;
      overlay.appendChild(liveStatus);

      const clockBadge = document.createElement("div");
      clockBadge.className = "live-duration-badge tile-clock-badge";
      clockBadge.hidden = true;
      const clockSpan = document.createElement("span");
      clockSpan.className = "duration-timer";
      clockBadge.innerHTML = `<span class="live-indicator-dot" title="Live indicator dot" aria-hidden="true">🔴</span> `;
      clockBadge.appendChild(clockSpan);
      stage.appendChild(clockBadge);

      stage.appendChild(overlay);

      // Per-tile playback controls. Visible on hover/tap/focus (CSS handles
      // hover/focus); a tap on the video surface toggles them. The buttons
      // act on their own stream and never hide the overlay.
      const streamControls = document.createElement("div");
      streamControls.className = "tile-stream-controls";
      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "tile-stream-btn tile-play-btn";
      playBtn.textContent = "⏸";
      playBtn.setAttribute("aria-label", "Pause stream");
      playBtn.title = "Pause stream";
      playBtn.setAttribute("aria-pressed", "false");
      const muteBtn = document.createElement("button");
      muteBtn.type = "button";
      muteBtn.className = "tile-stream-btn tile-mute-btn";
      muteBtn.textContent = "🔇";
      muteBtn.setAttribute("aria-label", "Mute stream");
      muteBtn.title = "Mute stream";
      muteBtn.setAttribute("aria-pressed", "true");
      streamControls.appendChild(playBtn);
      streamControls.appendChild(muteBtn);
      playBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this.setPaused(cam.id, !this.isPaused(cam.id));
        this._revealTileControls(cam.id, false);
        this._syncTileControls(cam.id);
      });
      muteBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this.setMuted(cam.id, !this.isMuted(cam.id));
        this._revealTileControls(cam.id, false);
      });
      stage.addEventListener("click", (e) => {
        if (e.target.closest(".tile-stream-controls, .tile-live-btn")) return;
        e.stopPropagation();
        const record = this.streamPlayers.get(cam.id);
        if (record && record.controlsVisible) {
          record.controlsVisible = false;
          if (record.controlsHideTimer) {
            clearTimeout(record.controlsHideTimer);
            record.controlsHideTimer = null;
          }
          streamControls.classList.remove("controls-visible");
        } else {
          this._revealTileControls(cam.id, true);
        }
      });
      stage.appendChild(streamControls);

      // Shared manual-capture + PTZ menu. The wrapper class and its CSS
      // contract stay; the old always-visible emoji strip is replaced.
      const controls = document.createElement("div");
      controls.className = "tile-controls";

      const menuBtn = document.createElement("button");
      menuBtn.type = "button";
      menuBtn.className = "tile-menu-btn";
      menuBtn.textContent = "⋯";
      menuBtn.setAttribute("aria-haspopup", "menu");
      menuBtn.setAttribute("aria-expanded", "false");
      menuBtn.setAttribute(
        "aria-label",
        `Capture and control actions for ${cam.name || cam.id}`
      );
      menuBtn.title = "Camera actions";

      const menu = document.createElement("div");
      menu.className = "tile-menu";
      menu.setAttribute("role", "menu");
      menu.hidden = true;

      const closeMenu = () => {
        menu.hidden = true;
        menuBtn.setAttribute("aria-expanded", "false");
      };
      // Tiles can be short (4-column density on a small screen). Clamp the
      // menu's scrollable height to the space below its anchor so the whole
      // menu box stays inside the tile instead of being clipped by
      // `.camera-grid-tile { overflow: hidden }`. On phones the menu opens over
      // the stage, so the stage bottom (minus an 8px safe gutter) is the limit.
      const fitMenuWithinTile = () => {
        const tileRect = tile.getBoundingClientRect();
        const menuRect = menu.getBoundingClientRect();
        const phone =
          typeof window.matchMedia === "function" &&
          window.matchMedia("(max-width: 480px)").matches;
        const stageRect =
          phone && stage && typeof stage.getBoundingClientRect === "function"
            ? stage.getBoundingClientRect()
            : null;
        if (!stageRect) {
          const available = Math.floor(tileRect.bottom - menuRect.top) - 1;
          menu.style.setProperty(
            "--tile-menu-max-height",
            `${Math.max(available, 0)}px`
          );
          return;
        }
        const stageLimit = Math.floor(stageRect.bottom - menuRect.top - 8);
        // Pause/mute own the bottom edge of the stage; stop the scrolling menu
        // just above them so the two overlays can never intersect.
        const controlsRect =
          streamControls && typeof streamControls.getBoundingClientRect === "function"
            ? streamControls.getBoundingClientRect()
            : null;
        const controlsLimit = controlsRect
          ? Math.floor(controlsRect.top - menuRect.top - 4)
          : stageLimit;
        const available = Math.min(stageLimit, controlsLimit);
        menu.style.setProperty(
          "--tile-menu-max-height",
          `${Math.max(available, 0)}px`
        );
      };
      const openMenu = () => {
        // Only one tile menu may be open at a time. The button's
        // stopPropagation() keeps the document outside-click handler from
        // running, so close the others explicitly before opening this one.
        document.querySelectorAll(".tile-controls").forEach((wrapper) => {
          if (wrapper === controls) return;
          const otherMenu = wrapper.querySelector(".tile-menu");
          if (otherMenu) otherMenu.hidden = true;
          const otherButton = wrapper.querySelector(".tile-menu-btn");
          if (otherButton) otherButton.setAttribute("aria-expanded", "false");
        });
        menu.hidden = false;
        menuBtn.setAttribute("aria-expanded", "true");
        fitMenuWithinTile();
        this._syncCaptureControls(cam.id);
      };
      menuBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (menu.hidden) openMenu();
        else closeMenu();
      });

      const menuItem = (label, onClick, { close = true, title = label, glyph = "" } = {}) => {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "tile-menu-item";
        item.setAttribute("role", "menuitem");
        if (glyph) {
          const glyphEl = document.createElement("span");
          glyphEl.setAttribute("aria-hidden", "true");
          glyphEl.textContent = `${glyph} `;
          item.appendChild(glyphEl);
        }
        const textEl = document.createElement("span");
        textEl.textContent = label;
        item.appendChild(textEl);
        item.title = title || label;
        item.addEventListener("click", (e) => {
          e.stopPropagation();
          if (close) closeMenu();
          onClick();
        });
        return item;
      };

      const ptzPost = (body) =>
        apiFetch(`api/cameras/${encodeURIComponent(cam.id)}/ptz`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });

      const triggerCapture = (kind) => {
        if (this.captureController) {
          this.captureController.capture(cam.id, kind, {
            duration: cam.record_duration || 10,
          });
        }
      };

      const snapshotItem = menuItem("Snapshot", () => triggerCapture("snapshot"), {
        title: "Manual snapshot",
        glyph: "📸",
      });
      const recordItem = menuItem("Record clip", () => triggerCapture("clip"), {
        title: "Record clip",
        glyph: "⏺",
      });
      menu.appendChild(snapshotItem);
      menu.appendChild(recordItem);

      if (cam.ptz_enabled) {
        const ptzPanel = document.createElement("div");
        ptzPanel.className = "tile-ptz-panel";
        const ptzActions = [
          ["◀", "Left", { action: "step", direction: "left" }, "PTZ left"],
          ["▲", "Up", { action: "step", direction: "up" }, "PTZ up"],
          ["▼", "Down", { action: "step", direction: "down" }, "PTZ down"],
          ["▶", "Right", { action: "step", direction: "right" }, "PTZ right"],
          ["➕", "Zoom in", { action: "step", direction: "zoom_in" }, "Zoom in"],
          ["➖", "Zoom out", { action: "step", direction: "zoom_out" }, "Zoom out"],
          ["⏹", "Stop", { action: "stop" }, "PTZ stop"],
        ];
        ptzActions.forEach(([glyph, label, body, title]) => {
          ptzPanel.appendChild(
            menuItem(label, () => ptzPost(body), { close: false, title, glyph })
          );
        });
        menu.appendChild(ptzPanel);
      }

      controls.appendChild(menuBtn);
      controls.appendChild(menu);
      tile.appendChild(controls);

      // Drilldown click action
      tile.addEventListener("click", () => {
        if (this.onFocusCamera) {
          this.onFocusCamera(cam);
        }
      });

      // Keyboard drilldown: Enter opens the camera when the tile itself owns
      // the event. Nested buttons keep their own Enter/Space actions.
      tile.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          if (event.target !== tile) return;
          event.preventDefault();
          if (this.onFocusCamera) {
            this.onFocusCamera(cam);
          }
        }
      });

      tile.appendChild(stage);

      // AC10: render the management bar as part of the tile so every camera
      // (any provider, any auth state) exposes "Remove camera", and
      // unauthorized native cameras show Reauthenticate / auth-required.
      tile.appendChild(
        buildCameraManagementControls(cam, {
          onRemoveCamera: this.onRemoveCamera,
          onReauthenticateCamera: this.onReauthenticateCamera,
          labels: this.cameraManagementLabels,
        })
      );

      this.container.appendChild(tile);

      if (this.intersectionObserver) {
        this.intersectionObserver.observe(tile);
      }

      // Store the player record before applying state: the applier reads the
      // record back through the map for the control/notify hooks.
      const record = {
        camera: cam,
        tile,
        video,
        overlay,
        stage,
        clockBadge,
        clockSpan,
        clockInterval: null,
        pc: null,
        ws: null,
        isLive: false,
        state: TileState.CONNECTING,
        streamMode,
        streamSrc: null,
        streamControls,
        playBtn,
        muteBtn,
        controlsVisible: false,
        controlsHideTimer: null,
        machine: null,
        liveBtn,
        liveStatus,
        statusBadge,
        liveRetryTimer: null,
        mediaReadyTimer: null,
        graceTimer: null,
        graceBaselineTime: 0,
        stableTimer: null,
        snapshotPoll: null,
        failureHandledToken: null,
        captureMenu: menu,
        captureSnapshotItem: snapshotItem,
        captureRecordItem: recordItem,
      };
      record.machine = new LiveTileStateMachine({
        apply: (state, detail) => this._applyTileState(record, state, detail),
        canGoLive: () => this._tileHasFrames(record),
        initialState:
          streamMode === "on_demand" ? TileState.SNAPSHOT_FALLBACK : TileState.CONNECTING,
        maxAttempts: LIVE_MAX_ATTEMPTS,
      });
      this.streamPlayers.set(cam.id, record);

      const initial =
        streamMode === "on_demand" ? TileState.SNAPSHOT_FALLBACK : TileState.CONNECTING;
      this._applyTileState(record, initial, { reason: "" });

      // Keep re-rendered tiles consistent with the session pause/mute state.
      this._syncTileControls(cam.id);
      this._syncCaptureControls(cam.id);
      stage.dataset.paused = String(this.isPaused(cam.id));

      // Auto-start continuous mains streams
      if (streamMode === "live_rtc" && this.isTabVisible) {
        this.startTileLiveWebRTC(cam, video, overlay, null, { automatic: true });
      }
    });

    this._applyGridGeometry();
  }

  /**
   * The only writer of a tile's surfaces, status badge, retry control, status
   * line and `isLive` flag. Invoked exclusively by the tile's state machine.
   */
  _applyTileState(record, next, detail = {}) {
    record.state = next;
    record.isLive = next === TileState.LIVE;
    const surfaces = surfacesForState(next);

    if (record.video) record.video.hidden = !surfaces.video;
    if (record.overlay) record.overlay.hidden = !surfaces.overlay;
    if (record.video && record.overlay && record.video.hidden === record.overlay.hidden) {
      // Structural invariant: this must be impossible. Self-heal to the overlay
      // via the attribute so the surface assignment above stays the single
      // `.hidden =` write in this applier (asserted by the source guard).
      record.overlay.removeAttribute("hidden");
      console.error(`Live tile ${record.camera.id} violated the surface invariant`);
    }

    record.tile.dataset.state = next;
    // One public stream state per card: `live | reconnecting | offline`.
    record.tile.dataset.streamState = streamStateForTileState(next);
    if (record.statusBadge) {
      record.statusBadge.dataset.state = next;
      record.statusBadge.textContent = tileStateBadge(next);
    }

    const retryVisible =
      next === TileState.SNAPSHOT_FALLBACK || next === TileState.UNAVAILABLE;
    // An un-started on-demand tile is not a failure. Without a reason and with
    // a fresh budget it keeps the plain "Start Live" affordance and must not
    // render the failure status line or claim `data-live-unavailable`.
    const idleStart = retryVisible && record.machine.attempts === 0 && !detail.reason;
    const statusVisible = retryVisible && !idleStart;
    if (record.liveBtn) {
      record.liveBtn.hidden = !retryVisible;
      record.liveBtn.disabled = false;
      if (retryVisible) {
        if (idleStart) {
          record.liveBtn.textContent = "▶ Start Live";
        } else {
          record.liveBtn.textContent = "↻ Retry live";
        }
        record.liveBtn.setAttribute(
          "aria-label",
          `Retry live stream for ${record.camera.name || record.camera.id}`
        );
        record.liveBtn.title = "Live unavailable — retry the live stream";
      }
    }

    const cam = record.camera;
    const reason = detail.reason || "";
    if (record.liveStatus) {
      record.liveStatus.hidden = !statusVisible;
      if (statusVisible) record.liveStatus.textContent = liveUnavailableMessage(cam, reason);
    }
    if (record.overlay) {
      record.overlay.dataset.liveUnavailable = String(statusVisible);
      if (detail.reason) record.overlay.dataset.liveFallbackReason = detail.reason;
      else delete record.overlay.dataset.liveFallbackReason;
    }

    if (next === TileState.LIVE) {
      this._stopSnapshotPolling(record);
      this._clearGrace(record);
      record.stableTimer = unrefTimer(
        setTimeout(() => {
          record.machine.attempts = 0;
          record.stableTimer = null;
        }, LIVE_STABLE_RESET_MS)
      );
    } else {
      if (record.stableTimer) {
        clearTimeout(record.stableTimer);
        record.stableTimer = null;
      }
      if (record.clockInterval) {
        clearInterval(record.clockInterval);
        record.clockInterval = null;
      }
      if (record.clockBadge) record.clockBadge.hidden = true;
      this._startSnapshotPolling(record);
    }
    this._syncTileControls(record.camera.id);
    this._notifyLiveState();
  }

  /** A tile counts as playable only when real video frames arrived. */
  _tileHasFrames(record) {
    if (!record || !record.video) return false;
    const video = record.video;
    return video.videoWidth > 0 || (video.readyState >= 2 && video.currentTime > 0);
  }

  /** A tile counts as playable only when real video frames arrived. */
  _hasPlayableMedia(cameraId) {
    const record = this.streamPlayers.get(cameraId);
    if (!record || !record.video || !record.isLive) return false;
    return record.video.videoWidth > 0 || record.video.currentTime > 0;
  }

  hasPlayableCamera() {
    for (const cameraId of this.streamPlayers.keys()) {
      if (this._hasPlayableMedia(cameraId)) return true;
    }
    return false;
  }

  _notifyLiveState() {
    if (this.onLiveStateChange) this.onLiveStateChange(this.hasPlayableCamera());
  }

  _refreshSnapshotBackground(record) {
    if (!record || !record.overlay) return;
    const snapUrl = resolveUrl(
      `/api/cameras/${encodeURIComponent(record.camera.id)}/snapshot?t=${Date.now()}`
    );
    record.overlay.style.backgroundImage = `url("${snapUrl}")`;
  }

  _startSnapshotPolling(record) {
    if (!record || !record.overlay || record.snapshotPoll) return;
    const poll = () => {
      if (!record.overlay) return;
      const nextUrl = resolveUrl(
        `/api/cameras/${encodeURIComponent(record.camera.id)}/snapshot?t=${Date.now()}`
      );
      record.overlay.style.backgroundImage = `url("${nextUrl}")`;
    };
    poll();
    record.snapshotPoll = setInterval(poll, SNAPSHOT_FALLBACK_POLL_MS);
    unrefTimer(record.snapshotPoll);
  }

  _stopSnapshotPolling(record) {
    if (!record || !record.snapshotPoll) return;
    clearInterval(record.snapshotPoll);
    record.snapshotPoll = null;
  }

  _clearGrace(record) {
    if (!record || !record.graceTimer) return;
    clearTimeout(record.graceTimer);
    record.graceTimer = null;
  }

  /**
   * A signalling close or a transient disconnect is tolerated for the grace
   * window. If real frames keep advancing the attempt stays live; a frozen
   * last frame (videoWidth>0, currentTime stalled) is not "live".
   */
  _scheduleFallback(record, token, reason) {
    if (!record || !record.machine.isCurrent(token)) return;
    if (record.graceTimer) return;
    if (!record.video) {
      this._fallbackForAttempt(record, token, reason);
      return;
    }
    record.graceBaselineTime = record.video.currentTime || 0;
    record.graceTimer = unrefTimer(
      setTimeout(() => {
        record.graceTimer = null;
        if (!record.machine.isCurrent(token)) return;
        const stillLive = record.machine.state === TileState.LIVE;
        const advanced =
          record.video && record.video.currentTime > (record.graceBaselineTime || 0);
        if (!stillLive || !advanced) this._fallbackForAttempt(record, token, reason);
      }, LIVE_RECONNECT_GRACE_MS)
    );
  }

  /**
   * Tear down the current transport/media so at most one live PC/WS exists per
   * tile and a stale attempt cannot keep decoding behind a snapshot.
   */
  _teardownAttempt(record, { keepSnapshotPoll = true } = {}) {
    if (!record) return;
    if (record.liveRetryTimer) {
      clearTimeout(record.liveRetryTimer);
      record.liveRetryTimer = null;
    }
    if (record.mediaReadyTimer) {
      clearTimeout(record.mediaReadyTimer);
      record.mediaReadyTimer = null;
    }
    this._clearGrace(record);
    if (record.stableTimer) {
      clearTimeout(record.stableTimer);
      record.stableTimer = null;
    }
    if (record.ws) {
      try {
        record.ws.close();
      } catch (_) {}
      record.ws = null;
    }
    if (record.pc) {
      try {
        record.pc.close();
      } catch (_) {}
      record.pc = null;
    }
    if (record.video) {
      const stream = record.video.srcObject;
      if (stream && typeof stream.getTracks === "function") {
        stream.getTracks().forEach((track) => {
          try {
            track.stop();
          } catch (_) {}
        });
      }
      record.video.srcObject = null;
      record.video.pause();
      if (typeof record.video.removeAttribute === "function") {
        record.video.removeAttribute("src");
      }
    }
    if (!keepSnapshotPoll) this._stopSnapshotPolling(record);
  }

  /**
   * Single failure entry point: ignore stale attempts, tear down the attempt,
   * let the machine pick snapshotFallback/unavailable, then schedule the
   * bounded retry when the budget allows one.
   */
  _fallbackForAttempt(record, token, reason) {
    if (!record || !record.machine.isCurrent(token)) return;
    if (record.failureHandledToken === token) return;
    record.failureHandledToken = token;
    const cam = record.camera;
    const video = record.video;
    const overlay = record.overlay;
    const streamSrc = record.streamSrc || null;
    const why = typeof reason === "string" && reason ? reason : "unknown";
    console.warn(`Live tile ${cam.id} fell back to snapshots: ${why}`);
    this._teardownAttempt(record);
    const outcome = record.machine.fail(token, why);
    if (outcome.ignored) return;
    if (overlay) overlay.dataset.liveFallbackReason = why;
    if (video) video.dataset.liveFallbackReason = why;
    if (record.clockInterval) {
      clearInterval(record.clockInterval);
      record.clockInterval = null;
    }
    this._refreshSnapshotBackground(record);
    if (outcome.retryDelay !== null) {
      const delay = retryDelayForAttempt(record.machine.attempts);
      if (delay !== null) {
        record.liveRetryTimer = unrefTimer(
          setTimeout(() => {
            record.liveRetryTimer = null;
            this.startTileLiveWebRTC(cam, video, overlay, streamSrc, { automatic: true });
          }, delay)
        );
      }
    }
    this._syncTileControls(cam.id);
    this._notifyLiveState();
  }

  /** Ring on-demand uses the `_live` substream; every other tile uses its id. */
  _liveStreamSource(cam) {
    if (cam.provider_badge === "ring" || cam.camera_type === "ring") {
      if (cam.live_stream_url || cam.live_source || cam.has_live_stream || cam.has_live_source) {
        return `${cam.id}_live`;
      }
    }
    return null;
  }

  _formatCurrentClock() {
    return formatClockTime(new Date());
  }

  async startTileLiveWebRTC(cam, video, overlay, streamSrc = null, { automatic = false } = {}) {
    const record = this.streamPlayers.get(cam.id);
    if (!record) return;
    const token = record.machine.beginAttempt({ automatic });
    if (token === null) return;
    record.streamSrc = streamSrc;
    record.failureHandledToken = null;
    this._teardownAttempt(record);
    record.machine.transition(TileState.CONNECTING, { reason: "" });
    if (record.clockBadge) record.clockBadge.hidden = true;

    const restoreSnapshotFallback = (reason) => this._fallbackForAttempt(record, token, reason);

    // Catch attempts that negotiate but never deliver a frame (videoWidth=0).
    record.mediaReadyTimer = unrefTimer(
      setTimeout(() => {
        if (!record.machine.isCurrent(token)) return;
        if (!this._tileHasFrames(record)) {
          restoreSnapshotFallback("no playable video within 8s");
        }
      }, LIVE_MEDIA_READY_TIMEOUT_MS)
    );

    // The snapshot overlay is the visible surface while WebRTC negotiates.
    this._refreshSnapshotBackground(record);

    const showClockIfNeeded = () => {
      const shouldShow =
        cam.timestamp_overlay !== false &&
        (cam.provider_badge === "ring" ||
          cam.camera_type === "ring" ||
          cam.timestamp_overlay === true);
      if (shouldShow && record.clockBadge && record.clockSpan && !record.clockInterval) {
        record.clockSpan.textContent = this._formatCurrentClock();
        const localTitle = formatLocalClockTitle();
        record.clockBadge.title = localTitle
          ? `${formatClockTitle(new Date())} · ${localTitle}`
          : formatClockTitle(new Date());
        record.clockBadge.hidden = false;
        record.clockInterval = setInterval(() => {
          record.clockSpan.textContent = this._formatCurrentClock();
        }, 1000);
        unrefTimer(record.clockInterval);
      }
    };

    if (video) {
      const hideOverlayWhenReady = () => {
        if (!record.machine.isCurrent(token)) return;
        if (!this._tileHasFrames(record)) return;
        this._clearGrace(record);
        if (record.mediaReadyTimer) {
          clearTimeout(record.mediaReadyTimer);
          record.mediaReadyTimer = null;
        }
        if (!record.machine.markLive(token)) return;
        this._syncTileControls(cam.id);
        this._notifyLiveState();
        showClockIfNeeded();
      };
      video.onplaying = hideOverlayWhenReady;
      video.onloadeddata = hideOverlayWhenReady;
      video.ontimeupdate = () => {
        if (video && video.currentTime > 0) {
          hideOverlayWhenReady();
        }
      };
      video.onerror = () => restoreSnapshotFallback("video.onerror");
    }

    try {
      const pc = new RTCPeerConnection({
        iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
      });
      record.pc = pc;

      pc.ontrack = (event) => {
        if (!record.machine.isCurrent(token)) return;
        if (!video) return;
        if (event.streams && event.streams[0]) {
          video.srcObject = event.streams[0];
        } else {
          if (!video.srcObject) video.srcObject = new MediaStream();
          video.srcObject.addTrack(event.track);
        }
        video.muted = this.isMuted(cam.id);
        if (!this.isPaused(cam.id)) {
          video.play().catch(() => {});
        }
      };

      pc.onconnectionstatechange = () => {
        if (!record.machine.isCurrent(token)) return;
        if (pc.connectionState === "connected") {
          this._clearGrace(record);
        } else if (pc.connectionState === "disconnected") {
          this._scheduleFallback(record, token, "pc disconnected");
        } else if (pc.connectionState === "failed") {
          restoreSnapshotFallback("pc failed");
        }
      };

      const videoTransceiver = pc.addTransceiver("video", { direction: "recvonly" });
      try {
        const caps = window.RTCRtpReceiver && RTCRtpReceiver.getCapabilities
          ? RTCRtpReceiver.getCapabilities("video")
          : null;
        if (caps && caps.codecs && videoTransceiver.setCodecPreferences) {
          const h264 = caps.codecs.filter((c) => /H264/i.test(c.mimeType));
          if (h264.length > 0) {
            const rest = caps.codecs.filter((c) => !/H264/i.test(c.mimeType));
            videoTransceiver.setCodecPreferences([...h264, ...rest]);
          }
        }
      } catch (codecErr) {
        console.warn("H264 codec preference unavailable:", codecErr);
      }

      const offer = await pc.createOffer();
      if (!record.machine.isCurrent(token)) return;
      await pc.setLocalDescription(offer);
      if (!record.machine.isCurrent(token)) return;

      // Prefer substream if available to conserve bandwidth
      const streamId = streamSrc || cam.id;
      const wsUrl = resolveWsUrl(`/api/ws?src=${encodeURIComponent(streamId)}`);

      const ws = new WebSocket(wsUrl);
      record.ws = ws;

      let timedOut = false;
      const timeoutId = unrefTimer(
        setTimeout(() => {
          timedOut = true;
          try {
            ws.close();
          } catch {}
          restoreSnapshotFallback("15s timeout");
        }, 15000)
      );

      const iceCandidates = [];
      let hasRemote = false;

      ws.onopen = () => {
        if (!record.machine.isCurrent(token)) return;
        ws.send(JSON.stringify({ type: "webrtc/offer", value: offer.sdp }));
      };

      ws.onmessage = async (msgEvent) => {
        if (!record.machine.isCurrent(token)) return;
        try {
          const data = JSON.parse(msgEvent.data);
          if (data.type === "webrtc/answer") {
            await pc.setRemoteDescription({ type: "answer", sdp: data.value });
            if (!record.machine.isCurrent(token)) return;
            hasRemote = true;
            clearTimeout(timeoutId);
            while (iceCandidates.length > 0) {
              const c = iceCandidates.shift();
              await pc.addIceCandidate(c).catch(() => {});
            }
          } else if (data.type === "webrtc/candidate") {
            if (!data.value || (typeof data.value === "string" && !data.value.trim())) return;
            try {
              const candidateInit =
                typeof data.value === "object" && data.value !== null
                  ? data.value
                  : {
                      candidate: data.value,
                      sdpMid:
                        data.sdpMid !== undefined && data.sdpMid !== null ? String(data.sdpMid) : "0",
                      sdpMLineIndex:
                        data.sdpMLineIndex !== undefined && data.sdpMLineIndex !== null
                          ? Number(data.sdpMLineIndex)
                          : 0,
                    };
              const candidate = new RTCIceCandidate(candidateInit);
              if (!hasRemote) {
                iceCandidates.push(candidate);
              } else {
                await pc.addIceCandidate(candidate).catch(() => {});
              }
            } catch {}
          }
        } catch {}
      };

      pc.onicecandidate = (iceEvent) => {
        if (!record.machine.isCurrent(token)) return;
        if (iceEvent.candidate && ws.readyState === WebSocket.OPEN) {
          ws.send(
            JSON.stringify({
              type: "webrtc/candidate",
              value: iceEvent.candidate.candidate,
              sdpMid: iceEvent.candidate.sdpMid,
              sdpMLineIndex: iceEvent.candidate.sdpMLineIndex,
            })
          );
        }
      };

      ws.onerror = (err) => {
        if (!record.machine.isCurrent(token)) return;
        clearTimeout(timeoutId);
        this._scheduleFallback(record, token, "ws error");
      };

      ws.onclose = () => {
        if (!record.machine.isCurrent(token)) return;
        clearTimeout(timeoutId);
        if (timedOut) return;
        this._scheduleFallback(record, token, "ws close");
      };

      // Do not claim live success until media actually plays (H265/WebRTC may fail).
    } catch (err) {
      if (!record.machine.isCurrent(token)) return;
      console.warn(`Live Grid tile connection failed for ${cam.id}:`, err);
      restoreSnapshotFallback("exception");
    }
  }

  /** Effective paused state for one camera (global toggle + per-camera overrides).
   *  A tile without playable live media never reports a paused stream. */
  isPaused(cameraId) {
    if (!this._hasPlayableMedia(cameraId)) return false;
    return this.globalPaused
      ? !this.resumedSet.has(cameraId)
      : this.explicitlyPausedSet.has(cameraId);
  }

  /** Pause/resume one camera. While globally paused this creates/removes a
   *  single-camera resume exemption; otherwise it sets an explicit override.
   *  Only video.pause()/play() are used - the WebRTC connection stays open. */
  setPaused(cameraId, paused) {
    if (!this._hasPlayableMedia(cameraId)) return;
    if (this.globalPaused) {
      if (paused) this.resumedSet.delete(cameraId);
      else this.resumedSet.add(cameraId);
    } else if (paused) {
      this.explicitlyPausedSet.add(cameraId);
    } else {
      this.explicitlyPausedSet.delete(cameraId);
    }
    this._applyCameraPause(cameraId);
    this._syncTileControls(cameraId);
  }

  /** Global pause freezes every live tile. Toggling clears all overrides, so
   *  a global resume returns to the normal (all-playing) state. */
  setGlobalPaused(paused) {
    this.globalPaused = Boolean(paused);
    this.explicitlyPausedSet.clear();
    this.resumedSet.clear();
    this.streamPlayers.forEach((_record, cameraId) => {
      // The global toggle must not pretend to pause a snapshot-only tile.
      if (!this._hasPlayableMedia(cameraId)) {
        this._syncTileControls(cameraId);
        return;
      }
      this._applyCameraPause(cameraId);
      this._syncTileControls(cameraId);
    });
    this._notifyLiveState();
  }

  _applyCameraPause(cameraId) {
    const record = this.streamPlayers.get(cameraId);
    if (!record || !record.video || !this._hasPlayableMedia(cameraId)) return;
    if (this.isPaused(cameraId)) {
      record.video.pause();
    } else if (record.isLive && this.isTabVisible) {
      record.video.play().catch(() => {});
    }
    if (record.stage) {
      record.stage.dataset.paused = String(this.isPaused(cameraId));
    }
  }

  /** Tiles start muted; isMuted() reflects explicit user toggles only. */
  isMuted(cameraId) {
    return this.cameraMutedState.get(cameraId) !== false;
  }

  setMuted(cameraId, muted) {
    this.cameraMutedState.set(cameraId, Boolean(muted));
    const record = this.streamPlayers.get(cameraId);
    if (record && record.video) record.video.muted = Boolean(muted);
    this._syncTileControls(cameraId);
  }

  _syncTileControls(cameraId) {
    const record = this.streamPlayers.get(cameraId);
    if (!record) return;
    // Snapshot fallback has no media to pause or mute. Keep the controls
    // visible but explicitly disabled, with an explanatory tooltip.
    const playable = this._hasPlayableMedia(cameraId);
    const paused = this.isPaused(cameraId);
    const muted = this.isMuted(cameraId);
    const disabledTitle = liveUnavailableControlTitle();
    if (record.playBtn) {
      record.playBtn.textContent = paused ? "▶" : "⏸";
      const playLabel = paused ? "Resume stream" : "Pause stream";
      record.playBtn.setAttribute("aria-label", playable ? playLabel : disabledTitle);
      record.playBtn.title = playable ? playLabel : disabledTitle;
      record.playBtn.setAttribute("aria-pressed", String(paused));
      record.playBtn.setAttribute("aria-disabled", String(!playable));
      record.playBtn.disabled = !playable;
    }
    if (record.muteBtn) {
      record.muteBtn.textContent = muted ? "🔇" : "🔊";
      const muteLabel = muted ? "Unmute stream" : "Mute stream";
      record.muteBtn.setAttribute("aria-label", playable ? muteLabel : disabledTitle);
      record.muteBtn.title = playable ? muteLabel : disabledTitle;
      record.muteBtn.setAttribute("aria-pressed", String(muted));
      record.muteBtn.setAttribute("aria-disabled", String(!playable));
      record.muteBtn.disabled = !playable;
    }
  }

  /** Render the shared capture controller's per-camera in-flight state. */
  _syncCaptureControls(cameraId) {
    const record = this.streamPlayers.get(cameraId);
    if (!record || !record.captureMenu) return;
    const state = this.captureController
      ? this.captureController.stateFor(cameraId)
      : { status: "idle", remaining: 0 };
    const busy = state.status !== "idle";
    if (record.captureSnapshotItem) {
      record.captureSnapshotItem.disabled = busy;
    }
    if (record.captureRecordItem) {
      record.captureRecordItem.disabled = busy;
      if (state.status === "clip") {
        record.captureRecordItem.textContent = `⏺ Recording… ${state.remaining}s`;
      } else if (state.status === "processing") {
        record.captureRecordItem.textContent = "⏺ Finishing…";
      } else {
        record.captureRecordItem.textContent = "⏺ Record clip";
      }
    }
  }

  _revealTileControls(cameraId, autoHide) {
    const record = this.streamPlayers.get(cameraId);
    if (!record || !record.streamControls) return;
    record.controlsVisible = true;
    record.streamControls.classList.add("controls-visible");
    if (record.controlsHideTimer) {
      clearTimeout(record.controlsHideTimer);
      record.controlsHideTimer = null;
    }
    if (autoHide) {
      record.controlsHideTimer = setTimeout(() => {
        record.controlsVisible = false;
        record.streamControls.classList.remove("controls-visible");
        record.controlsHideTimer = null;
      }, 3000);
    }
  }

  freezeAllStreams() {
    this.streamPlayers.forEach((record) => {
      if (record.video) record.video.pause();
    });
  }

  resumeVisibleStreams() {
    this.streamPlayers.forEach((record, cameraId) => {
      if (record.video && record.isLive && !this.isPaused(cameraId)) {
        record.video.play().catch(() => {});
      }
    });
  }

  pauseCameraStream(cameraId) {
    const record = this.streamPlayers.get(cameraId);
    if (record && record.video) {
      record.video.pause();
    }
  }

  resumeCameraStream(cameraId) {
    const record = this.streamPlayers.get(cameraId);
    if (
      record &&
      record.video &&
      record.isLive &&
      this.isTabVisible &&
      !this.isPaused(cameraId)
    ) {
      record.video.play().catch(() => {});
    }
  }

  updateCameraSnapshot(cameraId, snapshotUri = null) {
    const record = this.streamPlayers.get(cameraId);
    if (!record) return;
    const rawUrl = snapshotUri || `/api/cameras/${encodeURIComponent(cameraId)}/snapshot?t=${Date.now()}`;
    const snapUrl = resolveUrl(rawUrl.includes("?") ? rawUrl : `${rawUrl}?t=${Date.now()}`);
    if (record.video) {
      record.video.poster = snapUrl;
    }
    if (record.overlay && !record.isLive) {
      record.overlay.style.backgroundImage = `url("${snapUrl}")`;
    }
  }

  cleanup() {
    if (this._captureUnsubscribe) {
      this._captureUnsubscribe();
      this._captureUnsubscribe = null;
    }
    this.streamPlayers.forEach((record) => {
      if (record.controlsHideTimer) {
        clearTimeout(record.controlsHideTimer);
        record.controlsHideTimer = null;
      }
      this._teardownAttempt(record, { keepSnapshotPoll: false });
      if (record.clockInterval) {
        clearInterval(record.clockInterval);
        record.clockInterval = null;
      }
    });
    this.streamPlayers.clear();
  }
}
