/**
 * Main Single Page Application controller for Lookout Web Viewer.
 */
import { CameraSwitcher } from "./components/switcher.js";
import { AiHealthBanner } from "./components/ai-health.js";
import { LivePlayer } from "./components/live-player.js";
import { EventPlayer } from "./components/event-player.js";
import { PlayerController } from "./components/player-controller.js";
import { LiveGrid } from "./components/live-grid.js";
import { AcousticVisualizer } from "./components/acoustic-canvas.js";
import { CategoryFilter } from "./components/filters.js";
import { EventSearchBar } from "./components/event-search.js";
import { SavedSearchesBar } from "./components/saved-searches.js";
import { TimelineList } from "./components/timeline.js";
import { TimelineScrubber } from "./components/scrubber.js";
import { RecordingsBrowser } from "./components/recordings-browser.js";
import { MultiCameraReview } from "./components/multi-camera-review.js";
import { SettingsModal } from "./components/settings-modal.js";
import { ZoneEditor } from "./components/zone-editor.js";
import {
  appendQuietWindow,
  collectQuietWindows,
  renderQuietWindows,
} from "./utils/quiet-hours.js";
import { ZoomController } from "./components/zoom-controller.js";
import { CaptureController } from "./components/capture-controller.js";
import { ToastCenter } from "./components/toast.js";
import { EventActions } from "./components/event-actions.js";
import { confirmDestructive } from "./components/confirm-dialog.js";
import { resolveUrl } from "./utils/url.js";
import { initTheme } from "./utils/theme.js";
import { apiFetch, readErrorDetail } from "./utils/api.js";
import { runMutation } from "./utils/mutation.js";
import { ConnectionState } from "./utils/connection-state.js";
import { buildCameraSettingsPayload } from "./utils/camera-settings.js";
import { formatAudioCapability } from "./utils/audio-capability.js";
import {
  eventTimeWithLocalHint,
  formatInBrowserZone,
  formatInDisplayZone,
  formatLocalClockTitle,
  getDisplayTimezone,
  setDisplayTimezone,
} from "./utils/timezone.js";
import { liveUnavailableControlTitle } from "./utils/live-health.js";
import { resolveAcousticPresentation } from "./utils/focus-layout.js";
import { DialogController } from "./utils/dialog-controller.js";
import { buildEventSource, buildSegmentSource } from "./utils/playback-source.js";
import { deepLinkWantsReview } from "./utils/event-assignment.js";
import {
  eventSearchFiltersFromSaved,
  filtersFromEventSearch,
  getActiveSavedSearchId,
  hasSavedSearchParams,
  parseSavedSearchQuery,
  sanitizeSavedSearchCameras,
  setActiveSavedSearchId,
  unknownCamerasMessage,
} from "./utils/saved-search-url.js";

// AC10: labels live here so the viewer keeps a single, explicit vocabulary for
// the universal camera-management controls rendered by LiveGrid.
const CAMERA_MANAGEMENT_LABELS = {
  remove: "Remove camera",
  reauthenticate: "Reauthenticate",
  authRequired: "Authentication required",
};

// One server page per request: scrolling asks for the next keyset page rather
// than one unbounded request, and the cap stays below the route's 500 limit.
const EVENTS_PAGE_LIMIT = 100;

// Advanced event-search defaults: no text, no date window, no scope narrowing.
const DEFAULT_EVENT_FILTERS = Object.freeze({
  query: "",
  preset: "any",
  startTime: null,
  endTime: null,
  minThreat: null,
  zoneId: "",
  zoneName: "",
  entity: "",
});

class LookoutApp {
  constructor() {
    this.cameras = [];
    this.events = [];
    this.eventsTotal = 0; // server total from /api/events (may exceed the loaded page)
    this.nextCursor = null; // keyset cursor advertising the next older page
    this.hasMore = false; // server says another page exists
    this._loadingEvents = false;
    this._eventsInFlight = null; // { key, promise } for an identical first-page load
    this._eventsLoadSettled = false; // first-page rows applied before aggregates
    this._eventsLoadFailed = false; // sticky first-page failure until the next load
    this.scrubberHistogram = null; // server-side 24h density for the filtered window
    this.sseScopeKey = null; // scope+chip key so reconnects are idempotent
    this._sseLoadBuffer = null; // stream rows captured during a first-page load
    this.activeCamera = null;
    this.activeCategory = "all";
    this.correctedOnly = false; // viewer "Corrected only" story-correction filter
    this.eventFilters = { ...DEFAULT_EVENT_FILTERS };
    this.savedSearches = [];
    this._pendingSavedSearch = null;
    this.viewMode = "grid"; // Default primary main landing view
    this.timelineTab = "events";
    this._continuousCoverageCamId = null;
    this._continuousCoverage = null;
    this.sseEventSource = null;
    this.currentSettingsCamera = null;
    this.focusPrefs = {
      controlsOverlay: true,
      acousticMode: "below",
      acousticPinned: false,
      eventsCollapsed: false,
      aiDetailsVisible: true,
      clockPinned: false,
      cleanView: false,
    };
    this._acousticUserOverridden = false;
    // Last published acoustic state: silence is the honest default until an
    // analyser produces frames above the audibility floor.
    this.acousticSignal = { audible: false, db: -60 };
    this.displayMenuOpen = false;

    // Session-only playback/control state (never persisted). Pause ownership
    // lives in LiveGrid; the focus player mirrors the effective state.
    this.eventPaused = false;
    this.eventMuted = false;
    this.eventMutedByCamera = new Map();
    this.controlsVisible = true;
    this.controlsIdleTimer = null;
    this.controlsFocusWithin = false;
    this.controlsHover = false;

    this.initElements();
    this.initComponents();
    this.bindGlobalEvents();
  }

  initElements() {
    this.switcherEl = document.getElementById("switcher-container");
    this.switcherScrollBtn = document.getElementById("switcher-scroll-btn");
    this.aiDegradedBannerEl = document.getElementById("ai-degraded-banner");
    this.aiDegradedTextEl = document.getElementById("ai-degraded-text");
    this.dismissAiDegradedBtn = document.getElementById("dismiss-ai-degraded");
    this.liveGridSection = document.getElementById("live-grid-section");
    this.liveGridContainer = document.getElementById("live-grid-container");
    this.focusStage = document.getElementById("focus-stage");
    this.viewerMain = document.getElementById("viewer-main");
    this.globalPauseBtn = document.getElementById("global-pause-btn");
    this.viewGridBtn = document.getElementById("view-grid-btn");
    this.viewFocusBtn = document.getElementById("view-focus-btn");
    this.backToGridBtn = document.getElementById("back-to-grid-btn");
    this.focusSettingsBtn = document.getElementById("focus-settings-btn");
    this.returnToLiveBtn = document.getElementById("return-to-live-btn");
    this.densitySelect = document.getElementById("grid-density-select");
    this.gridDensityControls = document.getElementById("grid-density-controls");

    this.playerVideo = document.getElementById("event-video");
    this.snapshotOverlay = document.getElementById("snapshot-overlay");
    this.startLiveBtn = document.getElementById("start-live-btn");
    this.playerControlsBar = document.getElementById("player-controls");
    this.playerSeekEl = document.getElementById("player-seek");
    this.playerTimeLabelEl = document.getElementById("player-time-label");
    this.playerScrubEl = document.getElementById("player-scrub");
    this.videoContainer = document.querySelector(".video-container");
    this.videoSurface = document.getElementById("video-surface");
    this.controlBarScroll = document.getElementById("control-bar-scroll");
    this.focusControlOverlay = document.getElementById("focus-control-overlay");
    this.playerPauseBtn = document.getElementById("player-pause-btn");
    this.playerMuteBtn = document.getElementById("player-mute-btn");
    this.acousticModeControl = document.getElementById("acoustic-mode-control");
    this.acousticModeButtons = this.acousticModeControl
      ? Array.from(this.acousticModeControl.querySelectorAll(".acoustic-mode-btn"))
      : [];
    this.displayMenuBtn = document.getElementById("display-menu-btn");
    this.displayMenu = document.getElementById("display-menu");
    this.displayAiDetailsToggle = document.getElementById("display-ai-details-toggle");
    this.displayClockPinToggle = document.getElementById("display-clock-pin-toggle");
    this.cleanViewToggle = document.getElementById("display-clean-view-toggle");
    this.cleanViewExitBtn = document.getElementById("clean-view-exit-btn");
    this.revealControlsBtn = document.getElementById("focus-reveal-controls-btn");
    this.aiDetailsCloseBtn = document.getElementById("ai-details-close-btn");
    this.aiDrawerScrim = document.getElementById("ai-drawer-scrim");
    this.eventsToggle = document.getElementById("events-panel-toggle");
    this.focusTimeReadout = document.getElementById("focus-time-readout");
    this.focusClockLocal = document.getElementById("focus-clock-local");
    this.focusClockHome = document.getElementById("focus-clock-home");
    this.focusEventTime = document.getElementById("focus-event-time");
    this.focusEventAge = document.getElementById("focus-event-age");
    this.aiDetailsCard = document.getElementById("focus-ai-details-card");
    this.canvasEl = document.getElementById("acoustic-canvas");
    this.vuBarEl = document.getElementById("vu-bar");
    this.vuTextEl = document.getElementById("vu-db-text");
    this.filterBarEl = document.getElementById("filter-bar");
    this.correctedOnlyLabel = document.getElementById("corrected-only-label");
    this.correctedOnlyToggle = document.getElementById("corrected-only-toggle");
    this.eventSearchBarEl = document.getElementById("event-search-bar");
    this.savedSearchBarEl = document.getElementById("saved-search-bar");
    this.timelineEl = document.getElementById("timeline-list");
    this.timelineAside = document.querySelector(".timeline-section");
    this.eventsTab = document.getElementById("events-tab");
    this.recordingsTab = document.getElementById("recordings-tab");
    this.eventsPanel = document.getElementById("events-panel");
    this.recordingsPanel = document.getElementById("recordings-panel");
    this.recordingsBrowserEl = document.getElementById("recordings-browser");
    this.jumpToEventsBtn = document.getElementById("jump-to-events-btn");
    this.eventsResizeHandle = document.getElementById("events-resize-handle");
    this.scrubberEl = document.getElementById("scrubber-container");
    this.settingsModalEl = document.getElementById("settings-modal");
    this.multiCameraModal = document.getElementById("multi-camera-modal");
    this.openSettingsBtn = document.getElementById("open-settings-btn");
    this.addCameraBtn = document.getElementById("add-camera-dropdown-btn") || document.getElementById("add-camera-btn");
    this.addCameraDropdown = document.getElementById("add-camera-dropdown");
    this.addCameraModal = document.getElementById("add-camera-modal");
    this.addCamName = document.getElementById("add-cam-name");
    this.addCamId = document.getElementById("add-cam-id");
    this.addCamType = document.getElementById("add-cam-type");
    this.addCamUrl = document.getElementById("add-cam-url");
    this.addCamLocation = document.getElementById("add-cam-location");
    this.addCamNativeId = document.getElementById("add-cam-native-id");
    this.addCamNativeGroup = document.getElementById("add-cam-native-group");
    this.addCamEnabled = document.getElementById("add-cam-enabled");
    this.addCamStatus = document.getElementById("add-cam-status");
    this.addCamSubmit = document.getElementById("add-cam-submit");
    this.addCamCancel = document.getElementById("add-cam-cancel");
    this.addCamClose = document.getElementById("add-camera-modal-close");

    // Fullscreen / maximize
    this.fullscreenBtn = document.getElementById("fullscreen-btn");
    this.maximizeBtn = document.getElementById("maximize-btn");

    // Camera settings modal
    this.cameraSettingsModal = document.getElementById("camera-settings-modal");
    this.csCamName = document.getElementById("cs-cam-name");
    this.csCamLocation = document.getElementById("cs-cam-location");
    this.csCamIcon = document.getElementById("cs-cam-icon");
    this.csCamEnabled = document.getElementById("cs-cam-enabled");
    this.csCamMinThreat = document.getElementById("cs-cam-min-threat");
    this.csCamEventTypes = document.getElementById("cs-cam-event-types");
    this.csCamNotificationCategories = document.getElementById(
      "cs-cam-notification-categories"
    );
    this.csCamIgnoredCategories = document.getElementById("cs-cam-ignored-categories");
    this.csCamIgnoreStationaryVehicles = document.getElementById(
      "cs-cam-ignore-stationary-vehicles"
    );
    this.csCamQuietHoursInherit = document.getElementById("cs-cam-quiet-hours-inherit");
    this.csCamQuietWindows = document.getElementById("cs-cam-quiet-windows");
    this.csCamQuietAddWindow = document.getElementById("cs-cam-quiet-add-window");
    this.csCamQuietTimezone = document.getElementById("cs-cam-quiet-timezone");
    this.csCamTimezoneStatus = document.getElementById("cs-cam-timezone-status");
    this.csCamRecordAudio = document.getElementById("cs-cam-record-audio");
    this.csCamAudioClassification = document.getElementById("cs-cam-audio-classification");
    this.csCamAudioCapability = document.getElementById("cs-cam-audio-capability");
    this.csZoneEditorContainer = document.getElementById("cs-zone-editor");
    this.zoneEditor = null;
    this.csCamNotifyPass1 = document.getElementById("cs-cam-notify-pass1");
    this.csCamNotifyPass2 = document.getElementById("cs-cam-notify-pass2");
    this.csMotionTagGroup = document.getElementById("cs-motion-tag-group");
    this.csCamMotionTag = document.getElementById("cs-cam-motion-tag");
    this.csMotionTagStatus = document.getElementById("cs-motion-tag-status");
    this.csPanScanGroup = document.getElementById("cs-pan-scan-group");
    this.csCamPanScan = document.getElementById("cs-cam-pan-scan");
    this.csPanScanStatus = document.getElementById("cs-pan-scan-status");
    this.csWyzePushGroup = document.getElementById("cs-wyze-push-group");
    this.csWyzePushRows = Array.from(
      document.querySelectorAll("#cs-wyze-push-group [data-push-key]")
    );
    this.csAuthGroup = document.getElementById("cs-auth-group");
    this.csReauthBtn = document.getElementById("cs-reauth-btn");
    this.csRemoveBtn = document.getElementById("cs-remove-btn");
    this.csSaveBtn = document.getElementById("cs-save-btn");
    this.csCancelBtn = document.getElementById("cs-cancel-btn");
    this.csCloseBtn = document.getElementById("camera-settings-modal-close");

    // Speed toggles
    this.speed1x = document.getElementById("speed-1x");
    this.speed15x = document.getElementById("speed-15x");
    this.speed2x = document.getElementById("speed-2x");
    this.loopToggle = document.getElementById("loop-toggle");
    this.downloadBtn = document.getElementById("download-btn");

    // Shared manual-capture controls (Focus) and toast stack.
    this.captureSnapshotBtn = document.getElementById("capture-snapshot-btn");
    this.captureRecordBtn = document.getElementById("capture-record-btn");
    this.toastStack = document.getElementById("capture-toast-stack");
    this.connectionPill = document.getElementById("connection-state-pill");
    this.csSaveError = document.getElementById("cs-save-error");
  }

  _bindCaptureButtons() {
    if (this.captureSnapshotBtn) {
      this.captureSnapshotBtn.addEventListener("click", () =>
        this.triggerCapture("snapshot")
      );
    }
    if (this.captureRecordBtn) {
      this.captureRecordBtn.addEventListener("click", () => this.triggerCapture("clip"));
    }
  }

  triggerCapture(kind) {
    const cam = this.activeCamera;
    if (!cam || !this.captureController) return;
    this.captureController.capture(cam.id, kind, {
      duration: cam.record_duration || 10,
    });
  }

  updateCaptureControls(cameraId, state) {
    if (!this.activeCamera || this.activeCamera.id !== cameraId) return;
    const busy = state.status !== "idle";
    if (this.captureSnapshotBtn) {
      this.captureSnapshotBtn.disabled = busy;
      this.captureSnapshotBtn.textContent =
        state.status === "snapshot" ? "📸 Capturing…" : "📸 Snapshot";
    }
    if (this.captureRecordBtn) {
      this.captureRecordBtn.disabled = busy;
      if (state.status === "clip") {
        this.captureRecordBtn.textContent = `⏺ Recording… ${state.remaining}s`;
      } else if (state.status === "processing") {
        this.captureRecordBtn.textContent = "⏺ Finishing…";
      } else {
        this.captureRecordBtn.textContent = "⏺ Record clip";
      }
    }
  }

  initComponents() {
    this.toastCenter = new ToastCenter({ container: this.toastStack });
    this.connectionState = new ConnectionState({
      pill: this.connectionPill,
      onRetry: () => this._reconnectFeed(),
      onStateChange: (state) => this._applyFeedState(state),
    });
    this.aiHealthBanner = new AiHealthBanner({
      banner: this.aiDegradedBannerEl,
      text: this.aiDegradedTextEl,
      dismissButton: this.dismissAiDegradedBtn,
    });
    this.captureController = new CaptureController({ toastCenter: this.toastCenter });
    this.captureController.subscribe((cameraId, state) =>
      this.updateCaptureControls(cameraId, state)
    );
    this._bindCaptureButtons();

    this.liveGrid = new LiveGrid({
      container: this.liveGridContainer,
      densitySelector: this.densitySelect,
      onFocusCamera: (cam) => this.switchToFocus(cam),
      onRemoveCamera: (cam) => this.removeCamera(cam),
      onReauthenticateCamera: (cam) => this.reauthenticateCamera(cam),
      cameraManagementLabels: CAMERA_MANAGEMENT_LABELS,
      captureController: this.captureController,
      onLiveStateChange: () => {
        // A tile gaining/losing playable media changes whether pause is honest.
        this.updateGlobalPauseButton();
        this.updatePlayerButtons();
      },
    });

    this.acousticVis = new AcousticVisualizer({
      canvasElement: this.canvasEl,
      vuBarElement: this.vuBarEl,
      vuTextElement: this.vuTextEl,
      onSignalChange: (signal) => this._handleAcousticSignal(signal),
    });

    this.playerController = new PlayerController({
      video: this.playerVideo,
      container: this.videoContainer,
      surface: this.videoSurface,
      seekGroup: this.playerScrubEl,
      seekInput: this.playerSeekEl,
      timeLabel: this.playerTimeLabelEl,
      dialogOpen: () => this._modalOpen(),
      onPlayStateChange: () => this.updatePlayerButtons(),
    });

    this.livePlayer = new LivePlayer({
      videoElement: this.playerVideo,
      overlayElement: this.snapshotOverlay,
      onLiveStateChange: (isLive, detail = {}) => {
        if (isLive) {
          // The shared element is already showing the live transport; do not
          // hide it or pause it from the recorded side of the boundary.
          this.acousticVis.stop();
          this.resumeEventAudio();
          // A pause requested while WebRTC was negotiating must still win.
          this.applyLivePauseState();
        }
        // Snapshot fallback and successful media both change whether the
        // pause/mute controls are meaningful; refresh their enabled state.
        this.updatePlayerButtons();
        this.updateGlobalPauseButton();
        if (detail.unavailable) {
          console.warn(`Live unavailable for ${this.activeCamera?.id || "camera"}: ${detail.reason || "unknown"}`);
        }
      },
    });

    this.eventPlayer = new EventPlayer({
      videoElement: this.playerVideo,
      controlsContainer: this.playerControlsBar,
      controller: this.playerController,
      onOpenCatalog: (entityId) => {
        if (this.settingsModal) this.settingsModal.openEntity(entityId);
      },
      onEventUpdated: (updated) => this._onEventUpdated(updated),
      onEnded: () => {
        // Analysis stops; the Web Audio graph is kept for the next event.
        this.acousticVis.stop();
        this.suspendEventAudio();
      },
    });

    this.cameraSwitcher = new CameraSwitcher({
      container: this.switcherEl,
      scrollButton: this.switcherScrollBtn,
      onSelectCamera: (cam) => {
        this.activeCamera = cam;
        this._markManualFilters();
        this.savedSearchesBar?.refreshSaveState();
        this.livePlayer.setCamera(cam);
        if (this.captureController) {
          this.updateCaptureControls(cam.id, this.captureController.stateFor(cam.id));
        }
        this.applyLivePauseState();
        const isLiveRtc =
          cam.stream_mode === "live_rtc" ||
          cam.provider_badge === "wyze" ||
          cam.camera_type === "wyze" ||
          (cam.stream_mode !== "on_demand" &&
            cam.provider_badge !== "ring" &&
            cam.camera_type !== "ring");
        if (isLiveRtc) {
          this.livePlayer.startLive();
        }
        this.fetchEvents();
      },
      onSelectionChange: (cameraIds) => {
        this.liveGrid.setSelectedCameras(cameraIds);
        this._markManualFilters();
        this.savedSearchesBar?.refreshSaveState();
        if (cameraIds.length === 1) {
          const singleCam = this.cameras.find((c) => c.id === cameraIds[0]);
          if (singleCam) {
            this.switchToFocus(singleCam);
            // Retain grid mode on switcher so user can toggle additional cameras
            this.cameraSwitcher.setMode("grid");
            this.fetchEvents();
            return;
          }
        } else if (cameraIds.length > 1 && this.viewMode === "focus") {
          this.switchToGrid();
          return;
        }
        this.fetchEvents();
      },
    });

    try {
      const stored = localStorage?.getItem("lookout_grid_selected_cameras");
      if (stored) {
        const ids = JSON.parse(stored);
        if (Array.isArray(ids) && ids.length > 0) {
          this.cameraSwitcher.setSelectedCameraIds(ids);
          this.liveGrid.setSelectedCameras(ids);
        }
      }
    } catch (_) {}

    this.categoryFilter = new CategoryFilter({
      container: this.filterBarEl,
      onFilterChange: (catId) => {
        this.activeCategory = catId;
        this._markManualFilters();
        this.connectSse();
        this.fetchEvents();
      },
    });

    this.eventSearch = new EventSearchBar({
      container: this.eventSearchBarEl,
      onChange: (filters) => {
        this.eventFilters = filters;
        this._markManualFilters();
        this.connectSse();
        this.fetchEvents();
      },
    });

    // Keep the saved-search controls inside the search bar's date-preset row
    // (rather than a stacked row above it) so the timeline's vertical offset
    // stays unchanged.
    if (this.savedSearchBarEl && this.eventSearch.dates) {
      this.eventSearch.dates.appendChild(this.savedSearchBarEl);
    }

    this.savedSearchesBar = new SavedSearchesBar({
      container: this.savedSearchBarEl,
      fetchImpl: apiFetch,
      getCurrentFilters: () => this._currentSavedSearchFilters(),
      onSelect: (search) => this._onSavedSearchSelected(search),
      onChanged: (searches) => {
        this.savedSearches = searches;
      },
    });
    this.savedSearchesBar.refreshSaveState();

    this.timeline = new TimelineList({
      container: this.timelineEl,
      onSelectEvent: (eventItem) => {
        this.playEvent(eventItem);
      },
      onPlayStory: (eventItem) => this.playEvent(eventItem, { openStory: true }),
      onDeleteEvent: (evt, meta) => this.deleteEvent(evt, meta),
      onToggleBookmark: (evt, meta) => this.toggleBookmark(evt, meta),
    });
    this.timeline.setOnRetry(() => this.fetchEvents());
    this.liveGrid.setOnRetry(() => this.fetchCameras());

    this.eventActions = new EventActions({
      timeline: this.timeline,
      toastCenter: this.toastCenter,
      onCommitted: (evt, ok) => this._afterEventDeleteCommitted(evt, ok),
    });

    if (this.scrubberEl) {
      this.scrubber = new TimelineScrubber({
        container: this.scrubberEl,
        onTimeSelect: (selectedTime) => {
          this.resolveEventNearTime(selectedTime);
        },
      });
    }

    if (this.recordingsBrowserEl) {
      this.recordingsBrowser = new RecordingsBrowser({
        container: this.recordingsBrowserEl,
        fetchImpl: apiFetch,
        onSelectSegment: (segment) => this.playRecordingSegment(segment),
        onCoverageChange: (payload) => this.setContinuousCoverage(payload),
        onMultiCamera: () => this.openMultiCameraReview(),
      });
      this._bindTimelineTabs();
    }

    if (this.multiCameraModal) {
      this.multiCameraReview = new MultiCameraReview({
        root: this.multiCameraModal,
        fetchImpl: apiFetch,
        cameras: [],
        videoFactory: () => {
          const video = document.createElement("video");
          video.muted = true;
          video.setAttribute("playsinline", "");
          video.preload = "metadata";
          return video;
        },
        createController: ({ video, container, surface }) =>
          new PlayerController({
            video,
            container,
            surface,
            dialogOpen: () => this._modalOpen(),
          }),
        storage: (() => {
          try {
            return window.localStorage || null;
          } catch (_error) {
            return null;
          }
        })(),
        onClose: () => {
          if (this.multiCameraDialog && this.multiCameraDialog.isOpen) {
            this.multiCameraDialog.close();
          }
        },
      });
      this.multiCameraDialog = new DialogController({
        dialog: this.multiCameraModal,
        initialFocus: "#multi-camera-at",
        onClose: () => this.multiCameraReview.close(),
      });
    }

    this.settingsModal = new SettingsModal({
      modalBackdrop: this.settingsModalEl,
      onClose: () => {},
      toastCenter: this.toastCenter,
      confirmFn: confirmDestructive,
      fetchImpl: apiFetch,
      onAiModeChanged: (mode) => {
        console.log("Runtime AI mode updated to:", mode);
        this.refreshAiHealth();
      },
      onFocusViewChanged: (prefs) => this.updateFocusPreferences(prefs),
      onCamerasChanged: () => this.fetchCameras(),
      onEntitiesChanged: (entities) => {
        if (this.eventSearch) this.eventSearch.setEntities(entities);
      },
    });

    this.cameraSettingsDialog = new DialogController({
      dialog: this.cameraSettingsModal,
      initialFocus: this.csCamName,
      onClose: () => this._afterCameraSettingsClosed(),
    });

    this.addCameraDialog = new DialogController({
      dialog: this.addCameraModal,
      initialFocus: this.addCamName,
      onClose: () => this._afterAddCameraClosed(),
    });

    const videoContainer = document.querySelector(".video-container");
    if (videoContainer) {
      this.zoomController = new ZoomController(videoContainer);
    }
  }

  /**
   * Build the Web Audio graph for the event video exactly once. Creating a
   * second MediaElementAudioSourceNode for the same <video> throws, so the
   * graph is kept for reuse when switching events or returning to live.
   * The analyser drives the acoustic canvas; it is also connected to the
   * destination so the clip's audio still plays through the speakers.
   */
  setupEventAudio() {
    if (this.audioSetupAttempted || !this.playerVideo || !this.acousticVis) {
      return this.analyser || null;
    }
    this.audioSetupAttempted = true;
    try {
      const AudioContextClass = window.AudioContext || window.webkitAudioContext;
      if (!AudioContextClass) return null; // Unsupported: draw a neutral line.

      if (!this.audioCtx) this.audioCtx = new AudioContextClass();
      if (!this.analyser) {
        this.analyser = this.audioCtx.createAnalyser();
        this.analyser.fftSize = 2048;
        this.analyser.smoothingTimeConstant = 0.8;
        const source = this.audioCtx.createMediaElementSource(this.playerVideo);
        source.connect(this.analyser);
        this.analyser.connect(this.audioCtx.destination);
        this.mediaSource = source;

        // Pause/play must suspend/resume the context so analysis stops when
        // there is nothing playing, without tearing down the graph.
        this.playerVideo.addEventListener("play", () => this.resumeEventAudio());
        this.playerVideo.addEventListener("pause", () => {
          this.acousticVis.stop();
          this.suspendEventAudio();
        });
      }
      this.acousticVis.setAnalyser(this.analyser);
      return this.analyser;
    } catch (err) {
      console.warn("Web Audio analysis unavailable for event video:", err);
      this.analyser = null;
      this.acousticVis.setAnalyser(null);
      return null;
    }
  }

  resumeEventAudio() {
    if (this.audioCtx && this.audioCtx.state === "suspended") {
      // Invoked from the user gesture that selects an event (and from the
      // video's play event), so autoplay policies allow the resume.
      this.audioCtx.resume().catch(() => {});
    }
  }

  suspendEventAudio() {
    // Live audio flows through the same element-wide Web Audio graph, so only
    // a paused recorded clip may suspend it.
    if (this.playerController && this.playerController.isLive()) return;
    if (this.audioCtx && this.audioCtx.state === "running") {
      this.audioCtx.suspend().catch(() => {});
    }
  }

  /**
   * Cap the focus stage to the space actually available below the header,
   * switcher and scrubber. The video then flex-shrinks while any in-flow
   * panel keeps its height, and the whole stage still fits the viewport.
   */
  fitFocusStage() {
    const stage = this.focusStage;
    if (!stage || stage.style.display === "none") return;
    if (stage.classList.contains("maximized") || document.fullscreenElement === stage) {
      stage.classList.remove("is-fitted");
      stage.style.removeProperty("--focus-available-height");
      this._syncControlBarScrollable();
      return;
    }
    const top = stage.getBoundingClientRect().top;
    const viewportHeight = (window.visualViewport && window.visualViewport.height) || window.innerHeight;
    const compact = typeof window.matchMedia === "function"
      && window.matchMedia("(max-width: 960px)").matches;
    const scrubber = this.scrubberEl ? this.scrubberEl.getBoundingClientRect().height : 0;
    const reserved = compact ? Math.round(scrubber + 16) : 0;
    const available = Math.max(180, Math.round(viewportHeight - top - 8 - reserved));
    stage.style.setProperty("--focus-available-height", `${available}px`);
    stage.classList.add("is-fitted");
    this._syncAiDrawer();
    this._syncControlBarScrollable();
  }

  /** Narrow screens keep the video tall by defaulting the acoustic panel to a
   *  pinned translucent bottom overlay. An explicit user choice (pin/collapse
   *  buttons or the Settings override) always wins; desktop is unchanged. */
  _isNarrowLayout() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(max-width: 640px)").matches
    );
  }

  /** Receive one debounced audible/silent transition from the visualizer. */
  _handleAcousticSignal(signal) {
    this.acousticSignal = signal && typeof signal === "object"
      ? { audible: Boolean(signal.audible), db: Number(signal.db) }
      : { audible: false, db: -60 };
    this._applyAcousticPresentation();
  }

  /** Apply the silence/mode/user-override contract to the acoustic panel. */
  _applyAcousticPresentation({ refit = true } = {}) {
    const container = this.videoContainer || document.querySelector(".video-container");
    if (!container) return;
    const presentation = resolveAcousticPresentation({
      mode: (this.focusPrefs || {}).acousticMode,
      userOverridden: Boolean(this._acousticUserOverridden),
      audible: Boolean((this.acousticSignal || {}).audible),
    });
    const wasCollapsed = container.classList.contains("acoustic-silent");
    container.classList.toggle("acoustic-silent", presentation.collapsed);
    const panel = container.querySelector(".acoustic-panel");
    if (panel) panel.setAttribute("aria-hidden", String(presentation.collapsed));
    if (refit && wasCollapsed !== presentation.collapsed) this.fitFocusStage();
  }

  /** Read the persisted focus-view layout preferences, falling back safely. */
  readFocusPreferences() {
    const prefs = {
      controlsOverlay: true,
      acousticMode: "below",
      acousticPinned: false,
      eventsCollapsed: false,
      aiDetailsVisible: true,
      clockPinned: false,
      cleanView: false,
    };
    try {
      this._acousticUserOverridden =
        localStorage.getItem("lookout_acoustic_user_override") === "1";
      const overlay = localStorage.getItem("lookout_focus_controls_overlay");
      if (overlay !== null) prefs.controlsOverlay = overlay !== "0";
      const storedMode = localStorage.getItem("lookout_acoustic_mode");
      const mode = storedMode === "collapsed" ? "hidden" : storedMode; // legacy alias
      if (mode === "overlay" || mode === "below" || mode === "hidden") {
        prefs.acousticMode = mode;
      }
      const pinned = localStorage.getItem("lookout_acoustic_pinned");
      if (pinned !== null) prefs.acousticPinned = pinned === "1";
      const collapsed = localStorage.getItem("lookout_events_collapsed");
      if (collapsed !== null) prefs.eventsCollapsed = collapsed === "1";
      const aiDetails = localStorage.getItem("lookout_display_ai_details");
      if (aiDetails !== null) prefs.aiDetailsVisible = aiDetails !== "0";
      const clockPinned = localStorage.getItem("lookout_display_clock_pinned");
      if (clockPinned !== null) prefs.clockPinned = clockPinned === "1";
      const cleanView = localStorage.getItem("lookout_clean_view");
      if (cleanView !== null) prefs.cleanView = cleanView === "1";
    } catch (_) {}
    if (!this._acousticUserOverridden && this._isNarrowLayout()) {
      prefs.acousticMode = "overlay";
      prefs.acousticPinned = true;
    }
    prefs.acousticPinned = prefs.acousticMode === "overlay";
    return prefs;
  }

  restoreFocusPreferences() {
    this.focusPrefs = this.readFocusPreferences();
    this.applyFocusPreferences();
  }

  /** Apply preferences to the DOM (and to the Settings controls) on load,
   *  on focus entry, and after any preference change. */
  applyFocusPreferences() {
    const prefs = this.focusPrefs;
    if (!prefs) return;
    const container = this.videoContainer || document.querySelector(".video-container");
    if (container) {
      container.classList.toggle("controls-below", !prefs.controlsOverlay);
      container.classList.remove(
        "acoustic-overlay",
        "acoustic-below",
        "acoustic-hidden",
        "acoustic-collapsed",
        "acoustic-silent"
      );
      container.classList.add(`acoustic-${prefs.acousticMode}`);
      this._applyAcousticPresentation({ refit: false });
    }
    // One 3-state segmented control: exactly one of Overlay / Below / Hidden
    // is active. The mode class on .video-container drives the actual layout.
    if (this.acousticModeControl) {
      this.acousticModeControl.dataset.mode = prefs.acousticMode;
    }
    this.acousticModeButtons.forEach((btn) => {
      const active = btn.dataset.mode === prefs.acousticMode;
      btn.setAttribute("aria-pressed", String(active));
      btn.dataset.active = String(active);
      btn.classList.toggle("active", active);
    });
    const aside = this.timelineAside || document.querySelector(".timeline-section");
    if (aside) aside.classList.toggle("collapsed", prefs.eventsCollapsed);
    if (this.viewerMain) this.viewerMain.classList.toggle("events-collapsed", prefs.eventsCollapsed);
    this._syncDisplayContext();

    // Unified Display popover mirrors every preference into its controls.
    if (this.eventsToggle) {
      this.eventsToggle.setAttribute("aria-pressed", String(Boolean(prefs.eventsCollapsed)));
      this.eventsToggle.title = prefs.eventsCollapsed
        ? "Expand events panel"
        : "Collapse events panel";
      this.eventsToggle.textContent = prefs.eventsCollapsed ? "▴ Expand" : "▾ Collapse / Expand";
    }
    if (this.displayAiDetailsToggle) {
      this._syncAiDetailsToggle();
    }
    if (this.displayClockPinToggle) {
      this.displayClockPinToggle.setAttribute("aria-pressed", String(Boolean(prefs.clockPinned)));
      this.displayClockPinToggle.title = prefs.clockPinned
        ? "Unpin the time readout"
        : "Keep the time readout visible when controls hide";
      this.displayClockPinToggle.textContent = prefs.clockPinned ? "📌 Pinned" : "📌 Unpinned";
    }
    if (this.focusControlOverlay) {
      this.focusControlOverlay.classList.toggle("time-readout-pinned", Boolean(prefs.clockPinned));
    }
    this._applyAiDetailsVisibility();
    this._applyCleanView({ refit: false });
    this.updateTimeReadout();

    if (this.settingsModal && this.settingsModal.setFocusViewPreferences) {
      this.settingsModal.setFocusViewPreferences(prefs);
    }
    this.fitFocusStage();
  }

  /** Show only the Display rows that apply to the current view and media mode. */
  _syncDisplayContext() {
    const menu = this.displayMenu;
    if (!menu) return;
    const focus = this.viewMode === "focus";
    const event = focus && this._displayModeIsEvent();
    menu.querySelectorAll(".display-menu-row[data-context]").forEach((row) => {
      const context = row.dataset.context;
      const applies =
        context === "any" || (context === "focus" && focus) || (context === "event" && event);
      row.hidden = !applies;
    });
    const active = document.activeElement;
    if (active && active !== document.body && active.closest(".display-menu-row[hidden]")) {
      if (this.displayMenuBtn) this.displayMenuBtn.focus();
    }
  }

  /** True when the focus bar is currently in event mode (AI details apply). */
  _displayModeIsEvent() {
    return Boolean(
      this.focusControlOverlay && this.focusControlOverlay.dataset.mode === "event"
    );
  }

  /** One source of truth for the AI details text, title and pressed state. */
  _syncAiDetailsToggle() {
    if (!this.displayAiDetailsToggle) return;
    const available = this._displayModeIsEvent();
    const visible = Boolean(this.focusPrefs && this.focusPrefs.aiDetailsVisible);
    this.displayAiDetailsToggle.disabled = !available;
    this.displayAiDetailsToggle.setAttribute("aria-disabled", String(!available));
    this.displayAiDetailsToggle.setAttribute("aria-pressed", String(visible));
    this.displayAiDetailsToggle.title = available
      ? visible
        ? "Hide AI details for events"
        : "Show AI details for events"
      : "Available for events only";
    this.displayAiDetailsToggle.textContent = visible ? "✨ Hide" : "✨ Show";
  }

  /** The AI card is owned by event-player.js; a class forces the user's
   *  Display choice without moving or restyling the card itself. */
  _applyAiDetailsVisibility() {
    if (!this.aiDetailsCard) return;
    const show = Boolean(
      this.focusPrefs && this.focusPrefs.aiDetailsVisible && this._displayModeIsEvent()
    );
    const wasHidden = this.aiDetailsCard.classList.contains("ai-details-hidden");
    this.aiDetailsCard.classList.toggle("ai-details-hidden", !show);
    this._syncAiDrawer();
    // Only an actual change can change layout; avoid a refit on every apply.
    if (wasHidden === show) this.fitFocusStage();
  }

  /** Keep the drawer's scrim and close affordance in sync with its visibility.
   *  The card is absolutely (desktop) or fixed (phone) positioned, so this can
   *  never change the video's flex box. */
  _syncAiDrawer() {
    const card = this.aiDetailsCard;
    if (!card) return;
    const open = card.style.display !== "none" && !card.classList.contains("ai-details-hidden");
    if (this.aiDrawerScrim) this.aiDrawerScrim.hidden = !(open && this._isNarrowLayout());
    if (this.aiDetailsCloseBtn) this.aiDetailsCloseBtn.hidden = !open;
  }

  /** True while the explicit clean-view chrome hiding is active. */
  _cleanViewActive() {
    return Boolean(this.focusStage && this.focusStage.classList.contains("clean-view"));
  }

  /** Hide/reveal every overlay without moving the stage box or the scrubber. */
  _applyCleanView({ refit = true, focus = false } = {}) {
    const stage = this.focusStage;
    if (!stage) return;
    const on = Boolean(this.focusPrefs && this.focusPrefs.cleanView);
    const wasActive = stage.classList.contains("clean-view");
    stage.classList.toggle("clean-view", on);
    if (this.cleanViewExitBtn) this.cleanViewExitBtn.hidden = !on;
    this._syncRevealControls();
    if (this.cleanViewToggle) {
      this.cleanViewToggle.setAttribute("aria-pressed", String(on));
      this.cleanViewToggle.title = on
        ? "Show every control again"
        : "Hide all controls for an unobstructed view";
      this.cleanViewToggle.textContent = on ? "🫥 On" : "🫥 Off";
    }
    if (on) {
      // The hidden bar is inert, so Tab can never enter invisible controls.
      this.setControlsVisible(false);
      this.disarmControlsIdleTimer();
    } else if (wasActive) {
      this.setControlsVisible(true);
    }
    if (focus) {
      if (on && this.cleanViewExitBtn) this.cleanViewExitBtn.focus();
      else if (!on && this.displayMenuBtn) this.displayMenuBtn.focus();
    }
    if (refit && wasActive !== on) this.fitFocusStage();
  }

  /** Merge, persist and immediately apply one or more focus preferences. */
  updateFocusPreferences(partial) {
    this.focusPrefs = Object.assign({}, this.focusPrefs || {}, partial);
    if (Object.prototype.hasOwnProperty.call(partial, "acousticMode")) {
      this._acousticUserOverridden = true;
      try {
        localStorage.setItem("lookout_acoustic_user_override", "1");
      } catch (_) {}
    }
    // Derived compatibility value: with one 3-state control, "overlay" is the
    // only pinned state. Kept in storage so older sessions still read cleanly.
    this.focusPrefs.acousticPinned = this.focusPrefs.acousticMode === "overlay";
    try {
      localStorage.setItem(
        "lookout_focus_controls_overlay",
        this.focusPrefs.controlsOverlay ? "1" : "0"
      );
      localStorage.setItem("lookout_acoustic_mode", this.focusPrefs.acousticMode);
      localStorage.setItem(
        "lookout_acoustic_pinned",
        this.focusPrefs.acousticPinned ? "1" : "0"
      );
      localStorage.setItem(
        "lookout_events_collapsed",
        this.focusPrefs.eventsCollapsed ? "1" : "0"
      );
      localStorage.setItem(
        "lookout_display_ai_details",
        this.focusPrefs.aiDetailsVisible ? "1" : "0"
      );
      localStorage.setItem(
        "lookout_display_clock_pinned",
        this.focusPrefs.clockPinned ? "1" : "0"
      );
      localStorage.setItem("lookout_clean_view", this.focusPrefs.cleanView ? "1" : "0");
    } catch (_) {}
    this.applyFocusPreferences();
  }

  // --- Context-aware, auto-hiding player controls --------------------------

  /** The same bar serves live and event media; only the relevant groups show. */
  setPlayerMode(mode) {
    if (!this.focusControlOverlay) return;
    this.focusControlOverlay.setAttribute("data-mode", mode === "event" ? "event" : "live");
    if (this.playerController) {
      this.playerController.setMode(mode === "event" ? "event" : "live");
      if (mode !== "event") {
        this.playerController.setSourceKind("live");
        this.resumeEventAudio();
      }
    }
    this._syncDisplayContext();
    this._applyAiDetailsVisibility();
    this._syncAiDetailsToggle();
    this.updateTimeReadout();
    this.updatePlayerButtons();
    this._syncControlBarScrollable();
  }

  _activeVideo() {
    if (this.viewMode !== "focus") return null;
    if (!this.playerVideo || this.playerVideo.style.display === "none") return null;
    return this.playerVideo;
  }

  /** True only when the focus view has real media that pause/mute can act on.
   *  A Ring/Wyze snapshot fallback has no frames, so controls must be disabled. */
  _focusMediaAvailable() {
    if (this.currentEventItem) {
      if (this.eventPlayer && typeof this.eventPlayer.isSnapshotOnly === "function") {
        if (this.eventPlayer.isSnapshotOnly()) return false;
      }
      const video = this.playerVideo;
      return Boolean(
        video && video.style.display !== "none" && (video.videoWidth > 0 || video.currentTime > 0)
      );
    }
    if (this.activeCamera && this.livePlayer && typeof this.livePlayer.hasPlayableMedia === "function") {
      return this.livePlayer.hasPlayableMedia();
    }
    return false;
  }

  isPlayerPlaying() {
    const video = this._activeVideo();
    if (!video || video.paused || video.ended) return false;
    if (
      this.currentEventItem &&
      this.eventPlayer &&
      typeof this.eventPlayer.isSnapshotOnly === "function" &&
      this.eventPlayer.isSnapshotOnly()
    ) {
      return false;
    }
    return true;
  }

  _controlHasFocus() {
    const active = document.activeElement;
    return Boolean(
      active && this.focusControlOverlay && this.focusControlOverlay.contains(active)
    );
  }

  /** True while the focus stage is honestly showing the snapshot fallback. */
  _snapshotFallbackVisible() {
    return Boolean(
      this.viewMode === "focus" &&
        this.snapshotOverlay &&
        this.snapshotOverlay.style.display !== "none"
    );
  }

  /** Idle auto-hide is allowed while media is playing (or a still snapshot
   *  fallback is shown) and neither focus nor hover is inside the control bar.
   *  The snapshot fallback is revealed on demand through the dedicated reveal
   *  affordance, so it can hide again on the idle timer. */
  _autoHideAllowed() {
    return (
      (this.isPlayerPlaying() || this._snapshotFallbackVisible()) &&
      !this.controlsFocusWithin &&
      !this.controlsHover &&
      !this.displayMenuOpen &&
      !this._controlHasFocus()
    );
  }

  /** Keep the always-actionable reveal affordance in sync with the bar. It is
   *  never inside the (possibly inert) control bar and sits at the bottom edge
   *  so it can never cover the frame's top border. */
  _syncRevealControls() {
    const button = this.revealControlsBtn;
    if (!button) return;
    const show =
      this.viewMode === "focus" && !this.controlsVisible && !this._cleanViewActive();
    button.hidden = !show;
  }

  /** Mark the bar when its controls overflow so the fade affordance appears. */
  _syncControlBarScrollable() {
    const el = this.controlBarScroll;
    if (!el) return;
    const scrollable = el.scrollWidth > el.clientWidth + 2;
    el.dataset.scrollable = scrollable ? "true" : "false";
    if (!scrollable && el.scrollLeft !== 0) el.scrollLeft = 0;
  }

  setControlsVisible(visible) {
    this.controlsVisible = Boolean(visible);
    if (!this.focusControlOverlay) return;
    this.focusControlOverlay.classList.toggle("controls-hidden", !this.controlsVisible);
    this.focusControlOverlay.setAttribute("aria-hidden", String(!this.controlsVisible));
    if ("inert" in this.focusControlOverlay) {
      this.focusControlOverlay.inert = !this.controlsVisible;
    }
    if (!this.controlsVisible) {
      // A hidden bar never keeps a popover hanging in mid-air.
      this._hideDisplayMenu();
      this.disarmControlsIdleTimer();
    }
    this._syncRevealControls();
  }

  disarmControlsIdleTimer() {
    if (this.controlsIdleTimer) {
      clearTimeout(this.controlsIdleTimer);
      this.controlsIdleTimer = null;
    }
  }

  armControlsIdleTimer() {
    this.disarmControlsIdleTimer();
    if (!this._autoHideAllowed()) return;
    this.controlsIdleTimer = setTimeout(() => {
      this.controlsIdleTimer = null;
      if (this._autoHideAllowed()) this.setControlsVisible(false);
    }, 3000);
  }

  revealControls() {
    // Clean view is explicit: pointer movement must not resurrect the bar.
    if (this._cleanViewActive()) return;
    if (!this.controlsVisible) this.setControlsVisible(true);
    this.armControlsIdleTimer();
  }

  /** Tap/click on the video surface toggles the bar. Clicks inside the bar
   *  never hide it - they only reset the idle timer. */
  toggleControls() {
    if (!this.focusControlOverlay) return;
    if (this._cleanViewActive()) {
      this.updateFocusPreferences({ cleanView: false });
      return;
    }
    if (this.focusControlOverlay.classList.contains("controls-hidden")) {
      this.revealControls();
    } else {
      this.setControlsVisible(false);
    }
  }

  // --- Unified Display popover -----------------------------------------------

  _hideDisplayMenu() {
    if (this.displayMenu) this.displayMenu.hidden = true;
    if (this.displayMenuBtn) this.displayMenuBtn.setAttribute("aria-expanded", "false");
    this.displayMenuOpen = false;
  }

  openDisplayMenu() {
    if (!this.displayMenu || !this.displayMenuBtn) return;
    this._syncDisplayContext();
    this.displayMenu.hidden = false;
    this.displayMenuBtn.setAttribute("aria-expanded", "true");
    this.displayMenuOpen = true;
    // Focus inside the menu (and displayMenuOpen itself) blocks auto-hide.
    this.revealControls();
    this.disarmControlsIdleTimer();
    const first = this.displayMenu.querySelector(
      ".display-menu-row:not([hidden]) button:not(:disabled)"
    );
    if (first) first.focus();
  }

  closeDisplayMenu({ returnFocus = false, rearm = true } = {}) {
    if (!this.displayMenuOpen) return;
    this._hideDisplayMenu();
    if (returnFocus && this.displayMenuBtn) this.displayMenuBtn.focus();
    if (rearm) this.armControlsIdleTimer();
  }

  toggleDisplayMenu() {
    if (this.displayMenuOpen) this.closeDisplayMenu({ returnFocus: true });
    else this.openDisplayMenu();
  }

  bindDisplayMenu() {
    if (this.displayMenuBtn) {
      this.displayMenuBtn.addEventListener("click", () => this.toggleDisplayMenu());
    }
    if (this.displayMenu) {
      // Clicking a control keeps the popover open so several settings can be
      // adjusted in one visit.
      this.displayMenu.addEventListener("click", () => this.disarmControlsIdleTimer());
    }
    document.addEventListener("keydown", (event) => {
      if (!this.displayMenuOpen) return;
      if (event.key === "Escape") {
        event.preventDefault();
        this.closeDisplayMenu({ returnFocus: true });
      }
    });
    document.addEventListener("pointerdown", (event) => {
      if (!this.displayMenuOpen) return;
      const target = event.target;
      if (
        this.displayMenu &&
        this.displayMenu.contains(target)
      ) {
        return;
      }
      if (this.displayMenuBtn && this.displayMenuBtn.contains(target)) return;
      this.closeDisplayMenu();
    });
  }

  // --- Pinnable time readout -------------------------------------------------

  /** Set a readout span's value while preserving its (possibly CSS-hidden)
   *  label element for the accessible/deterministic text contract. */
  _setReadoutText(element, text) {
    if (!element) return;
    const value = element.querySelector(".readout-value");
    if (value) value.textContent = text;
    else element.textContent = text;
  }

  /** Clock ticks once per second; event details follow the selected event. */
  updateTimeReadout() {
    if (!this.focusTimeReadout) return;
    const now = new Date();
    const clockOptions = {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    };
    const homeZone = getDisplayTimezone();
    const localClock = formatInBrowserZone(now, clockOptions);
    this._setReadoutText(this.focusClockLocal, localClock);
    if (this.focusClockHome) {
      if (homeZone) {
        this.focusClockHome.hidden = false;
        this._setReadoutText(
          this.focusClockHome,
          formatInDisplayZone(now, clockOptions)
        );
      } else {
        this.focusClockHome.hidden = true;
        this._setReadoutText(this.focusClockHome, "");
      }
    }
    this.focusTimeReadout.title = homeZone
      ? `Browser local time: ${formatInBrowserZone(now, {
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
          ...clockOptions,
        })} · Home ${homeZone}: ${formatInDisplayZone(now, {
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
          ...clockOptions,
        })}`
      : formatLocalClockTitle(now) || `Browser local time: ${localClock}`;

    const item = this._displayModeIsEvent() ? this.currentEventItem : null;
    if (this.focusEventTime) {
      if (item && item.timestamp) {
        // Compact bar widths keep only the clock part of the timestamp; the
        // full date/time remains in the tooltip and on wider layouts.
        const options = window.innerWidth <= 960
          ? { hour: "numeric", minute: "2-digit" }
          : undefined;
        const info = eventTimeWithLocalHint(item.timestamp, options);
        this.focusEventTime.hidden = false;
        this._setReadoutText(this.focusEventTime, info.primary);
        this.focusEventTime.title = info.localTitle || "";
      } else {
        this.focusEventTime.hidden = true;
        this._setReadoutText(this.focusEventTime, "");
        this.focusEventTime.removeAttribute("title");
      }
    }
    if (this.focusEventAge) {
      if (item && item.timestamp && this.timeline) {
        this.focusEventAge.hidden = false;
        this.focusEventAge.textContent = this.timeline.formatRelativeTime(item.timestamp);
      } else {
        this.focusEventAge.hidden = true;
        this.focusEventAge.textContent = "";
      }
    }
  }

  bindTimeReadout() {
    this.updateTimeReadout();
    if (this._timeReadoutTimer) return;
    this._timeReadoutTimer = setInterval(() => this.updateTimeReadout(), 1000);
  }

  bindControlAutoHide() {
    const stage = this.focusStage;
    const overlay = this.focusControlOverlay;
    if (stage) {
      stage.addEventListener("pointermove", () => {
        if (this.viewMode === "focus") this.revealControls();
      });
      stage.addEventListener("focusin", () => {
        if (this.viewMode !== "focus") return;
        // Focusing the reveal affordance itself must not reveal (and hide) it
        // before the user can activate it. Activating it is what reveals.
        if (this.revealControlsBtn && document.activeElement === this.revealControlsBtn) {
          return;
        }
        this.controlsFocusWithin = Boolean(overlay && overlay.contains(document.activeElement));
        this.revealControls();
        if (this.controlsFocusWithin) this.disarmControlsIdleTimer();
      });
      stage.addEventListener("focusout", () => {
        // relatedTarget is resolved after the event, so defer the re-check.
        Promise.resolve().then(() => {
          this.controlsFocusWithin = Boolean(overlay && overlay.contains(document.activeElement));
          if (this.controlsFocusWithin) this.disarmControlsIdleTimer();
          else this.armControlsIdleTimer();
        });
      });
    }
    // Tapping/clicking the stage anywhere that is not an action reveals the
    // bar. This keeps a still snapshot's controls reachable even when its
    // decorative overlay is pointer-events:none and swallows nothing.
    if (stage) {
      stage.addEventListener("click", (event) => {
        if (this.viewMode !== "focus" || this._cleanViewActive()) return;
        const target = event.target;
        if (
          target &&
          target.closest &&
          target.closest("button, a[href], input, select, textarea, [role='button']")
        ) {
          return;
        }
        if (!this.controlsVisible) this.revealControls();
      });
    }
    if (this.videoSurface) {
      this.videoSurface.addEventListener("click", (event) => {
        if (this.viewMode !== "focus") return;
        event.stopPropagation();
        // Clicking the stage or the media element hands keyboard ownership to
        // the surface without toggling playback.
        if (event.target === this.videoSurface || event.target === this.playerVideo) {
          if (typeof this.videoSurface.focus === "function") this.videoSurface.focus();
        }
        // Clean view keeps its explicit exit-on-tap behavior.
        if (this._cleanViewActive()) {
          this.toggleControls();
          return;
        }
        // A tap while the bar is hidden is always a reveal; a visible bar
        // keeps the established toggle behavior.
        if (!this.controlsVisible) {
          this.revealControls();
          return;
        }
        this.toggleControls();
      });
    }
    if (this.revealControlsBtn) {
      this.revealControlsBtn.addEventListener("click", (event) => {
        this.revealControls();
        // A keyboard activation hands focus to the now-visible bar so the
        // controls are immediately reachable; a pointer click keeps its place.
        if (event.detail === 0) {
          const first = this.focusControlOverlay
            ? this.focusControlOverlay.querySelector("button:not(:disabled)")
            : null;
          if (first) first.focus();
        }
      });
    }
    if (overlay) {
      overlay.addEventListener("click", () => this.revealControls());
      overlay.addEventListener("pointerenter", () => {
        this.controlsHover = true;
        this.revealControls();
        this.disarmControlsIdleTimer();
      });
      overlay.addEventListener("pointerleave", () => {
        this.controlsHover = false;
        this.armControlsIdleTimer();
      });
    }
    document.addEventListener("keydown", (event) => this._handleSpaceKey(event));
    document.addEventListener("keydown", (event) => this._handleCleanViewKey(event));
  }

  _bindNarrowAcousticDefault() {
    if (typeof window.matchMedia !== "function") return;
    const query = window.matchMedia("(max-width: 640px)");
    if (!query || !query.addEventListener) return;
    query.addEventListener("change", () => {
      if (this._acousticUserOverridden) return;
      this.focusPrefs.acousticMode = query.matches ? "overlay" : "below";
      this.focusPrefs.acousticPinned = query.matches;
      this.applyFocusPreferences();
    });
  }

  // --- Session-only pause / mute -------------------------------------------

  toggleGlobalPaused() {
    if (!this.liveGrid || this.globalPauseUnavailable) return;
    this.liveGrid.setGlobalPaused(!this.liveGrid.globalPaused);
    this.updateGlobalPauseButton();
    this.applyLivePauseState();
  }

  updateGlobalPauseButton() {
    const btn = this.globalPauseBtn;
    if (!btn || !this.liveGrid) return;
    const paused = this.liveGrid.globalPaused;
    const label = paused ? "Resume Live" : "Pause Live";
    // No camera currently has playable live media (e.g. all tiles are in
    // snapshot fallback): the global pause must not pretend to do anything.
    const hasPlayable =
      Boolean(this.currentEventItem) ||
      (typeof this.liveGrid.hasPlayableCamera === "function" && this.liveGrid.hasPlayableCamera());
    this.globalPauseUnavailable = !hasPlayable;
    btn.disabled = !hasPlayable;
    btn.setAttribute("aria-disabled", String(!hasPlayable));
    btn.setAttribute("aria-pressed", String(paused));
    btn.setAttribute("aria-label", label);
    btn.title = hasPlayable ? label : liveUnavailableControlTitle();
    btn.dataset.icon = paused ? "▶" : "⏸";
    btn.textContent = paused ? "▶ Resume Live" : "⏸ Pause Live";
  }

  toggleCameraPaused(cameraId) {
    if (!cameraId || !this.liveGrid) return;
    this.liveGrid.setPaused(cameraId, !this.liveGrid.isPaused(cameraId));
    this.applyLivePauseState();
  }

  applyLivePauseState() {
    if (!this.activeCamera || this.currentEventItem) return;
    if (this.livePlayer) {
      this.livePlayer.setPaused(this.liveGrid.isPaused(this.activeCamera.id));
      this.livePlayer.setMuted(this.liveGrid.isMuted(this.activeCamera.id));
    }
    this.updatePlayerButtons();
  }

  togglePlayerPaused() {
    if (!this._focusMediaAvailable()) return;
    if (this.currentEventItem) {
      this.eventPaused = !this.eventPaused;
      this.eventPlayer.setPaused(this.eventPaused);
    } else if (this.activeCamera) {
      this.toggleCameraPaused(this.activeCamera.id);
    }
    this.updatePlayerButtons();
    this.revealControls();
  }

  togglePlayerMuted() {
    if (!this._focusMediaAvailable()) return;
    if (this.currentEventItem) {
      const cameraId = this.currentEventItem.camera_id;
      this.eventMuted = !this.eventMutedByCamera.get(cameraId);
      this.eventMutedByCamera.set(cameraId, this.eventMuted);
      this.eventPlayer.setMuted(this.eventMuted);
    } else if (this.activeCamera) {
      const id = this.activeCamera.id;
      this.liveGrid.setMuted(id, !this.liveGrid.isMuted(id));
      this.livePlayer.setMuted(this.liveGrid.isMuted(id));
    }
    this.updatePlayerButtons();
    this.revealControls();
  }

  updatePlayerButtons() {
    const isEvent = Boolean(this.currentEventItem);
    let paused = this.eventPaused;
    let muted = this.eventMuted;
    if (!isEvent && this.activeCamera && this.liveGrid) {
      paused = this.liveGrid.isPaused(this.activeCamera.id);
      muted = this.liveGrid.isMuted(this.activeCamera.id);
    }
    // Snapshot fallback / no media: keep the buttons visible but disabled so
    // they never flip state with nothing to pause or mute.
    const playable = this._focusMediaAvailable();
    const disabledTitle = liveUnavailableControlTitle();
    if (this.playerPauseBtn) {
      this.playerPauseBtn.disabled = !playable;
      this.playerPauseBtn.setAttribute("aria-disabled", String(!playable));
    }
    if (this.playerMuteBtn) {
      this.playerMuteBtn.disabled = !playable;
      this.playerMuteBtn.setAttribute("aria-disabled", String(!playable));
    }
    if (this.playerPauseBtn) {
      const label = paused ? "Resume video" : "Pause video";
      this.playerPauseBtn.setAttribute("aria-pressed", String(paused));
      this.playerPauseBtn.setAttribute("aria-label", label);
      this.playerPauseBtn.title = playable ? label : disabledTitle;
      this.playerPauseBtn.dataset.icon = paused ? "▶" : "⏸";
      this.playerPauseBtn.textContent = paused ? "▶ Resume" : "⏸ Pause";
    }
    if (this.playerMuteBtn) {
      const label = muted ? "Unmute video" : "Mute video";
      this.playerMuteBtn.setAttribute("aria-pressed", String(muted));
      this.playerMuteBtn.setAttribute("aria-label", label);
      this.playerMuteBtn.title = playable ? label : disabledTitle;
      this.playerMuteBtn.dataset.icon = muted ? "🔇" : "🔊";
      this.playerMuteBtn.textContent = muted ? "🔇 Muted" : "🔊 Sound";
    }
    const recorded = this.playerController ? this.playerController.isRecorded() : isEvent;
    const recordedPlayable = Boolean(recorded && playable);
    if (this.playerSeekEl) {
      this.playerSeekEl.setAttribute("aria-disabled", String(!recordedPlayable));
    }
    if (this.downloadBtn) {
      this.downloadBtn.setAttribute("aria-disabled", String(!recordedPlayable));
    }
  }

  /** Space toggles the focused player/tile, never a focused interactive control. */
  _handleSpaceKey(event) {
    if (event.code !== "Space" && event.key !== " ") return;
    const active = document.activeElement;
    if (
      active &&
      active.closest &&
      active.closest(
        "button, input, select, textarea, a[href], [contenteditable='true'], [role='button']"
      )
    ) {
      return;
    }
    const tile = active && active.closest ? active.closest(".camera-grid-tile") : null;
    if (tile && this.viewMode === "grid") {
      event.preventDefault();
      this.toggleCameraPaused(tile.dataset.cameraId);
      return;
    }
    const surface =
      active && active.closest ? active.closest("#video-surface, .video-container") : null;
    if (surface && this.viewMode === "focus") {
      event.preventDefault();
      this.togglePlayerPaused();
    }
  }

  /** True while a modal/dialog layer is open. Global viewer shortcuts must
   *  never fire underneath it (the modal owns Escape and every printable key). */
  _modalOpen() {
    const dialogs = document.querySelectorAll(
      "[role='dialog'][aria-modal='true'], dialog[open], .modal-backdrop.open"
    );
    return Array.from(dialogs).some((dialog) => {
      if (dialog.hidden) return false;
      return (
        dialog.open === true ||
        dialog.classList.contains("open") ||
        dialog.style.display === "flex"
      );
    });
  }

  /** Esc leaves clean view / closes the phone drawer; `c` toggles clean view.
   *  Never steals keys from inputs, editable content, an open modal, or
   *  modifier shortcuts. */
  _handleCleanViewKey(event) {
    if (this.viewMode !== "focus") return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (this._modalOpen()) return;
    const active = document.activeElement;
    if (
      active &&
      (active.isContentEditable ||
        (active.closest &&
          active.closest("input, textarea, select, [contenteditable='true']")))
    ) {
      return;
    }
    if (event.key === "Escape") {
      if (this._cleanViewActive()) {
        event.preventDefault();
        this.updateFocusPreferences({ cleanView: false });
        this._applyCleanView({ focus: true });
        return;
      }
      const drawerOpen = Boolean(
        this.aiDetailsCard &&
          this.aiDetailsCard.style.display !== "none" &&
          !this.aiDetailsCard.classList.contains("ai-details-hidden")
      );
      if (drawerOpen && this._isNarrowLayout()) {
        event.preventDefault();
        this.updateFocusPreferences({ aiDetailsVisible: false });
        if (this.displayMenuBtn) this.displayMenuBtn.focus();
      }
      return;
    }
    if (event.key === "c" || event.key === "C") {
      event.preventDefault();
      const on = !this._cleanViewActive();
      this.updateFocusPreferences({ cleanView: on });
      this._applyCleanView({ focus: true });
    }
  }

  bindGlobalEvents() {
    this.restoreFocusPreferences();
    this.bindControlAutoHide();
    this.bindDisplayMenu();
    this.bindTimeReadout();
    this._bindNarrowAcousticDefault();
    this._syncViewModeAffordances();

    if (this.correctedOnlyToggle) {
      this.correctedOnlyToggle.checked = this.correctedOnly;
      this.correctedOnlyToggle.addEventListener("change", () => {
        this.correctedOnly = Boolean(this.correctedOnlyToggle.checked);
        this.connectSse();
        this.fetchEvents();
      });
    }

    if (this.viewGridBtn) {
      this.viewGridBtn.addEventListener("click", () => this.switchToGrid());
    }

    if (this.viewFocusBtn) {
      this.viewFocusBtn.addEventListener("click", () => this.switchToFocus());
    }

    if (this.backToGridBtn) {
      this.backToGridBtn.addEventListener("click", () => this.switchToGrid());
    }
    if (this.focusSettingsBtn) {
      this.focusSettingsBtn.addEventListener("click", () => {
        if (this.activeCamera) this.openCameraSettings(this.activeCamera);
      });
    }
    const brandHome = document.getElementById("brand-home-link");
    if (brandHome) {
      brandHome.addEventListener("click", (e) => { e.preventDefault(); this.switchToGrid(); });
    }

    if (this.fullscreenBtn) {
      this.fullscreenBtn.addEventListener("click", () => this.toggleFullscreen());
    }
    if (this.maximizeBtn) {
      this.maximizeBtn.addEventListener("click", () => this.toggleMaximize());
    }

    if (this.globalPauseBtn) {
      this.globalPauseBtn.addEventListener("click", () => this.toggleGlobalPaused());
    }
    if (this.playerPauseBtn) {
      this.playerPauseBtn.addEventListener("click", () => this.togglePlayerPaused());
    }
    if (this.playerMuteBtn) {
      this.playerMuteBtn.addEventListener("click", () => this.togglePlayerMuted());
    }
    if (this.videoSurface) {
      this.videoSurface.addEventListener("keydown", (event) =>
        this.playerController.handleNavigationKey(event)
      );
    }
    // Media can become (un)playable after the state setters ran; re-evaluate
    // the pause/mute enabled state whenever the shared video element changes
    // readiness. The single element binds exactly once.
    if (this.playerVideo) {
      ["playing", "loadeddata", "error", "emptied"].forEach((name) => {
        this.playerVideo.addEventListener(name, () => this.updatePlayerButtons());
      });
    }
    this.updateGlobalPauseButton();
    this.updatePlayerButtons();

    // One 3-state acoustic control: Overlay / Below / Hidden. Selecting a
    // mode applies immediately, persists, and mirrors into Settings.
    this.acousticModeButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.mode;
        if (mode !== "overlay" && mode !== "below" && mode !== "hidden") return;
        this.updateFocusPreferences({ acousticMode: mode });
      });
    });

    // Keep the focus stage inside the viewport as chrome wraps/resizes and
    // when entering or leaving native fullscreen.
    window.addEventListener("resize", () => this.fitFocusStage());
    document.addEventListener("fullscreenchange", () => this.fitFocusStage());
    // Dynamic browser toolbars shrink innerHeight late; visualViewport is the
    // honest height when it exists.
    if (window.visualViewport) {
      window.visualViewport.addEventListener("resize", () => this.fitFocusStage());
    }

    // A vertical wheel over the overflowing control bar reaches the clipped
    // controls instead of scrolling the page underneath it.
    if (this.controlBarScroll) {
      this.controlBarScroll.addEventListener(
        "wheel",
        (event) => {
          const el = this.controlBarScroll;
          if (!el || el.scrollWidth <= el.clientWidth + 2) return;
          const delta = event.deltaY !== 0 ? event.deltaY : event.deltaX;
          if (!delta) return;
          event.preventDefault();
          el.scrollLeft += delta;
        },
        { passive: false }
      );
    }
    this._syncControlBarScrollable();

    // Camera settings modal handlers
    if (this.csCloseBtn) {
      this.csCloseBtn.addEventListener("click", () => this.closeCameraSettings());
    }
    if (this.csCancelBtn) {
      this.csCancelBtn.addEventListener("click", () => this.closeCameraSettings());
    }
    if (this.csSaveBtn) {
      this.csSaveBtn.addEventListener("click", () => this.saveCameraSettings());
    }
    if (this.csRemoveBtn) {
      this.csRemoveBtn.addEventListener("click", async () => {
        if (!this.currentSettingsCamera) return;
        const removed = await this.removeCamera(this.currentSettingsCamera);
        if (removed) this.closeCameraSettings();
      });
    }
    if (this.csReauthBtn) {
      this.csReauthBtn.addEventListener("click", () => {
        if (this.currentSettingsCamera) this.reauthenticateCamera(this.currentSettingsCamera);
      });
    }
    if (this.csCamQuietAddWindow) {
      this.csCamQuietAddWindow.addEventListener("click", () => {
        if (this.csCamQuietHoursInherit) this.csCamQuietHoursInherit.checked = false;
        this._syncCsQuietOverrideUi();
        appendQuietWindow(this.csCamQuietWindows, {});
      });
    }
    if (this.csCamQuietHoursInherit) {
      this.csCamQuietHoursInherit.addEventListener("change", () => {
        this._syncCsQuietOverrideUi();
      });
    }
    if (this.cameraSettingsModal) {
      this.cameraSettingsModal.addEventListener("click", (e) => {
        if (e.target === this.cameraSettingsModal) this.closeCameraSettings();
      });
    }

    if (this.returnToLiveBtn) {
      this.returnToLiveBtn.addEventListener("click", () => this.returnToLive());
    }

    if (this.startLiveBtn) {
      this.startLiveBtn.addEventListener("click", () => {
        // A user Retry click always gets a fresh bounded attempt budget.
        this.livePlayer.liveAttempts = 0;
        this.livePlayer.startLive();
      });
    }

    if (this.openSettingsBtn) {
      this.openSettingsBtn.addEventListener("click", () => {
        this.settingsModal.open();
      });
    }

    // Collapsible events panel. The collapsed state is one of the persisted
    // focus-view preferences, shared with the Settings modal checkbox. The
    // button now lives in the unified Display popover but keeps its ID.
    if (this.eventsToggle) {
      this.eventsToggle.addEventListener("click", () => {
        this.updateFocusPreferences({
          eventsCollapsed: !this.focusPrefs.eventsCollapsed,
        });
      });
    }

    if (this.displayAiDetailsToggle) {
      this.displayAiDetailsToggle.addEventListener("click", () => {
        if (this.displayAiDetailsToggle.disabled || !this._displayModeIsEvent()) return;
        this.updateFocusPreferences({
          aiDetailsVisible: !this.focusPrefs.aiDetailsVisible,
        });
      });
    }

    if (this.displayClockPinToggle) {
      this.displayClockPinToggle.addEventListener("click", () => {
        this.updateFocusPreferences({ clockPinned: !this.focusPrefs.clockPinned });
      });
    }

    // Explicit clean view: the menu closes itself, the bar goes inert, and the
    // exit affordance takes focus so keyboard users are never stranded.
    if (this.cleanViewToggle) {
      this.cleanViewToggle.addEventListener("click", () => {
        const on = !(this.focusPrefs && this.focusPrefs.cleanView);
        this.closeDisplayMenu({ returnFocus: false, rearm: false });
        this.updateFocusPreferences({ cleanView: on });
        this._applyCleanView({ focus: true });
      });
    }
    if (this.cleanViewExitBtn) {
      this.cleanViewExitBtn.addEventListener("click", () => {
        this.updateFocusPreferences({ cleanView: false });
        this._applyCleanView({ focus: true });
      });
    }

    // The AI drawer closes through the same single source of truth as the
    // Display toggle: the persisted "AI details visible" preference.
    if (this.aiDetailsCloseBtn) {
      this.aiDetailsCloseBtn.addEventListener("click", () => {
        this.updateFocusPreferences({ aiDetailsVisible: false });
        if (this.displayMenuBtn) this.displayMenuBtn.focus();
      });
    }
    if (this.aiDrawerScrim) {
      this.aiDrawerScrim.addEventListener("click", () => {
        this.updateFocusPreferences({ aiDetailsVisible: false });
        if (this.displayMenuBtn) this.displayMenuBtn.focus();
      });
    }

    // Narrow layouts: jump straight to events instead of scrolling past every tile.
    if (this.jumpToEventsBtn) {
      this.jumpToEventsBtn.addEventListener("click", () => {
        const aside = this.timelineAside || document.querySelector(".timeline-section");
        if (!aside) return;
        if (this.focusPrefs.eventsCollapsed) {
          this.updateFocusPreferences({ eventsCollapsed: false });
        }
        aside.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    }

    // Fluid events drawer: drag the separator or use ArrowLeft/ArrowRight.
    if (this.eventsResizeHandle && this.viewerMain) {
      const clampPanelWidth = (px) => {
        const max = Math.min(900, window.innerWidth * 0.6);
        return Math.max(280, Math.min(max, px));
      };
      const setPanelWidth = (px) => {
        const width = Math.round(clampPanelWidth(px));
        this.viewerMain.style.setProperty("--events-panel-width", `${width}px`);
        if (this.eventsResizeHandle) {
          this.eventsResizeHandle.setAttribute("aria-valuenow", String(width));
          this.eventsResizeHandle.setAttribute("aria-valuetext", `${width} pixels`);
        }
      };
      let startX = 0;
      let startWidth = 0;

      this.eventsResizeHandle.addEventListener("pointerdown", (e) => {
        const aside = this.timelineAside || document.querySelector(".timeline-section");
        startX = e.clientX;
        startWidth = aside ? aside.getBoundingClientRect().width : 320;
        if (this.eventsResizeHandle.setPointerCapture) this.eventsResizeHandle.setPointerCapture(e.pointerId);
        e.preventDefault();
      });
      this.eventsResizeHandle.addEventListener("pointermove", (e) => {
        if (!this.eventsResizeHandle.hasPointerCapture || !this.eventsResizeHandle.hasPointerCapture(e.pointerId)) return;
        setPanelWidth(startWidth - (e.clientX - startX));
      });
      const endResize = (e) => {
        if (this.eventsResizeHandle.hasPointerCapture && this.eventsResizeHandle.hasPointerCapture(e.pointerId)) {
          this.eventsResizeHandle.releasePointerCapture(e.pointerId);
        }
        this.fitFocusStage();
      };
      this.eventsResizeHandle.addEventListener("pointerup", endResize);
      this.eventsResizeHandle.addEventListener("pointercancel", endResize);
      this.eventsResizeHandle.addEventListener("keydown", (e) => {
        if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
        e.preventDefault();
        const aside = this.timelineAside || document.querySelector(".timeline-section");
        const current = aside ? aside.getBoundingClientRect().width : 320;
        setPanelWidth(current + (e.key === "ArrowLeft" ? 16 : -16));
      });

      // Seed the separator's value from the measured panel so its first
      // announced value matches what is on screen. A collapsed panel is
      // measured at its full width, so leave the stored width untouched then.
      const initialAside = this.timelineAside || document.querySelector(".timeline-section");
      const initialWidth = initialAside ? initialAside.getBoundingClientRect().width : 0;
      if (!this.focusPrefs.eventsCollapsed && window.innerWidth > 960) {
        // Seed only the announced value; writing the CSS var here would pin the
        // inline width and stop the panel from tracking viewport resizes.
        const seededWidth = Math.round(clampPanelWidth(initialWidth || 380));
        this.eventsResizeHandle.setAttribute("aria-valuenow", String(seededWidth));
        this.eventsResizeHandle.setAttribute("aria-valuetext", `${seededWidth} pixels`);
      }
    }

    if (this.addCameraBtn) {
      this.addCameraBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (this.addCameraDropdown) {
          this.addCameraDropdown.classList.toggle("open");
        }
      });
    }

    // Dropdown items
    document.querySelectorAll(".add-camera-dropdown .dropdown-item").forEach((item) => {
      item.addEventListener("click", () => {
        const action = item.dataset.action;
        if (this.addCameraDropdown) this.addCameraDropdown.classList.remove("open");
        if (action === "camera") {
          // The menu item disappears with the dropdown, so the visible "+"
          // trigger is the control that can receive focus back on close.
          if (this.addCameraBtn) this.addCameraBtn.focus();
          this.openAddCameraModal();
        } else if (action === "provider") {
          // Route to settings modal integrations tab
          if (this.settingsModal) this.settingsModal.open();
        }
      });
    });

    // Close dropdown on outside click
    document.addEventListener("click", (e) => {
      if (this.addCameraDropdown && !e.target.closest(".add-camera-menu-wrapper")) {
        this.addCameraDropdown.classList.remove("open");
      }
    });

    // Modal handlers
    if (this.addCamClose) {
      this.addCamClose.addEventListener("click", () => this.closeAddCameraModal());
    }
    if (this.addCamCancel) {
      this.addCamCancel.addEventListener("click", () => this.closeAddCameraModal());
    }
    if (this.addCameraModal) {
      this.addCameraModal.addEventListener("click", (e) => {
        if (e.target === this.addCameraModal) this.closeAddCameraModal();
      });
    }
    if (this.addCamSubmit) {
      this.addCamSubmit.addEventListener("click", () => this.submitAddCamera());
    }
    if (this.addCamName) {
      this.addCamName.addEventListener("input", () => this.autoGenerateCamId());
    }
    if (this.addCamType) {
      this.addCamType.addEventListener("change", () => this.updateCamTypeFields());
    }

    // Playback control buttons
    const setSpeedPill = (btn, speed) => {
      [this.speed1x, this.speed15x, this.speed2x].forEach((b) => b?.classList.remove("active"));
      btn?.classList.add("active");
      this.playerController.setSpeed(speed);
    };

    if (this.speed1x) this.speed1x.addEventListener("click", () => setSpeedPill(this.speed1x, 1.0));
    if (this.speed15x) this.speed15x.addEventListener("click", () => setSpeedPill(this.speed15x, 1.5));
    if (this.speed2x) this.speed2x.addEventListener("click", () => setSpeedPill(this.speed2x, 2.0));

    if (this.loopToggle) {
      this.loopToggle.addEventListener("click", () => {
        const isLooping = this.playerController.toggleLoop();
        this.loopToggle.classList.toggle("active", isLooping);
      });
    }

    if (this.downloadBtn) {
      this.downloadBtn.addEventListener("click", () => {
        this.playerController.download();
      });
    }

    // Listen for cross-origin deep-link messages from Home Assistant parent window
    window.addEventListener("message", (e) => {
      if (e.data && e.data.type === "lookout:deep-link" && typeof e.data.search === "string") {
        this.checkDeepLink(e.data.search);
      } else if (e.data && e.data.type === "ha-set-camera" && e.data.camera) {
        this.checkDeepLink(`?camera_id=${encodeURIComponent(e.data.camera)}`);
      }
    });

    // Connection truth is browser truth: an offline event wins over any open
    // stream, and a pending deferred delete is committed before the page hides.
    window.addEventListener("offline", () => this.connectionState.wentOffline());
    window.addEventListener("online", () => this.connectionState.wentOnline());
    window.addEventListener("pagehide", () => this.eventActions.flush());
  }

  /** Mark the timeline stale whenever the feed is not actually Live. */
  _applyFeedState(state) {
    if (!this.timelineEl) return;
    const feedLive = state === "live";
    this.timelineEl.classList.toggle("is-stale", !feedLive);
  }

  /** Re-open the stream after the browser regains connectivity. */
  _reconnectFeed() {
    this.sseScopeKey = null;
    this.connectSse();
    this.fetchEvents();
  }

  returnToLive() {
    if (!this.activeCamera) return;
    this.currentEventItem = null;
    // Returning to live clears global and per-camera pause overrides.
    if (this.liveGrid) this.liveGrid.setGlobalPaused(false);
    this.eventPaused = false;
    this.eventMuted = false;
    if (this.livePlayer) this.livePlayer.setPaused(false);
    this.setPlayerMode("live");
    if (this.playerVideo) this.playerVideo.style.display = "block";
    this.updateGlobalPauseButton();
    this.setControlsVisible(true);
    if (this.eventPlayer) this.eventPlayer.stop();
    // Stop analysing the event clip; keep the Web Audio graph for reuse.
    this.acousticVis.stop();
    this.suspendEventAudio();
    const aiDetails = document.getElementById("focus-ai-details-card");
    if (aiDetails) aiDetails.style.display = "none";
    this._syncAiDrawer();
    if (this.returnToLiveBtn) this.returnToLiveBtn.style.display = "none";
    if (this.timeline) this.timeline.setSelectedEvent(null);
    if (this.zoomController) this.zoomController.resetZoom(false);
    this.switchToFocus(this.activeCamera, { autoStartLive: true, fetchTimeline: false });
  }

  /** Reflect the view mode in the Grid/Focus toggle: accent style + ARIA. */
  _syncViewModeAffordances() {
    const isGrid = this.viewMode === "grid";
    if (this.viewGridBtn) {
      this.viewGridBtn.classList.toggle("active", isGrid);
      this.viewGridBtn.setAttribute("aria-pressed", String(isGrid));
    }
    if (this.viewFocusBtn) {
      this.viewFocusBtn.classList.toggle("active", !isGrid);
      this.viewFocusBtn.setAttribute("aria-pressed", String(!isGrid));
    }
    if (this.gridDensityControls) this.gridDensityControls.hidden = !isGrid;
  }

  _bindTimelineTabs() {
    const tabs = [this.eventsTab, this.recordingsTab].filter(Boolean);
    if (tabs.length === 0) return;
    const activate = (tab) => {
      this._selectTimelineTab(tab === this.recordingsTab ? "recordings" : "events");
    };
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => activate(tab));
      tab.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        let nextIndex = index;
        if (event.key === "ArrowLeft") nextIndex = (index - 1 + tabs.length) % tabs.length;
        else if (event.key === "ArrowRight") nextIndex = (index + 1) % tabs.length;
        else if (event.key === "Home") nextIndex = 0;
        else if (event.key === "End") nextIndex = tabs.length - 1;
        const nextTab = tabs[nextIndex];
        if (nextTab && typeof nextTab.focus === "function") nextTab.focus();
        activate(nextTab);
      });
    });
  }

  _selectTimelineTab(name) {
    this.timelineTab = name === "recordings" ? "recordings" : "events";
    const showRecordings = this.timelineTab === "recordings";
    if (this.eventsTab) {
      this.eventsTab.classList.toggle("is-active", !showRecordings);
      this.eventsTab.setAttribute("aria-selected", String(!showRecordings));
      this.eventsTab.tabIndex = showRecordings ? -1 : 0;
    }
    if (this.recordingsTab) {
      this.recordingsTab.classList.toggle("is-active", showRecordings);
      this.recordingsTab.setAttribute("aria-selected", String(showRecordings));
      this.recordingsTab.tabIndex = showRecordings ? 0 : -1;
    }
    if (this.eventsPanel) this.eventsPanel.hidden = showRecordings;
    if (this.recordingsPanel) this.recordingsPanel.hidden = !showRecordings;
    if (this.correctedOnlyLabel) this.correctedOnlyLabel.hidden = showRecordings;
    if (showRecordings && this.recordingsBrowser) {
      const cameraId = this.activeCamera ? this.activeCamera.id : null;
      if (cameraId) {
        this.recordingsBrowser.setCamera(cameraId);
        this.recordingsBrowser.refreshCoverage(cameraId);
      } else {
        this.recordingsBrowser.render();
      }
    }
  }

  playRecordingSegment(segment) {
    if (!segment) return;
    if (this.recordingsBrowser) {
      this.recordingsBrowser.setSelectedSegment(segment.path || segment.media_uri || null);
    }
    return this._openRecordedPlayback(buildSegmentSource(segment, this.cameras), {
      fromRecording: true,
    });
  }

  /**
   * The scrubber lane follows the provider's recording capability: cameras that
   * cannot record continuously (Ring) get an events-only timeline, while
   * generic/Wyze cameras keep the continuous lane. Unknown capabilities default
   * to "continuous" so today's layout is preserved.
   */
  _scrubberLaneMode() {
    if (this.viewMode === "focus") {
      const cam = this.activeCamera;
      return cam && cam.continuous_recording_supported === false
        ? "events"
        : "continuous";
    }
    const cameras = (Array.isArray(this.cameras) ? this.cameras : []).filter(
      (cam) => cam && cam.enabled !== false
    );
    if (
      cameras.length > 0 &&
      cameras.every((cam) => cam.continuous_recording_supported === false)
    ) {
      return "events";
    }
    return "continuous";
  }

  _syncScrubberLaneMode() {
    if (!this.scrubber) return;
    this.scrubber.setLaneMode({ mode: this._scrubberLaneMode() });
  }

  setContinuousCoverage(payload) {
    this._continuousCoverage = payload || null;
    if (!payload) {
      this._continuousCoverageCamId = null;
      if (this.scrubber) this.scrubber.setCoverage(null);
      return;
    }
    const cameraId = payload.camera_id || (this.activeCamera ? this.activeCamera.id : null);
    this._continuousCoverageCamId = cameraId || null;
    if (this.viewMode !== "focus" || !this.scrubber) return;
    if (this._scrubberLaneMode() === "events") {
      this.scrubber.setCoverage(null);
      return;
    }
    const coverage = payload.coverage || {};
    const cam = this.cameras.find((item) => item.id === cameraId);
    this.scrubber.onSegmentSelect = (segment) => this.playRecordingSegment(segment);
    this.scrubber.onCoverageMiss = () => {};
    this.scrubber.setCoverage({
      supported: true,
      source: "continuous",
      cameraId,
      cameraName: (cam && (cam.name || cam.id)) || cameraId,
      day: payload.date,
      start: coverage.start || payload.day_start,
      end: coverage.end || payload.day_end,
      intervals: coverage.intervals || [],
      gaps: coverage.gaps || [],
      segments: payload.segments || [],
      inProgress: Boolean(coverage.in_progress),
    });
  }

  switchToGrid() {
    this.viewMode = "grid";
    this._syncViewModeAffordances();
    if (
      this.liveGrid &&
      this.liveGridContainer &&
      !this.liveGridContainer.querySelector(".camera-grid-tile")
    ) {
      // A single-camera start skipped the hidden grid; build it on first return.
      this.liveGrid.setCameras(this.cameras);
    }
    this._syncScrubberLaneMode();
    if (this.zoomController) this.zoomController.resetZoom(false);
    if (this.returnToLiveBtn) this.returnToLiveBtn.style.display = "none";
    const aiDetails = document.getElementById("focus-ai-details-card");
    if (aiDetails) aiDetails.style.display = "none";
    this._syncAiDrawer();
    if (this.liveGridSection) this.liveGridSection.style.display = "block";
    if (this.focusStage) this.focusStage.style.display = "none";
    this._syncRevealControls();
    if (this.viewerMain) this.viewerMain.style.display = "grid";
    this.cameraSwitcher.setMode("grid");
    this.livePlayer.stopLive();
    if (this.eventPlayer) {
      this.eventPlayer.stop();
    }
    this.acousticVis.stop();
    this.suspendEventAudio();
    this.setPlayerMode("live");
    this.hideSdCoverage();
    this.fetchEvents();
    // The Display popover is now header-anchored and available in Grid too, so
    // mirror the persisted view-state into it on every Grid entry.
    this.applyFocusPreferences();
  }

  switchToFocus(cam = null, { autoStartLive = true, fetchTimeline = true } = {}) {
    this.viewMode = "focus";
    this._syncViewModeAffordances();
    this.setPlayerMode(autoStartLive ? "live" : this.currentEventItem ? "event" : "live");
    if (this.zoomController) this.zoomController.resetZoom(false);
    if (this.liveGridSection) this.liveGridSection.style.display = "none";
    if (this.focusStage) this.focusStage.style.display = "flex";
    if (this.viewerMain) this.viewerMain.style.display = "grid";
    this.cameraSwitcher.setMode("focus");

    const targetCam =
      cam || this.activeCamera || (this.cameras.length > 0 ? this.cameras[0] : null);
    if (targetCam) {
      this.activeCamera = targetCam;
      this.cameraSwitcher.setActiveCamera(targetCam.id);
      this.livePlayer.setCamera(targetCam);
      if (this.captureController) {
        this.updateCaptureControls(
          targetCam.id,
          this.captureController.stateFor(targetCam.id)
        );
      }
      const isLiveRtc =
        targetCam.stream_mode === "live_rtc" ||
        targetCam.provider_badge === "wyze" ||
        targetCam.camera_type === "wyze" ||
        (targetCam.stream_mode !== "on_demand" &&
          targetCam.provider_badge !== "ring" &&
          targetCam.camera_type !== "ring");
      if (autoStartLive) {
        if (this.returnToLiveBtn) this.returnToLiveBtn.style.display = "none";
        const aiDetails = document.getElementById("focus-ai-details-card");
        if (aiDetails) aiDetails.style.display = "none";
        if (this.playerVideo) this.playerVideo.style.display = "none";
        const snapCard = document.getElementById("event-snapshot-card");
        if (snapCard) snapCard.style.display = "none";

        if (isLiveRtc) {
          if (this.snapshotOverlay) this.snapshotOverlay.style.display = "none";
          if (this.playerVideo) this.playerVideo.style.display = "block";
          this.livePlayer.startLive();
        } else {
          if (this.snapshotOverlay) this.snapshotOverlay.style.display = "flex";
          if (this.playerVideo) this.playerVideo.style.display = "none";
        }
      }
      if (fetchTimeline) {
        this.fetchEvents();
      }
      if (this.recordingsBrowser) {
        this.recordingsBrowser.setCamera(targetCam.id);
        this.recordingsBrowser.refreshCoverage(targetCam.id);
      }
    }
    // Coverage is a read-only snapshot for the focused camera; a null target
    // clears the lane. Switching to grid hides it again.
    this._syncScrubberLaneMode();
    this.loadSdCoverage(targetCam || null);
    // Mirror the effective per-camera pause state onto the focus player.
    this.applyLivePauseState();
    // A still snapshot fallback has nothing to pause or scrub: starting with
    // the bar over the frame is exactly the "top 43px is covered" complaint.
    // Live and event media keep the bar visible on entry; the dedicated reveal
    // affordance (bottom edge, never over the top border) brings it back.
    const stillSnapshot =
      autoStartLive && this._snapshotFallbackVisible() && !this.isPlayerPlaying();
    this.setControlsVisible(!stillSnapshot);
    // Re-apply saved layout preferences each time focus view is entered.
    this.applyFocusPreferences();
    this.fitFocusStage();
  }

  async loadSdCoverage(cam) {
    if (!this.scrubber) return;
    if (this._scrubberLaneMode() === "events") {
      this.scrubber.setCoverage(null);
      return;
    }
    if (cam && this._continuousCoverageCamId === cam.id) return;
    if (!cam || cam.sd_coverage_enabled !== true) {
      this.hideSdCoverage();
      return;
    }
    const seq = (this._sdCoverageSeq || 0) + 1;
    this._sdCoverageSeq = seq;
    const end = new Date();
    const start = new Date(end.getTime() - 24 * 60 * 60 * 1000);
    const params = new URLSearchParams({
      start: start.toISOString(),
      end: end.toISOString(),
    });
    try {
      const response = await fetch(
        resolveUrl(`/api/cameras/${encodeURIComponent(cam.id)}/sd_coverage?${params.toString()}`),
      );
      if (!response.ok) {
        this.hideSdCoverage();
        return;
      }
      const data = await response.json();
      if (this._sdCoverageSeq !== seq) return;
      if (!data || !data.supported) {
        this.scrubber.setCoverage(null);
        return;
      }
      this.scrubber.setCoverage({
        ...data,
        source: "sd_card",
        cameraName: cam.name || cam.id,
      });
    } catch (err) {
      if (this._sdCoverageSeq === seq) {
        this.hideSdCoverage();
      }
    }
  }

  hideSdCoverage() {
    this._sdCoverageSeq = (this._sdCoverageSeq || 0) + 1;
    this._continuousCoverageCamId = null;
    this._continuousCoverage = null;
    if (this.scrubber) this.scrubber.setCoverage(null);
  }

  /** Merge an updated event into the live timeline/list state. */
  _onEventUpdated(updated) {
    if (!updated || !updated.id) return;
    const index = Array.isArray(this.events)
      ? this.events.findIndex((item) => item && item.id === updated.id)
      : -1;
    if (index >= 0) {
      this.events[index] = updated;
    }
    if (this.currentEventItem && this.currentEventItem.id === updated.id) {
      this.currentEventItem = updated;
    }
    if (this.timeline) {
      if (typeof this.timeline.addEvent === "function") {
        this.timeline.addEvent(updated);
      } else if (typeof this.timeline.setEvents === "function") {
        this.timeline.setEvents(this.events || []);
      }
    }
  }

  async playEvent(
    eventItem,
    { openStory = false, fromRecording = false, openReview = false } = {},
  ) {
    return this._openRecordedPlayback(
      buildEventSource(eventItem, { kind: openStory ? "story" : "event" }),
      { openStory, fromRecording, openReview },
    );
  }

  /**
   * The one recorded entry point for event clips, Pass 2 stories, and
   * continuous-recording segments. The source descriptor decides the kind;
   * everything else (one element, one bar, one controller) is shared.
   */
  async _openRecordedPlayback(
    source,
    { openStory = false, fromRecording = false, openReview = false } = {},
  ) {
    const item = source.mediaItem;
    if (!fromRecording && this.recordingsBrowser) {
      this.recordingsBrowser.setSelectedSegment(null);
    }
    const cam = this.cameras.find((c) => c.id === item.camera_id) || {
      id: item.camera_id,
      name: item.camera_id,
    };
    const cameraChanged = !this.activeCamera || this.activeCamera.id !== cam.id;
    const modeChanged = this.viewMode !== "focus";
    this.activeCamera = cam;
    this.currentEventItem = item;
    this.eventPaused = false;
    this.eventMuted = Boolean(this.eventMutedByCamera.get(item.camera_id));
    this.setPlayerMode("event");
    this.updatePlayerButtons();

    if (this.zoomController) this.zoomController.resetZoom(false);
    this.switchToFocus(cam, { autoStartLive: false, fetchTimeline: false });
    this.livePlayer.stopLive();

    if (this.returnToLiveBtn) this.returnToLiveBtn.style.display = "inline-flex";

    if (this.snapshotOverlay) this.snapshotOverlay.style.display = "none";
    if (this.videoSurface && typeof this.videoSurface.focus === "function") {
      this.videoSurface.focus();
    }

    // Real Web Audio analysis of the playing video. Built once, on the user
    // gesture that selected this event; the graph is reused for later events.
    this.setupEventAudio();
    this.resumeEventAudio();
    this.playerController.setMode("event");
    this.playerController.setSourceKind(source.kind);
    this.eventPlayer.loadEvent(item);
    this.playerController.setSeekable(!this.eventPlayer.isSnapshotOnly());
    if (source.kind === "story") {
      this.eventPlayer.setStoryOpen(true, { focus: true });
    }
    if (openReview) {
      this.eventPlayer.openReviewPanel({ focus: "entity" });
    }
    this.eventPlayer.setMuted(this.eventMuted);
    this._applyAiDetailsVisibility();
    if (fromRecording && this.aiDetailsCard) {
      // A raw continuous segment has no AI detail payload; keeping the phone
      // drawer scrim up would block the coverage lane it was opened from.
      this.aiDetailsCard.classList.add("ai-details-hidden");
      this._syncAiDrawer();
    }

    if (cameraChanged || modeChanged) {
      await this.fetchEvents();
    }
    this.timeline.setSelectedEvent(item.id);
    if (this.timelineEl) {
      const selectedCard = this.timelineEl.querySelector(
        `.event-card[data-event-id="${item.id}"], .event-card[data-id="${item.id}"]`
      );
      if (selectedCard) {
        const containerRect = this.timelineEl.getBoundingClientRect();
        const cardRect = selectedCard.getBoundingClientRect();
        this.timelineEl.scrollTop += (cardRect.top - containerRect.top);
      }
    }
    // Prevent awkward scroll jumps down to the card; keep video player front and center
    window.scrollTo({ top: 0, behavior: "instant" });

    // The analyser (not event metadata) is now the only source of the VU and
    // waveform values.
    this.acousticVis.start();
    this.fitFocusStage();
    this._syncPlaybackLocation(source);
    return source;
  }

  /** Mirror the selected media into the URL so reloads/deep links stay exact. */
  _syncPlaybackLocation(source) {
    if (!source || !source.mediaItem) return;
    try {
      const params = new URLSearchParams(window.location.search);
      if (source.kind === "segment") {
        params.delete("event");
        params.delete("event_id");
        params.set("camera", source.cameraId || source.mediaItem.camera_id || "");
        if (source.mediaItem.day) params.set("day", source.mediaItem.day);
        if (source.mediaItem.segment_path) {
          params.set("segment", source.mediaItem.segment_path);
        }
      } else {
        params.delete("camera");
        params.delete("camera_id");
        params.delete("day");
        params.delete("segment");
        params.set("event", source.mediaItem.id);
      }
      const query = params.toString();
      const next = `${window.location.pathname}${query ? `?${query}` : ""}${window.location.hash || ""}`;
      window.history.replaceState(window.history.state, "", next);
    } catch (_error) {}
  }

  /** Resolve a `camera/day/segment` deep link through the recordings browser. */
  async openRecordingDeepLink(cameraId, day, segmentPath) {
    const cam = this.cameras.find((c) => c.id === cameraId) || {
      id: cameraId,
      name: cameraId,
    };
    this.switchToFocus(cam, { autoStartLive: false, fetchTimeline: false });
    this._selectTimelineTab("recordings");
    if (!this.recordingsBrowser) return null;
    this.recordingsBrowser.setCamera(cameraId);
    await this.recordingsBrowser.openDay(cameraId, day);
    const segment = this.recordingsBrowser.selectSegmentByPath(segmentPath);
    if (segment) this.playRecordingSegment(segment);
    return segment;
  }

  /** Seed the multi-camera picker with the active camera and its next enabled peer. */
  _multiCameraSeed() {
    const known = (this.cameras || []).filter((cam) => cam && cam.id);
    const enabled = known.filter((cam) => cam.enabled !== false);
    const activeId = this.activeCamera ? this.activeCamera.id : null;
    const primary =
      (activeId && known.some((cam) => cam.id === activeId) ? activeId : null) ||
      (enabled[0] && enabled[0].id) ||
      (known[0] && known[0].id) ||
      null;
    const secondary =
      enabled.find((cam) => cam.id !== primary) || known.find((cam) => cam.id !== primary);
    const cameraIds = [primary, secondary && secondary.id].filter(Boolean);
    let at = null;
    if (this.currentEventItem && this.currentEventItem.timestamp) {
      at = new Date(this.currentEventItem.timestamp);
    }
    if (!at || Number.isNaN(at.getTime())) {
      const day = this.recordingsBrowser ? this.recordingsBrowser.day : null;
      at =
        typeof day === "string" && /^\d{4}-\d{2}-\d{2}$/.test(day)
          ? new Date(`${day}T12:00:00`)
          : new Date();
    }
    return { cameraIds, at };
  }

  /** Open the synchronized review dialog at the seeded cameras and instant. */
  openMultiCameraReview() {
    if (!this.multiCameraReview || !this.multiCameraDialog) return;
    this.multiCameraReview.setCameras(this.cameras);
    this.multiCameraReview.open(this._multiCameraSeed());
    this.multiCameraDialog.open();
  }

  /** Close the synchronized review and release every pane. */
  closeMultiCameraReview() {
    if (this.multiCameraDialog) this.multiCameraDialog.close();
  }

  /** Delegate event deletion to the deferred, confirm-gated action owner. */
  async deleteEvent(eventItem, meta) {
    return this.eventActions.requestDelete(eventItem, meta);
  }

  async toggleBookmark(eventItem, meta) {
    return this.eventActions.toggleBookmark(eventItem, meta);
  }

  /** Refresh aggregates and playback after a deferred delete settles. */
  _afterEventDeleteCommitted(eventItem, ok) {
    if (!ok) return;
    this.events = this.timeline.events;
    this.eventsTotal = Math.max(0, this.eventsTotal - 1);
    this.fetchCameraCounts();
    this.fetchFilterCounts();
    this.fetchScrubberHistogram();
    if (
      this.currentEventItem &&
      eventItem &&
      this.currentEventItem.id === eventItem.id
    ) {
      this.currentEventItem = null;
      this.timeline.setSelectedEvent(null);
      this.returnToLive();
    }
  }

  // AC10: management controls are rendered directly into each LiveGrid tile
  // (see components/camera-management.js) rather than attached after the fact
  // with a selector that did not match the real `.camera-grid-tile` elements.

  async removeCamera(cam) {
    if (!window.confirm(`Remove camera '${cam.name || cam.id}'? Recorded history is kept.`)) {
      return false;
    }
    const result = await runMutation({
      label: `Remove camera ${cam.name || cam.id}`,
      path: `api/cameras/${encodeURIComponent(cam.id)}`,
      options: { method: "DELETE" },
      fetchImpl: apiFetch,
      toastCenter: this.toastCenter,
      successMessage: `Removed ${cam.name || cam.id}`,
      retry: true,
    });
    if (result.ok) await this.fetchCameras();
    return result.ok;
  }

  toggleFullscreen() {
    const target = this.focusStage || document.documentElement;
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {});
    } else if (target && target.requestFullscreen) {
      target.requestFullscreen().catch(() => {});
    }
  }

  toggleMaximize() {
    const stage = this.focusStage;
    if (!stage) return;
    stage.classList.toggle("maximized");
    const maximized = stage.classList.contains("maximized");
    if (this.maximizeBtn) {
      this.maximizeBtn.textContent = maximized ? "⤢ Restore" : "⤢ Maximize";
      this.maximizeBtn.dataset.icon = maximized ? "⤡" : "⤢";
      const label = maximized ? "Restore from maximize" : "Maximize in app";
      this.maximizeBtn.setAttribute("aria-label", label);
      this.maximizeBtn.title = label;
    }
    this.fitFocusStage();
  }

  _syncCsQuietOverrideUi() {
    const inherit = Boolean(this.csCamQuietHoursInherit && this.csCamQuietHoursInherit.checked);
    if (this.csCamQuietWindows) this.csCamQuietWindows.hidden = inherit;
  }

  async _loadCameraAudioCapability(cam) {
    if (!this.csCamAudioCapability) return;
    if (!cam || !cam.id) {
      this.csCamAudioCapability.textContent = "";
      return;
    }
    if (cam.audio_capability && typeof cam.audio_capability === "object") {
      this.csCamAudioCapability.textContent = formatAudioCapability(cam.audio_capability);
      return;
    }
    this.csCamAudioCapability.textContent = "Checking audio capability…";
    try {
      const res = await apiFetch(
        `api/cameras/${encodeURIComponent(cam.id)}/diagnostics`
      );
      if (!res || !res.ok) {
        this.csCamAudioCapability.textContent = "Audio capability unavailable";
        return;
      }
      const data = await res.json();
      const capability = data && data.audio ? data.audio.capability : null;
      this.csCamAudioCapability.textContent = formatAudioCapability(capability);
    } catch (_err) {
      this.csCamAudioCapability.textContent = "Audio capability unavailable";
    }
  }

  openCameraSettings(cam) {
    this.currentSettingsCamera = cam || null;
    if (!this.cameraSettingsModal) return;
    if (this.csSaveError) {
      this.csSaveError.hidden = true;
      this.csSaveError.textContent = "";
    }
    if (cam) {
      if (this.csCamName) this.csCamName.value = cam.name || "";
      if (this.csCamLocation) this.csCamLocation.value = cam.location || "";
      if (this.csCamIcon) this.csCamIcon.value = cam.icon_custom || "";
      if (this.csCamEnabled) this.csCamEnabled.checked = cam.enabled !== false;
      if (this.csCamMinThreat) this.csCamMinThreat.value = cam.notification_min_threat || "";
      if (this.csCamEventTypes) {
        const types = new Set(cam.notification_event_types || ["motion", "sound", "person", "ding"]);
        this.csCamEventTypes.querySelectorAll(".cs-cam-event-type").forEach((cb) => {
          cb.checked = types.has(cb.value);
        });
      }
      if (this.csCamNotificationCategories) {
        const allValues = Array.from(
          this.csCamNotificationCategories.querySelectorAll("input[type=checkbox]")
        ).map((cb) => cb.value);
        const selected = new Set(
          Array.isArray(cam.notification_categories)
            ? cam.notification_categories
            : allValues.filter((value) => value !== "abstained" && value !== "false_positive")
        );
        this.csCamNotificationCategories.querySelectorAll("input[type=checkbox]").forEach((cb) => {
          cb.checked = selected.has(cb.value);
        });
      }
      if (this.csCamIgnoredCategories) {
        const ignored = new Set(cam.ignored_categories || []);
        this.csCamIgnoredCategories.querySelectorAll("input[type=checkbox]").forEach((cb) => {
          cb.checked = ignored.has(cb.value);
        });
      }
      if (this.csCamIgnoreStationaryVehicles) {
        this.csCamIgnoreStationaryVehicles.checked = cam.ignore_stationary_vehicles === true;
      }
      const inheritQuiet = cam.quiet_hours === null || cam.quiet_hours === undefined;
      if (this.csCamQuietHoursInherit) this.csCamQuietHoursInherit.checked = inheritQuiet;
      renderQuietWindows(this.csCamQuietWindows, inheritQuiet ? [] : cam.quiet_hours || []);
      this._syncCsQuietOverrideUi();
      if (this.csCamQuietTimezone) {
        this.csCamQuietTimezone.value = cam.quiet_hours_timezone || "";
      }
      if (this.csCamTimezoneStatus) {
        this.csCamTimezoneStatus.textContent = "";
        const warning = cam.quiet_hours_timezone_warning || "";
        const status = document.createElement("span");
        status.textContent = warning
          ? warning
          : `Active timezone: ${cam.effective_quiet_hours_timezone || "host local"}`;
        if (warning) status.className = "timezone-warning";
        this.csCamTimezoneStatus.appendChild(status);
      }
      if (this.csCamNotifyPass1) this.csCamNotifyPass1.checked = cam.notify_pass1 !== false;
      if (this.csCamNotifyPass2) this.csCamNotifyPass2.checked = cam.notify_pass2 !== false;
      const triState = (value) =>
        value === true ? "true" : value === false ? "false" : "";
      if (this.csCamRecordAudio) {
        this.csCamRecordAudio.value = triState(cam.record_audio);
      }
      if (this.csCamAudioClassification) {
        this.csCamAudioClassification.value = triState(
          cam.audio_classification_enabled
        );
      }
      void this._loadCameraAudioCapability(cam);
    }
    if (this.zoneEditor) {
      this.zoneEditor.destroy();
      this.zoneEditor = null;
    }
    if (cam && cam.id && this.csZoneEditorContainer) {
      this.zoneEditor = new ZoneEditor(this.csZoneEditorContainer, {
        cameraId: cam.id,
        cameraName: cam.name || cam.id,
        fetchImpl: apiFetch,
      });
      void this.zoneEditor.loadZones();
    }
    if (this.csMotionTagGroup) {
      this.csMotionTagGroup.style.display = "none";
      if (this.csMotionTagStatus) this.csMotionTagStatus.textContent = "";
    }
    this._motionTagBaseline = null;
    if (this.csPanScanGroup) {
      this.csPanScanGroup.style.display = "none";
      if (this.csPanScanStatus) this.csPanScanStatus.textContent = "";
    }
    this._panScanBaseline = null;
    if (this.csWyzePushGroup) {
      this.csWyzePushGroup.style.display = "none";
      this.csWyzePushRows.forEach((row) => {
        row.style.display = "none";
      });
    }
    this._pushSettingsBaseline = null;
    if (cam && (cam.native_provider === "wyze" || cam.provider_badge === "wyze")) {
      this.loadMotionTagSupport(cam);
      this.loadPanScanSupport(cam);
      this.loadPushSettingsSupport(cam);
    }
    if (this.csAuthGroup) {
      this.csAuthGroup.style.display = cam && cam.auth_required ? "" : "none";
    }
    this.cameraSettingsModal.style.display = "flex";
    this.cameraSettingsModal.classList.add("open");
    if (this.cameraSettingsDialog) this.cameraSettingsDialog.open();
  }

  closeCameraSettings() {
    if (!this.cameraSettingsModal) return;
    if (this.cameraSettingsDialog) {
      this.cameraSettingsDialog.close();
      return;
    }
    this.cameraSettingsModal.classList.remove("open");
    this.cameraSettingsModal.hidden = true;
    this.cameraSettingsModal.inert = true;
    this._afterCameraSettingsClosed();
  }

  _afterCameraSettingsClosed() {
    this.currentSettingsCamera = null;
    if (this.zoneEditor) {
      this.zoneEditor.destroy();
      this.zoneEditor = null;
    }
    this.cameraSettingsModal.style.display = "none";
  }

  async loadMotionTagSupport(cam) {
    if (!this.csMotionTagGroup) return;
    this.csMotionTagGroup.style.display = "none";
    this._motionTagBaseline = null;
    if (!cam || !cam.id) return;
    try {
      const res = await fetch(resolveUrl(`/api/cameras/${encodeURIComponent(cam.id)}/motion_tag`));
      if (!res.ok) return;
      const data = await res.json();
      if (!data || !data.supported) {
        if (this.csMotionTagStatus && data && data.enabled === null) {
          this.csMotionTagStatus.textContent = "Not supported on this camera";
        }
        return;
      }
      this.csMotionTagGroup.style.display = "";
      if (this.csCamMotionTag) this.csCamMotionTag.checked = data.enabled === true;
      this._motionTagBaseline = data.enabled === true;
      if (this.csMotionTagStatus) this.csMotionTagStatus.textContent = "";
    } catch (err) {
      console.warn("Motion tag probe failed:", err);
    }
  }

  async loadPanScanSupport(cam) {
    if (!this.csPanScanGroup) return;
    this.csPanScanGroup.style.display = "none";
    this._panScanBaseline = null;
    if (!cam || !cam.id) return;
    try {
      const res = await fetch(resolveUrl(`/api/cameras/${encodeURIComponent(cam.id)}/pan_scan`));
      if (!res.ok) return;
      const data = await res.json();
      if (!data || !data.supported) {
        if (this.csPanScanStatus && data && data.enabled === null) {
          this.csPanScanStatus.textContent = "Not supported on this camera";
        }
        return;
      }
      this.csPanScanGroup.style.display = "";
      if (this.csCamPanScan) this.csCamPanScan.checked = data.enabled === true;
      this._panScanBaseline = data.enabled === true;
      if (this.csPanScanStatus) {
        this.csPanScanStatus.textContent =
          data.tracking === true ? "Smart tracking is on; Pan Scan may be paused." : "";
      }
    } catch (err) {
      console.warn("Pan Scan probe failed:", err);
    }
  }

  async loadPushSettingsSupport(cam) {
    if (!this.csWyzePushGroup) return;
    this.csWyzePushGroup.style.display = "none";
    this.csWyzePushRows.forEach((row) => {
      row.style.display = "none";
    });
    this._pushSettingsBaseline = null;
    if (!cam || !cam.id) return;
    try {
      const res = await fetch(
        resolveUrl(`/api/cameras/${encodeURIComponent(cam.id)}/wyze_push_settings`)
      );
      if (!res.ok) return;
      const data = await res.json();
      if (!data || !data.supported) return;
      const settings = data.settings || {};
      const unsupported = new Set(data.unsupported || []);
      const baseline = {};
      this.csWyzePushRows.forEach((row) => {
        const key = row.getAttribute("data-push-key");
        if (!key || unsupported.has(key)) return;
        if (!Object.prototype.hasOwnProperty.call(settings, key)) return;
        row.style.display = "flex";
        const input = row.querySelector("input[type=checkbox]");
        if (input) input.checked = settings[key] === true;
        baseline[key] = settings[key] === true;
      });
      this.csWyzePushGroup.style.display = "";
      this._pushSettingsBaseline = baseline;
    } catch (err) {
      console.warn("Wyze push settings probe failed:", err);
    }
  }

  async saveCameraSettings() {
    const cam = this.currentSettingsCamera;
    if (!cam || this._savingCameraSettings) return;
    this._savingCameraSettings = true;
    const saveBtn = this.csSaveBtn;
    const originalLabel = saveBtn ? saveBtn.textContent : "Save";
    const saveErrorEl =
      this.csSaveError || document.getElementById("cs-save-error");
    if (saveErrorEl) {
      saveErrorEl.hidden = true;
      saveErrorEl.textContent = "";
    }
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = "Saving…";
    }

    const inheritQuiet = Boolean(
      this.csCamQuietHoursInherit && this.csCamQuietHoursInherit.checked
    );
    let quietHours;
    try {
      quietHours = inheritQuiet ? null : collectQuietWindows(this.csCamQuietWindows);
    } catch (error) {
      if (saveErrorEl) {
        saveErrorEl.textContent =
          (error && error.message) || "Invalid quiet-hours window.";
        saveErrorEl.hidden = false;
      }
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = originalLabel;
      }
      this._savingCameraSettings = false;
      return;
    }
    const payload = buildCameraSettingsPayload({
      name: this.csCamName ? this.csCamName.value : undefined,
      location: this.csCamLocation ? this.csCamLocation.value : undefined,
      enabled: this.csCamEnabled ? this.csCamEnabled.checked : undefined,
      minThreat: this.csCamMinThreat ? this.csCamMinThreat.value : undefined,
      eventTypes: this.csCamEventTypes
        ? Array.from(this.csCamEventTypes.querySelectorAll(".cs-cam-event-type:checked")).map(
            (cb) => cb.value
          )
        : undefined,
      notifyPass1: this.csCamNotifyPass1 ? this.csCamNotifyPass1.checked : undefined,
      notifyPass2: this.csCamNotifyPass2 ? this.csCamNotifyPass2.checked : undefined,
      icon: this.csCamIcon ? this.csCamIcon.value : undefined,
      notificationCategories: this.csCamNotificationCategories
        ? Array.from(
            this.csCamNotificationCategories.querySelectorAll("input[type=checkbox]")
          )
            .filter((cb) => cb.checked)
            .map((cb) => cb.value)
        : undefined,
      ignoredCategories: this.csCamIgnoredCategories
        ? Array.from(this.csCamIgnoredCategories.querySelectorAll("input[type=checkbox]"))
            .filter((cb) => cb.checked)
            .map((cb) => cb.value)
        : undefined,
      ignoreStationaryVehicles: this.csCamIgnoreStationaryVehicles
        ? this.csCamIgnoreStationaryVehicles.checked
        : undefined,
      quietHours,
      quietHoursTimezone: this.csCamQuietTimezone
        ? this.csCamQuietTimezone.value.trim() || null
        : undefined,
      recordAudio: this.csCamRecordAudio ? this.csCamRecordAudio.value : undefined,
      audioClassificationEnabled: this.csCamAudioClassification
        ? this.csCamAudioClassification.value
        : undefined,
    });

    try {
      const result = await runMutation({
        label: "Save camera settings",
        path: `api/cameras/${encodeURIComponent(cam.id)}/settings`,
        options: {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
        fetchImpl: apiFetch,
        toastCenter: this.toastCenter,
        control: null,
        showProgress: false,
      });
      if (!result.ok) {
        if (saveErrorEl) {
          saveErrorEl.textContent =
            (result.error && result.error.message) || "Couldn't save camera settings.";
          saveErrorEl.hidden = false;
        }
        return;
      }

      const failures = [];
      if (
        this.csMotionTagGroup &&
        this.csMotionTagGroup.style.display !== "none" &&
        this.csCamMotionTag &&
        this.csCamMotionTag.checked !== this._motionTagBaseline
      ) {
        const mtResult = await runMutation({
          label: "Motion tagging",
          path: `api/cameras/${encodeURIComponent(cam.id)}/motion_tag`,
          options: {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: this.csCamMotionTag.checked }),
          },
          fetchImpl: apiFetch,
          toastCenter: null,
          showProgress: false,
        });
        if (mtResult.ok) {
          cam.motion_tag_enabled = mtResult.data && mtResult.data.enabled === true;
          this._motionTagBaseline = cam.motion_tag_enabled;
        } else {
          failures.push(
            `Motion tagging: ${(mtResult.error && mtResult.error.message) || "failed"}`
          );
        }
      }
      if (
        this.csPanScanGroup &&
        this.csPanScanGroup.style.display !== "none" &&
        this.csCamPanScan &&
        this.csCamPanScan.checked !== this._panScanBaseline
      ) {
        const psResult = await runMutation({
          label: "Pan Scan",
          path: `api/cameras/${encodeURIComponent(cam.id)}/pan_scan`,
          options: {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: this.csCamPanScan.checked }),
          },
          fetchImpl: apiFetch,
          toastCenter: null,
          showProgress: false,
        });
        if (psResult.ok) {
          cam.pan_scan_enabled = psResult.data && psResult.data.enabled === true;
          this._panScanBaseline = cam.pan_scan_enabled;
        } else {
          failures.push(
            `Pan Scan: ${(psResult.error && psResult.error.message) || "failed"}`
          );
        }
      }
      if (this.csWyzePushGroup && this.csWyzePushGroup.style.display !== "none") {
        const baseline = this._pushSettingsBaseline || {};
        for (const row of this.csWyzePushRows) {
          const key = row.getAttribute("data-push-key");
          const input = row.querySelector("input[type=checkbox]");
          if (!key || !input) continue;
          if (!Object.prototype.hasOwnProperty.call(baseline, key)) continue;
          if (input.checked === baseline[key]) continue;
          const pushResult = await runMutation({
            label: `Wyze push ${key}`,
            path: `api/cameras/${encodeURIComponent(cam.id)}/wyze_push_settings`,
            options: {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ key, enabled: input.checked }),
            },
            fetchImpl: apiFetch,
            toastCenter: null,
            showProgress: false,
          });
          if (pushResult.ok) {
            cam.wyze_push_settings =
              (pushResult.data && pushResult.data.settings) || {};
            baseline[key] = input.checked;
          } else {
            failures.push(
              `Wyze push ${key}: ${(pushResult.error && pushResult.error.message) || "failed"}`
            );
          }
        }
        this._pushSettingsBaseline = baseline;
      }

      if (failures.length > 0) {
        if (saveErrorEl) {
          saveErrorEl.textContent = `Camera saved, but some settings failed: ${failures.join(
            "; "
          )}`;
          saveErrorEl.hidden = false;
        }
        return;
      }

      await this.fetchCameras();
      if (this.toastCenter) {
        this.toastCenter.show({
          kind: "success",
          title: "Camera settings saved",
          message: cam.name || cam.id,
        });
      }
      this.closeCameraSettings();
    } finally {
      this._savingCameraSettings = false;
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = originalLabel;
      }
    }
  }

  autoGenerateCamId() {
    if (!this.addCamName || !this.addCamId) return;
    // Only auto-generate if the user hasn't manually edited the ID
    if (this._camIdManuallyEdited) return;
    const name = this.addCamName.value.trim();
    const slug = name
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
    this.addCamId.value = slug;
  }

  updateCamTypeFields() {
    if (!this.addCamType || !this.addCamUrl) return;
    const type = this.addCamType.value;
    const urlGroup = this.addCamUrl.closest(".setting-group");
    if (type === "ring" || type === "wyze") {
      // Native providers: stream URL is resolved from discovery; hide manual URL
      if (urlGroup) urlGroup.style.display = "none";
      this.addCamUrl.value = "";
      if (this.addCamNativeGroup) this.addCamNativeGroup.style.display = "";
    } else {
      if (urlGroup) urlGroup.style.display = "";
      if (this.addCamNativeGroup) this.addCamNativeGroup.style.display = "none";
      if (this.addCamNativeId) this.addCamNativeId.value = "";
    }
  }

  openAddCameraModal() {
    if (!this.addCameraModal) return;
    // Reset form
    if (this.addCamName) this.addCamName.value = "";
    if (this.addCamId) this.addCamId.value = "";
    if (this.addCamType) this.addCamType.value = "generic";
    if (this.addCamUrl) this.addCamUrl.value = "";
    if (this.addCamLocation) this.addCamLocation.value = "";
    if (this.addCamEnabled) this.addCamEnabled.checked = true;
    if (this.addCamNativeId) this.addCamNativeId.value = "";
    if (this.addCamStatus) {
      this.addCamStatus.style.display = "none";
      this.addCamStatus.textContent = "";
    }
    this._camIdManuallyEdited = false;
    this.updateCamTypeFields();
    this.addCameraModal.style.display = "flex";
    this.addCameraModal.classList.add("open");
    if (this.addCameraDialog) this.addCameraDialog.open();
    // Track manual ID edits
    if (this.addCamId) {
      this.addCamId.addEventListener("input", () => {
        this._camIdManuallyEdited = true;
      }, { once: true });
    }
  }

  closeAddCameraModal() {
    if (!this.addCameraModal) return;
    if (this.addCameraDialog) {
      this.addCameraDialog.close();
      return;
    }
    this.addCameraModal.classList.remove("open");
    this.addCameraModal.hidden = true;
    this.addCameraModal.inert = true;
    this._afterAddCameraClosed();
  }

  _afterAddCameraClosed() {
    this.addCameraModal.style.display = "none";
  }

  async submitAddCamera() {
    if (!this.addCamName || !this.addCamId) return;
    const name = this.addCamName.value.trim();
    const id = this.addCamId.value.trim();
    const type = this.addCamType ? this.addCamType.value : "generic";
    const stream_url = this.addCamUrl ? this.addCamUrl.value.trim() : "";
    const location = this.addCamLocation ? this.addCamLocation.value.trim() : "";
    const enabled = this.addCamEnabled ? this.addCamEnabled.checked : true;
    const native_device_id = this.addCamNativeId ? this.addCamNativeId.value.trim() : "";

    if (!name) {
      this.showAddCamStatus("Display name is required", "error");
      return;
    }
    if (!id) {
      this.showAddCamStatus("Camera ID is required", "error");
      return;
    }
    if (type === "generic" || type === "go2rtc") {
      if (!stream_url) {
        this.showAddCamStatus("Stream URL is required", "error");
        return;
      }
    } else if (type === "ring" || type === "wyze") {
      if (!native_device_id) {
        this.showAddCamStatus("Native Device ID is required for " + type, "error");
        return;
      }
    }

    const payload = { id, name, enabled };
    if (stream_url) payload.stream_url = stream_url;
    if (location) payload.location = location;
    if (type && type !== "generic") payload.camera_type = type;

    // Map camera type to provider for native adoption
    if (type === "ring" || type === "wyze") {
      payload.native_provider = type;
      if (native_device_id) payload.native_device_id = native_device_id;
    }

    try {
      if (this.addCamSubmit) {
        this.addCamSubmit.disabled = true;
        this.addCamSubmit.textContent = "Adding...";
      }
      const result = await runMutation({
        label: "Add camera",
        path: "api/cameras",
        options: {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
        fetchImpl: apiFetch,
        toastCenter: null,
        showProgress: false,
      });
      if (result.ok) {
        this.showAddCamStatus("Camera added successfully", "success");
        await this.fetchCameras();
        setTimeout(() => this.closeAddCameraModal(), 800);
      } else {
        this.showAddCamStatus(
          (result.error && result.error.message) || "Failed to add camera",
          "error"
        );
      }
    } finally {
      if (this.addCamSubmit) {
        this.addCamSubmit.disabled = false;
        this.addCamSubmit.textContent = "Add Camera";
      }
    }
  }

  showAddCamStatus(message, type) {
    if (!this.addCamStatus) return;
    this.addCamStatus.style.display = "block";
    this.addCamStatus.textContent = message;
    this.addCamStatus.style.background = type === "error" ? "rgba(239,68,68,0.15)" : "rgba(16,185,129,0.15)";
    this.addCamStatus.style.color = type === "error" ? "#ef4444" : "#10b981";
    this.addCamStatus.style.border = `1px solid ${type === "error" ? "#ef4444" : "#10b981"}`;
  }

  async reauthenticateCamera(cam) {
    const provider = cam.native_provider || cam.provider_badge || cam.camera_type || "ring";
    // Reuse the AC4 Rotate path: open the real credential modal with force=true
    // so the user actually supplies credentials instead of posting a bare
    // {force: true} body that can never complete a login.
    const wizard = window.lookoutWizard;
    if (wizard && typeof wizard.startAuth === "function") {
      wizard.startAuth(provider, true);
      return;
    }
    // The modal lives on the setup page; route there with an explicit reauth
    // entry context and a return path that keeps this camera in focus.
    try {
      const returnPath = this.buildReauthReturnPath(cam);
      window.location.href = resolveUrl(
        `/setup?source=reauth&reauth=${encodeURIComponent(provider)}&return=${encodeURIComponent(returnPath)}`
      );
    } catch (err) {
      console.warn("Reauthentication unavailable:", err);
    }
  }

  /** Viewer location to return to after a forced reauthentication. */
  buildReauthReturnPath(cam) {
    const pathname = window.location.pathname || "/";
    const search = window.location.search || "";
    const hash = window.location.hash || "";
    const params = new URLSearchParams(search);
    const identifiesCamera =
      params.has("camera_id") ||
      params.has("camera") ||
      /\/cameras\/[^/?#]+/.test(pathname);
    if (!identifiesCamera && cam && cam.id) {
      params.set("camera_id", cam.id);
    }
    const query = params.toString();
    return `${query ? `${pathname}?${query}` : pathname}${hash}`;
  }

  /** Restore the System Administration surface from the admin wizard return. */
  async openSettingsFromLocation() {
    let params;
    try {
      params = new URLSearchParams(window.location.search || "");
    } catch (_) {
      return;
    }
    if (params.get("open") !== "settings") return;
    const section = params.get("section") || "";
    const entity = params.get("entity") || "";
    if (!this.settingsModal) return;
    if (entity && /^[A-Za-z0-9_-]+$/.test(entity)) {
      await this.settingsModal.openEntity(entity);
    } else if (/^[a-z0-9-]+$/.test(section)) {
      await this.settingsModal.openSection(section);
    } else {
      await this.settingsModal.open();
    }
  }

  async refreshAiHealth() {
    try {
      const res = await fetch(resolveUrl("/api/health"));
      // The aggregate status may be HTTP 503 for a hard runtime failure; the
      // AI block is still worth rendering in that case.
      const payload = await res.json();
      if (this.aiHealthBanner) this.aiHealthBanner.update(payload);
    } catch (err) {
      console.warn("AI health refresh unavailable:", err);
    }
  }

  _dismissToast(key) {
    if (this.toastCenter) this.toastCenter.removeKey(key);
  }

  /** One deduped sticky error toast per failed surface, with a Retry action. */
  _showLoadErrorToast(key, title, message, onRetry) {
    if (!this.toastCenter) return;
    this.toastCenter.show({
      kind: "error",
      title,
      message,
      timeoutMs: 0,
      key,
      action: { label: "Retry", onClick: onRetry },
    });
  }

  _setSurfaceLoadError(surface, detail) {
    const why = detail || "request failed";
    if (surface === "cameras") {
      const message = `Couldn't load cameras — ${why}. Retry.`;
      if (this.liveGrid) this.liveGrid.setLoadError(message);
      this._showLoadErrorToast("load-cameras", "Couldn't load cameras", message, () =>
        this.fetchCameras()
      );
      return;
    }
    const message = `Couldn't load events — ${why}. Retry.`;
    if (this.timeline) this.timeline.setLoadError(message);
    if (this.timelineEl) this.timelineEl.classList.add("is-stale");
    this._showLoadErrorToast("load-events", "Couldn't load events", message, () =>
      this.fetchEvents()
    );
  }

  async fetchCameras() {
    try {
      const res = await apiFetch("api/cameras");
      if (!res.ok) {
        this._setSurfaceLoadError("cameras", await readErrorDetail(res));
        return;
      }
      const data = await res.json();
      if (this.liveGrid) this.liveGrid.setLoadError(null);
      this._dismissToast("load-cameras");
      this.cameras = data.cameras || [];
      this.timeline.setCameras(this.cameras);
      this.cameraSwitcher.setCameras(this.cameras);
      if (this.recordingsBrowser) this.recordingsBrowser.setCameras(this.cameras);
      if (this.multiCameraReview) this.multiCameraReview.setCameras(this.cameras);
      this._syncScrubberLaneMode();
      this.savedSearchesBar?.refreshSaveState();
      // Management controls are rendered by LiveGrid.setCameras(), but a
      // single-camera install lands directly on the focus stage: do not build
      // a hidden grid player beside the one shared media element.
      if (this.cameras.length > 0) {
        this.activeCamera = this.cameras[0];
        this.livePlayer.setCamera(this.activeCamera);
        this.applyLivePauseState();
      }

      const selectedIds = this.cameraSwitcher.getSelectedCameraIds();
      if (selectedIds.length === 1) {
        const singleCam = this.cameras.find((c) => c.id === selectedIds[0]);
        if (singleCam) {
          this.switchToFocus(singleCam);
          return;
        }
      }
      this.liveGrid.setCameras(this.cameras);
      this.switchToGrid();
    } catch (err) {
      this._setSurfaceLoadError("cameras", err && err.message);
    }
  }

  _cameraScopeParams() {
    const params = new URLSearchParams();
    if (this.viewMode === "focus" && this.activeCamera) {
      params.append("camera_id", this.activeCamera.id);
    } else if (this.viewMode === "grid") {
      this.cameraSwitcher.getSelectedCameraIds().forEach((id) => {
        params.append("camera_ids", id);
      });
    }
    return params;
  }

  _gridSelectionEmpty() {
    return (
      this.viewMode === "grid" &&
      this.cameraSwitcher.getSelectedCameraIds().length === 0
    );
  }

  /**
   * Counts that let the timeline choose the same empty state as the Live Grid:
   * total cameras, enabled cameras, and (in grid view) the enabled subset of
   * the user's persisted selection.
   */
  _timelineEmptyContext() {
    const cameras = Array.isArray(this.cameras) ? this.cameras : [];
    const enabled = cameras.filter((c) => c.enabled !== false);
    let selectedCameraCount = null;
    if (this.viewMode === "grid") {
      const selected = new Set(this.cameraSwitcher.getSelectedCameraIds());
      selectedCameraCount =
        selected.size === 0 ? 0 : enabled.filter((c) => selected.has(c.id)).length;
    }
    return {
      cameraCount: cameras.length,
      enabledCameraCount: enabled.length,
      selectedCameraCount,
    };
  }

  /**
   * Append the advanced-search predicate to an existing param set.
   *
   * A blank query is omitted rather than sent as `query=`; relative date
   * presets can send a start without a frozen end so pushed rows stay
   * eligible. Aggregates that own their own window pass `includeDates: false`.
   */
  _eventFilterParams(params, { includeDates = true, includeEnd = true } = {}) {
    const filters = this.eventFilters || DEFAULT_EVENT_FILTERS;
    const query = String(filters.query || "").trim();
    if (query) params.append("query", query);
    if (includeDates && filters.startTime) {
      params.append("start_time", new Date(filters.startTime).toISOString());
    }
    if (includeDates && includeEnd && filters.endTime) {
      params.append("end_time", new Date(filters.endTime).toISOString());
    }
    if (filters.minThreat !== null && filters.minThreat !== undefined) {
      params.append("min_threat", String(filters.minThreat));
    }
    if (filters.zoneId) params.append("zone_id", filters.zoneId);
    if (filters.entity) params.append("entity", filters.entity);
    if (this.correctedOnly) params.append("corrected_only", "true");
    return params;
  }

  /** Camera scope plus the advanced-search predicate: one shared source. */
  _eventScopeParams() {
    const params = this._cameraScopeParams();
    this._eventFilterParams(params);
    return params;
  }

  /** The empty-state context (chip label plus active filters and reset action). */
  _timelineFilterContext() {
    return {
      label: this.categoryFilter.getActiveLabel(),
      ...this._timelineEmptyContext(),
      activeFilters: this.eventSearch ? this.eventSearch.activeFilterLabels() : [],
      onResetFilters: () => this.resetEventFilters(),
    };
  }

  /** A manual chip/search/camera change detaches the saved-search marker. */
  _markManualFilters() {
    if (this.savedSearchesBar) this.savedSearchesBar.clearActive();
    setActiveSavedSearchId(null);
  }

  /** Snapshot the live controls into canonical saved-search filters. */
  _currentSavedSearchFilters() {
    return filtersFromEventSearch({
      activeCategory: this.activeCategory,
      eventFilters: this.eventFilters,
      cameraIds: this.cameraSwitcher ? this.cameraSwitcher.getSelectedCameraIds() : [],
    });
  }

  _onSavedSearchSelected(search) {
    if (!search) {
      this._markManualFilters();
      return;
    }
    setActiveSavedSearchId(search.id);
    this.applySavedSearch(search);
  }

  /**
   * Apply one saved search through the same state a manual interaction writes.
   *
   * This is the only bridge between saved data and the event surfaces; the
   * unchanged request builder then makes AC1 equivalence structural.
   */
  applySavedSearch(search) {
    if (!search || !search.filters) return;
    const applied = eventSearchFiltersFromSaved(search.filters, {
      zones: this.eventSearch ? this.eventSearch.zones : [],
      now: new Date(),
    });
    this.activeCategory = applied.activeCategory || "all";
    if (this.categoryFilter) {
      this.categoryFilter.setFilter(this.activeCategory, { emit: false });
    }
    if (this.eventSearch) {
      this.eventSearch.applyFilters(applied.eventFilters, { emit: false });
      this.eventFilters = this.eventSearch.getFilters();
    }

    const knownIds = (this.cameras || []).map((camera) => camera.id);
    const scope = sanitizeSavedSearchCameras(search.filters.camera_ids, knownIds);
    if (knownIds.length > 0) {
      this.cameraSwitcher.setSelectedCameraIds(scope.cameraIds);
      this.liveGrid.setSelectedCameras(scope.cameraIds);
    }
    this._pendingSavedSearch = { search };

    if (this.viewMode === "focus") {
      const single =
        scope.cameraIds.length === 1
          ? this.cameras.find((camera) => camera.id === scope.cameraIds[0])
          : null;
      if (single) {
        this.switchToFocus(single, { fetchTimeline: false });
      } else {
        this.switchToGrid();
      }
    }

    if (this.savedSearchesBar) {
      if (scope.unknown.length > 0) {
        this.savedSearchesBar.setStatus(unknownCamerasMessage(scope.unknown));
      } else if (scope.usedAll && knownIds.length > 0) {
        this.savedSearchesBar.setStatus(
          "This saved search has no available cameras; showing all cameras.",
        );
      } else {
        this.savedSearchesBar.setStatus("");
      }
    }

    this.connectSse();
    this.fetchEvents();
  }

  /** Re-intersect a pending saved search once the camera catalog is known. */
  _finalizePendingSavedSearch() {
    const pending = this._pendingSavedSearch;
    if (!pending) return;
    const knownIds = (this.cameras || []).map((camera) => camera.id);
    if (knownIds.length === 0) return;
    const scope = sanitizeSavedSearchCameras(pending.search.filters.camera_ids, knownIds);
    this.cameraSwitcher.setSelectedCameraIds(scope.cameraIds);
    this.liveGrid.setSelectedCameras(scope.cameraIds);
    if (this.savedSearchesBar) {
      if (scope.unknown.length > 0) {
        this.savedSearchesBar.setStatus(unknownCamerasMessage(scope.unknown));
      } else if (scope.usedAll) {
        this.savedSearchesBar.setStatus(
          "This saved search has no available cameras; showing all cameras.",
        );
      }
    }
    this._pendingSavedSearch = null;
  }

  _sharedSearchFromLocation() {
    if (typeof window === "undefined" || !window.location) {
      return { search: null, malformed: false };
    }
    const query = window.location.search || "";
    if (!hasSavedSearchParams(query)) {
      return { search: null, malformed: false };
    }
    const search = parseSavedSearchQuery(query);
    return { search, malformed: search === null };
  }

  /**
   * Load saved searches and restore a pending URL share or the stored active
   * search before the first camera-driven event request.
   */
  async _restoreSavedSearchBeforeEvents() {
    const shared = this._sharedSearchFromLocation();
    let searches = [];
    try {
      if (this.savedSearchesBar) searches = await this.savedSearchesBar.load();
      this.savedSearches = searches;
    } catch (err) {
      console.warn("Saved searches unavailable; keeping manual filters", err);
    }

    if (shared.malformed) {
      this.savedSearchesBar?.setStatus(
        "This shared saved-search link is invalid; showing manual filters.",
      );
      return;
    }
    if (shared.search) {
      // A share is transient: it must not overwrite the user's stored choice.
      this.savedSearchesBar?.clearActive();
      const sharedSearch = {
        id: null,
        name: "Shared search",
        filters: shared.search,
      };
      this._pendingSavedSearch = { search: sharedSearch, source: "share" };
      this.applySavedSearch(sharedSearch);
      return;
    }

    const storedId = getActiveSavedSearchId();
    if (!storedId) return;
    const stored = searches.find((search) => search.id === storedId);
    if (!stored) {
      setActiveSavedSearchId(null);
      return;
    }
    this.savedSearchesBar?.setActive(stored.id);
    this.applySavedSearch(stored);
  }

  /** Clear every advanced filter and reload the first page. */
  resetEventFilters() {
    if (this.eventSearch) {
      this.eventSearch.reset();
      return;
    }
    this.eventFilters = { ...DEFAULT_EVENT_FILTERS };
    this.connectSse();
    this.fetchEvents();
  }

  async fetchEvents() {
    // The same first-page predicate may be requested twice during startup
    // (cameras refresh plus the start() safety net); share one request.
    const scopeKey = `${this._eventScopeParams().toString()}|${this.activeCategory || "all"}`;
    if (this._eventsInFlight && this._eventsInFlight.key === scopeKey) {
      return this._eventsInFlight.promise;
    }
    this.nextCursor = null;
    this.hasMore = false;
    this.timeline.setOnRequestMore(() => this.loadNextEventsPage());
    this._eventsLoadSettled = false;
    this._eventsLoadFailed = false;
    if (!this._gridSelectionEmpty()) {
      this.scrubber?.setLoading(true);
    }
    const promise = this._loadEventsPage({ append: false });
    this._eventsInFlight = { key: scopeKey, promise };
    try {
      return await promise;
    } finally {
      if (this._eventsInFlight && this._eventsInFlight.promise === promise) {
        this._eventsInFlight = null;
      }
    }
  }

  /**
   * Load one cursor page. The first page replaces state; later pages append by
   * cursor so rows fetched before an SSE insert keep their positions.
   */
  async _loadEventsPage({ append = false } = {}) {
    // A first-page response replaces the timeline, so stream rows that arrive
    // while it is in flight are buffered and merged back after the replace.
    let sseLoadBuffer = null;
    try {
      // A scope change commits any deferred delete instead of hiding it.
      if (!append && this.eventActions) await this.eventActions.flush();

      if (this._gridSelectionEmpty()) {
        // No camera scope: never issue a global request and label the empty
        // camera selection distinctly from a filter miss.
        this.events = [];
        this.eventsTotal = 0;
        this.nextCursor = null;
        this.hasMore = false;
        this.timeline.setLoadError(null);
        this._dismissToast("load-events");
        this.timeline.setFilterContext(this._timelineFilterContext());
        this.timeline.setHasMore(false);
        this.timeline.setEvents([]);
        await this.fetchCameraCounts();
        await this.fetchScrubberHistogram();
        this._closeSseStream();
        this.categoryFilter.setCounts({});
        return;
      }

      if (!append) {
        // Subscribe before the page request and its aggregate refreshes: a
        // pushed event must not be lost while the viewer is still loading.
        // connectSse() is idempotent on the scope key, so repeated first-page
        // loads reuse the existing stream instead of opening a second one.
        this.connectSse();
        sseLoadBuffer = [];
        this._sseLoadBuffer = sseLoadBuffer;
      }

      const params = this._eventScopeParams();
      params.append("filter", this.activeCategory || "all");
      params.append("limit", String(EVENTS_PAGE_LIMIT));
      if (append && this.nextCursor) {
        params.append("cursor", this.nextCursor);
      }

      const res = await apiFetch(`api/events?${params.toString()}`);
      if (!res.ok) {
        this._setSurfaceLoadError("events", await readErrorDetail(res));
        if (!append) {
          this._eventsLoadFailed = true;
          this.scrubber?.setError("Events unavailable");
        }
        return;
      }
      const data = await res.json();
      const events = (data.events || []).filter(
        (eventData) =>
          !this.eventActions || !this.eventActions.isSuppressed(eventData.id)
      );
      this.eventsTotal = Number(data.total) || (append ? this.eventsTotal : events.length);
      this.nextCursor = data.next_cursor || null;
      this.hasMore = Boolean(data.has_more);

      this.timeline.setLoadError(null);
      this._dismissToast("load-events");
      this._dismissToast("load-counts");
      this._applyFeedState(
        this.connectionState ? this.connectionState.state : "reconnecting"
      );
      this.timeline.setFilterContext(this._timelineFilterContext());
      if (append) {
        this.timeline.appendEvents(events);
      } else {
        this.timeline.setEvents(events);
        this._mergeSseLoadBuffer(sseLoadBuffer);
      }
      this.events = this.timeline.events;
      this.timeline.setHasMore(this.hasMore);
      if (this.currentEventItem) {
        this.timeline.setSelectedEvent(this.currentEventItem.id);
      }
      this._eventsLoadSettled = true;

      // Badges, chip counts and scrubber density are server aggregates for the
      // active predicate, never counts of the rows currently in memory. They
      // are independent, so one round trip starts them all; the closing sync
      // re-renders after camera counts may refine the server total.
      await Promise.all([
        this.fetchCameraCounts(),
        this.fetchScrubberHistogram(),
        this.fetchFilterCounts(),
      ]);
      this._syncScrubber();
    } catch (err) {
      this._setSurfaceLoadError("events", err && err.message);
      if (!append) {
        this._eventsLoadFailed = true;
        this.scrubber?.setError("Events unavailable");
      }
    } finally {
      if (this._sseLoadBuffer === sseLoadBuffer) this._sseLoadBuffer = null;
    }
  }

  /**
   * Keep the correction-aware story when an SSE payload for the open event
   * arrives. A live push is raw and would otherwise drop the overlay the
   * operator just applied.
   */
  _preserveCorrectionOverlay(eventData) {
    const current = this.currentEventItem;
    if (!current || !eventData || current.id !== eventData.id) return eventData;
    const records = Array.isArray(current.story_corrections)
      ? current.story_corrections
      : [];
    if (!records.length) return eventData;
    if (current.story) eventData.story = current.story;
    if (current.metadata && current.metadata.story) {
      eventData.metadata = { ...(eventData.metadata || {}), story: current.metadata.story };
    }
    eventData.story_corrections = records;
    return eventData;
  }

  /** Re-apply rows the stream delivered while a first-page replace was in flight. */
  _mergeSseLoadBuffer(buffer) {
    if (!Array.isArray(buffer) || buffer.length === 0) return;
    buffer.forEach((eventData) => {
      if (this.eventActions && this.eventActions.isSuppressed(eventData.id)) return;
      this.timeline.addEvent(eventData);
    });
  }

  async loadNextEventsPage() {
    if (this._loadingEvents || !this.hasMore || !this.nextCursor) return;
    this._loadingEvents = true;
    try {
      await this._loadEventsPage({ append: true });
    } finally {
      this._loadingEvents = false;
    }
  }

  async fetchFilterCounts() {
    if (this._gridSelectionEmpty()) {
      this.categoryFilter.setCounts({});
      return;
    }
    try {
      const params = this._eventScopeParams();
      const res = await fetch(resolveUrl(`/api/events/counts?${params.toString()}`));
      if (!res.ok) {
        this._showLoadErrorToast(
          "load-counts",
          "Couldn't load event counts",
          `Couldn't load event counts — ${(await readErrorDetail(res)) || "request failed"}. Retry.`,
          () => this.fetchEvents()
        );
        return;
      }
      const data = await res.json();
      this.categoryFilter.setCounts(data.counts || {});
    } catch (err) {
      this._showLoadErrorToast(
        "load-counts",
        "Couldn't load event counts",
        `Couldn't load event counts — ${(err && err.message) || "request failed"}. Retry.`,
        () => this.fetchEvents()
      );
    }
  }

  /** Server-side per-camera scope totals for the active chip. */
  async fetchCameraCounts() {
    if (this._gridSelectionEmpty()) {
      this.cameraSwitcher.setEventCounts({});
      return;
    }
    try {
      const params = this._eventScopeParams();
      params.append("filter", this.activeCategory || "all");
      const res = await fetch(resolveUrl(`/api/events/camera-counts?${params.toString()}`));
      if (!res.ok) {
        this._showLoadErrorToast(
          "load-counts",
          "Couldn't load event counts",
          `Couldn't load event counts — ${(await readErrorDetail(res)) || "request failed"}. Retry.`,
          () => this.fetchEvents()
        );
        return;
      }
      const data = await res.json();
      this.cameraSwitcher.setEventCounts(data.counts || {});
      if (Number.isFinite(Number(data.total))) {
        this.eventsTotal = Number(data.total);
      }
    } catch (err) {
      this._showLoadErrorToast(
        "load-counts",
        "Couldn't load event counts",
        `Couldn't load event counts — ${(err && err.message) || "request failed"}. Retry.`,
        () => this.fetchEvents()
      );
    }
  }

  /** Server-side density for the last 24 hours of the filtered scope. */
  async fetchScrubberHistogram() {
    if (this._gridSelectionEmpty()) {
      this.scrubberHistogram = null;
      this._syncScrubber();
      return;
    }
    try {
      const params = this._cameraScopeParams();
      this._eventFilterParams(params, { includeDates: false });
      params.append("filter", this.activeCategory || "all");
      params.append("buckets", "48");
      const window = this.eventSearch
        ? this.eventSearch.histogramWindow()
        : {
            start: new Date(Date.now() - 24 * 60 * 60 * 1000),
            end: new Date(),
          };
      params.append("start_time", new Date(window.start).toISOString());
      params.append("end_time", new Date(window.end).toISOString());
      const res = await fetch(resolveUrl(`/api/events/histogram?${params.toString()}`));
      if (res.ok) {
        this.scrubberHistogram = await res.json();
      } else {
        this._showLoadErrorToast(
          "load-counts",
          "Couldn't load event counts",
          `Couldn't load event counts — ${(await readErrorDetail(res)) || "request failed"}. Retry.`,
          () => this.fetchEvents()
        );
      }
    } catch (err) {
      this._showLoadErrorToast(
        "load-counts",
        "Couldn't load event counts",
        `Couldn't load event counts — ${(err && err.message) || "request failed"}. Retry.`,
        () => this.fetchEvents()
      );
    }
    this._syncScrubber();
  }

  _syncScrubber() {
    if (!this.scrubber) return;
    this._syncScrubberLaneMode();
    if (this._gridSelectionEmpty()) {
      this.scrubber.setEmpty("No cameras selected");
      return;
    }
    // A streamed insert may call this mid first-page load; rendering a partial
    // array then would show a false count, so wait for the rows to settle.
    if (this._eventsInFlight && !this._eventsLoadSettled) return;
    // A failed first page stays failed: a later SSE insert or camera-count sync
    // must not clear the error label and paint an empty/zero count. Only the
    // next fetchEvents() resets the flag.
    if (this._eventsLoadFailed) return;
    this.scrubber.clearLoading();
    if (this.scrubberHistogram) {
      this.scrubber.setEvents(this.events, {
        total: this.eventsTotal,
        histogram: this.scrubberHistogram,
      });
    } else {
      this.scrubber.setEvents(this.events, { total: this.eventsTotal });
    }
  }

  _cameraScopeKey() {
    return this._cameraScopeParams().toString();
  }

  _closeSseStream() {
    if (this.sseEventSource) {
      this.sseEventSource.close();
      this.sseEventSource = null;
    }
    this.sseScopeKey = null;
    if (this.connectionState) this.connectionState.idle();
  }

  /**
   * Scrubber clicks resolve through the server so the target event does not
   * have to be on a loaded page; the loaded array is only a fallback.
   */
  async resolveEventNearTime(selectedTime) {
    const selectedMs = new Date(selectedTime).getTime();
    const windowMs = 15 * 60 * 1000;
    try {
      const params = this._cameraScopeParams();
      this._eventFilterParams(params, { includeDates: false });
      params.append("filter", this.activeCategory || "all");
      params.append("limit", "50");
      params.append("start_time", new Date(selectedMs - windowMs).toISOString());
      params.append("end_time", new Date(selectedMs + windowMs).toISOString());
      const res = await fetch(resolveUrl(`/api/events?${params.toString()}`));
      if (res.ok) {
        const data = await res.json();
        const candidates = data.events || [];
        let target = null;
        let minDiff = Infinity;
        candidates.forEach((evt) => {
          const diff = Math.abs(new Date(evt.timestamp).getTime() - selectedMs);
          if (diff < minDiff) {
            minDiff = diff;
            target = evt;
          }
        });
        if (target) {
          this.timeline.setSelectedEvent(target.id);
          this.playEvent(target);
          return;
        }
      }
    } catch (err) {
      console.warn("Failed to resolve scrubber time server-side:", err);
    }
    const fallback = this.events.find(
      (e) => Math.abs(new Date(e.timestamp).getTime() - selectedMs) < 30 * 60 * 1000
    );
    if (fallback) {
      this.timeline.setSelectedEvent(fallback.id);
      this.playEvent(fallback);
    }
  }

  connectSse() {
    const params = new URLSearchParams();
    params.append("filter", this.activeCategory || "all");
    this._cameraScopeParams().forEach((value, name) => params.append(name, value));
    // Relative presets send a start only: a frozen end would reject events
    // pushed after the page loaded. A custom range keeps both bounds.
    this._eventFilterParams(params, {
      includeEnd: (this.eventFilters || DEFAULT_EVENT_FILTERS).preset === "custom",
    });
    const scopeKey = params.toString();
    if (this.sseEventSource && this.sseScopeKey === scopeKey) return;
    this._closeSseStream();
    this.sseScopeKey = scopeKey;
    if (this.connectionState) this.connectionState.reconnecting();

    this.sseEventSource = new EventSource(
      `${resolveUrl("/api/events/stream")}?${params.toString()}`
    );

    this.sseEventSource.onopen = () => {
      const recovering = this.connectionState.consecutiveFailures > 0;
      this.connectionState.opened();
      // A recovery open refreshes the feed; the startup open does not refetch.
      if (recovering) this.fetchEvents();
    };

    this.sseEventSource.addEventListener("camera_event", async (e) => {
      try {
        const eventData = this._preserveCorrectionOverlay(JSON.parse(e.data));
        if (this.eventActions && this.eventActions.isSuppressed(eventData.id)) {
          return;
        }
        const isNew = !this.timeline.events.some((ev) => ev.id === eventData.id);
        this.timeline.addEvent(eventData);
        if (this._sseLoadBuffer) this._sseLoadBuffer.push(eventData);
        this.events = this.timeline.events;

        const isManualCapture =
          eventData.metadata && eventData.metadata.kind === "manual_capture";
        const snapUri = eventData.snapshot_url || eventData.snapshot_uri || null;
        // Manual captures are timeline events, not a new rolling live poster.
        if (!isManualCapture) {
          if (this.liveGrid && typeof this.liveGrid.updateCameraSnapshot === "function") {
            this.liveGrid.updateCameraSnapshot(eventData.camera_id, snapUri);
          }
          if (this.livePlayer && typeof this.livePlayer.updateCameraSnapshot === "function") {
            this.livePlayer.updateCameraSnapshot(eventData.camera_id, snapUri);
          }
        }

        if (isNew) {
          // Never bump counters blind: refresh the server scope aggregates so
          // eventsTotal, badges and density all describe the same filtered set.
          await this.fetchCameraCounts();
          await this.fetchScrubberHistogram();
          await this.fetchFilterCounts();
        } else {
          this._syncScrubber();
        }
        if (this.currentEventItem && this.currentEventItem.id === eventData.id) {
          this.currentEventItem = eventData;
          if (this.eventPlayer) {
            if (eventData.media_uri) {
              this.eventPlayer.loadEvent(eventData);
            } else {
              this.eventPlayer.updateAiDetailsCard(eventData);
            }
          }
        }
      } catch (err) {
        console.warn("Malformed SSE camera_event payload:", err);
      }
    });

    this.sseEventSource.onerror = () => {
      // The browser retries EventSource itself; the pill must not claim Live.
      this.connectionState.failed();
    };
  }

  _matchEventByTarget(eventsList, targetEventId, targetCamId = null) {
    if (!targetEventId || !Array.isArray(eventsList)) return null;
    const cleanTarget = targetEventId.replace(/\.(jpg|jpeg|mp4|gif)$/i, "");
    return (
      eventsList.find((e) => {
        if (e.id === targetEventId || e.id === cleanTarget) return true;
        if (e.snapshot_uri && (e.snapshot_uri.includes(targetEventId) || e.snapshot_uri.includes(cleanTarget))) {
          return true;
        }
        if (e.media_uri && (e.media_uri.includes(targetEventId) || e.media_uri.includes(cleanTarget))) {
          return true;
        }
        return false;
      }) || null
    );
  }

  checkDeepLink(customSearch = null) {
    let search = customSearch !== null ? customSearch : window.location.search;
    if (!search && window.location.hash && window.location.hash.includes("?")) {
      search = window.location.hash.slice(window.location.hash.indexOf("?"));
    }
    if (!search) {
      try {
        if (window.parent && window.parent !== window && window.parent.location.search) {
          search = window.parent.location.search;
        }
      } catch (_) {}
    }

    // If embedded in an iframe and no query found, request deep link from parent window
    if (!search && window.self !== window.top) {
      try {
        window.parent.postMessage({ type: "lookout:request-deep-link" }, "*");
      } catch (_) {}
    }

    const urlParams = new URLSearchParams(search);
    const eventId = urlParams.get("event_id") || urlParams.get("event");
    const camId = urlParams.get("camera_id") || urlParams.get("camera");
    const live = urlParams.get("live") === "true";
    const wantsReview = deepLinkWantsReview(search);

    const path = window.location.pathname;
    const eventMatch = path.match(/\/events\/([^/?#]+)/);
    const camMatch = path.match(/\/cameras\/([^/?#]+)/);

    const targetEventId = eventId || (eventMatch ? eventMatch[1] : null);
    const targetCamId = camId || (camMatch ? camMatch[1] : null);

    if (targetEventId) {
      const found = this._matchEventByTarget(this.events, targetEventId, targetCamId);
      if (found) {
        this.playEvent(found, { openReview: wantsReview });
      }
      fetch(resolveUrl(`/api/events/${encodeURIComponent(targetEventId)}`))
        .then((r) => (r.ok ? r.json() : null))
        .then((ev) => {
          if (ev) {
            const idx = this.events.findIndex((e) => e.id === ev.id);
            if (idx >= 0) {
              this.events[idx] = ev;
            } else {
              this.events.unshift(ev);
            }
            this.timeline.setEvents(this.events);
            if (!found || ev.media_uri !== found.media_uri) {
              this.playEvent(ev, { openReview: wantsReview });
            }
          } else if (!found && targetCamId) {
            const cam = this.cameras.find((c) => c.id === targetCamId);
            if (cam) {
              this.switchToFocus(cam, { autoStartLive: false, fetchTimeline: true });
            }
          }
        })
        .catch(() => {});
      return true;
    } else {
      const recordingCam = urlParams.get("camera_id") || urlParams.get("camera");
      const day = urlParams.get("day");
      const segment = urlParams.get("segment");
      if (recordingCam && day && /^\d{4}-\d{2}-\d{2}$/.test(day)) {
        this.openRecordingDeepLink(recordingCam, day, segment).catch(() => {});
        return true;
      }
    }
    if (targetCamId) {
      const cam = this.cameras.find((c) => c.id === targetCamId);
      if (cam) {
        this.switchToFocus(cam);
        if (live) {
          this.livePlayer.startLive();
        }
        return true;
      }
    }
    return false;
  }

  /** Read only the non-secret viewer preference exposed by the public config
   *  endpoint. Any failure keeps the previous browser-local behaviour. */
  async loadPublicConfig() {
    try {
      const res = await fetch(resolveUrl("/api/config/public"));
      if (!res.ok) return;
      const data = await res.json();
      setDisplayTimezone(typeof data.display_timezone === "string" ? data.display_timezone : "");
      this.updateTimeReadout();
    } catch (err) {
      console.warn("Public viewer config unavailable; using browser-local time", err);
    }
  }

  /** Fetch the zone vocabulary and entity catalog for the search filters. */
  async loadViewerFilterOptions() {
    try {
      const [zonesRes, entitiesRes] = await Promise.all([
        fetch(resolveUrl("/api/zones")),
        fetch(resolveUrl("/api/entities")),
      ]);
      if (zonesRes.ok) {
        const data = await zonesRes.json();
        if (this.eventSearch) this.eventSearch.setZones(data.zones || []);
      }
      if (entitiesRes.ok) {
        const data = await entitiesRes.json();
        if (this.eventSearch) this.eventSearch.setEntities(data.entities || []);
      }
    } catch (err) {
      console.warn("Viewer filter options unavailable; advanced filters stay empty", err);
    }
  }

  async start() {
    await this.refreshAiHealth();
    await this.loadPublicConfig();
    await this.loadViewerFilterOptions();
    await this._restoreSavedSearchBeforeEvents();
    await this.fetchCameras();
    this._finalizePendingSavedSearch();
    this.savedSearchesBar?.refreshSaveState();
    await this.fetchEvents();
    this.connectSse();
    this.checkDeepLink();
    await this.openSettingsFromLocation();
    setInterval(() => this.refreshAiHealth(), 30000);
  }
}

function initApp() {
  initTheme();
  const app = new LookoutApp();
  app.start();
  window.lookoutApp = app;
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initApp);
} else {
  initApp();
}
