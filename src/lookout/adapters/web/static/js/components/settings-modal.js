/**
 * Admin settings modal and face gallery management component.
 */
import { resolveUrl } from "../utils/url.js";
import { apiFetch } from "../utils/api.js";
import { runMutation } from "../utils/mutation.js";
import { confirmDestructive } from "./confirm-dialog.js";
import { ProviderAuthPanel } from "./provider-auth-card.js";
import { NativeDiscoveryPanel } from "./native-discovery.js";
import { emojiInputMarkup, normalizeEmoji } from "../utils/emoji.js";
import { slugifyEntityId } from "../utils/entity-form.js";
import { entityPhotoFilename, entityPhotoUrl } from "../utils/entity-photo.js";
import { entityPhotoMetadata } from "../utils/entity-photo.js";
import { buildCameraSettingsPayload } from "../utils/camera-settings.js";
import { formatAudioCapability } from "../utils/audio-capability.js";
import {
  appendQuietWindow,
  collectQuietWindows,
  renderQuietWindows,
} from "../utils/quiet-hours.js";
import {
  AUDIO_CLASS_MAP_ACCEPT,
  AUDIO_MODEL_ACCEPT,
  audioProvisioningView,
  audioValidationMessage,
  buildAudioUploadForm,
} from "../utils/audio-provisioning.js";
import {
  redactDiagnosticText,
  renderCameraDiagnostics,
  runDiagnosticAction,
} from "./camera-diagnostics.js";
import { dialogFocusableElements, trapTabKey } from "../utils/dialog-controller.js";
import { readThemePreference, setThemePreference } from "../utils/theme.js";
import {
  CORRECTION_ACTIONS,
  renderCorrectionList,
  renderCorrectionSummary,
} from "../utils/story-corrections.js";
import { formatBytes, formatRetentionForecast } from "../utils/recordings.js";
import { renderAiTierStatus } from "../utils/ai-tier-status.js";

export class SettingsModal {
  constructor({
    modalBackdrop,
    onClose,
    onAiModeChanged,
    onFocusViewChanged,
    onCamerasChanged,
    onEntitiesChanged = null,
    toastCenter = null,
    confirmFn = confirmDestructive,
    fetchImpl = apiFetch,
  }) {
    this.modal = modalBackdrop;
    this.onClose = onClose;
    this.onAiModeChanged = onAiModeChanged;
    this.onFocusViewChanged = onFocusViewChanged;
    this.onCamerasChanged = onCamerasChanged;
    this.onEntitiesChanged = onEntitiesChanged;
    this.toastCenter = toastCenter;
    this.confirmFn = confirmFn;
    this.fetchImpl = fetchImpl;
    this._entityCameraIds = null;

    this.focusControlsToggle = this.modal ? this.modal.querySelector("#setting-focus-controls-overlay") : null;
    this.acousticModeSelect = this.modal ? this.modal.querySelector("#setting-acoustic-mode") : null;
    this.eventsCollapsedToggle = this.modal ? this.modal.querySelector("#setting-events-collapsed") : null;

    this.aiSelect = this.modal ? this.modal.querySelector("#setting-ai-mode") : null;
    this.aiFeedback = this.modal ? this.modal.querySelector("#ai-mode-feedback") : null;
    this.aiPrimaryTier = this.modal ? this.modal.querySelector("#ai-primary-tier") : null;
    this.aiEscalationConfig = this.modal ? this.modal.querySelector("#ai-escalation-config") : null;
    this.aiTierStatusList = this.modal ? this.modal.querySelector("#ai-tier-status-list") : null;
    this.faceRecognitionStatus = this.modal
      ? this.modal.querySelector("#face-recognition-status")
      : null;
    this.photoRecognitionStatus = this.modal
      ? this.modal.querySelector("#photo-recognition-status")
      : null;
    this.themeSelect = this.modal ? this.modal.querySelector("#setting-theme-mode") : null;
    this._aiMode = "auto";
    this.dropzone = this.modal ? this.modal.querySelector("#face-dropzone") : null;
    this.facesContainer = this.modal ? (this.modal.querySelector("#face-gallery-list") || this.modal.querySelector("#faces-grid")) : null;
    this.entitiesContainer = this.modal ? this.modal.querySelector("#entity-catalog-list") : null;
    this.entityList = [];
    this.entityCreateForm = this.modal ? this.modal.querySelector("#entity-create-form") : null;
    this.entityCreateType = this.modal ? this.modal.querySelector("#entity-create-type") : null;
    this.entityCreateName = this.modal ? this.modal.querySelector("#entity-create-name") : null;
    this.entityCreateEmoji = this.modal ? this.modal.querySelector("#entity-create-emoji") : null;
    this.entityCreateSpecies = this.modal ? this.modal.querySelector("#entity-create-species") : null;
    this.entityCreateBreed = this.modal ? this.modal.querySelector("#entity-create-breed") : null;
    this.entityCreateMake = this.modal ? this.modal.querySelector("#entity-create-make") : null;
    this.entityCreateModel = this.modal ? this.modal.querySelector("#entity-create-model") : null;
    this.entityCreateColor = this.modal ? this.modal.querySelector("#entity-create-color") : null;
    this.entityCreateLicensePlate = this.modal
      ? this.modal.querySelector("#entity-create-license-plate")
      : null;
    this.entityCreateDescription = this.modal
      ? this.modal.querySelector("#entity-create-description")
      : null;
    this.entityCreateSubmit = this.modal ? this.modal.querySelector("#entity-create-submit") : null;
    this.entityCreateError = this.modal ? this.modal.querySelector("#entity-create-error") : null;
    this.entityCreateRows = this.modal
      ? Array.from(this.modal.querySelectorAll("[data-entity-field]"))
      : [];
    this.integrationsContainer = this.modal ? this.modal.querySelector("#sidecar-integrations-list") : null;
    this.nativeDiscoveryContainer = this.modal ? this.modal.querySelector("#native-discovery-panel") : null;
    this.providerAuthPanel = null;
    this.nativeDiscoveryPanel = null;
    this.cameraNotificationsContainer = this.modal ? this.modal.querySelector("#camera-notifications-list") : null;
    this.cameraDiagnosticsContainer = this.modal ? this.modal.querySelector("#camera-diagnostics-list") : null;
    this.cameraDiagnosticsStatus = this.modal ? this.modal.querySelector("#camera-diagnostics-status") : null;
    this.storyCorrectionsList = this.modal
      ? this.modal.querySelector("#story-corrections-list")
      : null;
    this.storyCorrectionsSummary = this.modal
      ? this.modal.querySelector("#story-corrections-summary")
      : null;
    this.storyCorrectionsEmpty = this.modal
      ? this.modal.querySelector("#story-corrections-empty")
      : null;
    this.storyCorrectionsStatus = this.modal
      ? this.modal.querySelector("#story-corrections-status")
      : null;
    this.storyCorrectionsCameraFilter = this.modal
      ? this.modal.querySelector("#story-corrections-camera-filter")
      : null;
    this.storyCorrectionsActionFilter = this.modal
      ? this.modal.querySelector("#story-corrections-action-filter")
      : null;
    this.storyCorrectionsKindFilter = this.modal
      ? this.modal.querySelector("#story-corrections-kind-filter")
      : null;
    this._storyCorrectionFiltersBound = false;
    this.audioCapabilityStatus = this.modal ? this.modal.querySelector("#audio-capability-status") : null;
    this.audioModelPathEl = this.modal ? this.modal.querySelector("#audio-model-path") : null;
    this.audioClassMapPathEl = this.modal ? this.modal.querySelector("#audio-class-map-path") : null;
    this.audioLastValidationEl = this.modal
      ? this.modal.querySelector("#audio-last-validation")
      : null;
    this.audioEnabledToggle = this.modal ? this.modal.querySelector("#setting-audio-enabled") : null;
    this.audioThresholdInput = this.modal
      ? this.modal.querySelector("#setting-audio-threshold")
      : null;
    this.audioTaxonomyInput = this.modal
      ? this.modal.querySelector("#audio-taxonomy-json")
      : null;
    this.audioControlsSave = this.modal ? this.modal.querySelector("#audio-controls-save") : null;
    this.audioControlsStatus = this.modal
      ? this.modal.querySelector("#audio-controls-status")
      : null;
    this.audioModelFileInput = this.modal
      ? this.modal.querySelector("#audio-model-file")
      : null;
    this.audioClassMapFileInput = this.modal
      ? this.modal.querySelector("#audio-class-map-file")
      : null;
    this.audioValidateBtn = this.modal ? this.modal.querySelector("#audio-validate-btn") : null;
    this.audioUploadBtn = this.modal ? this.modal.querySelector("#audio-upload-btn") : null;
    this.audioValidationStatus = this.modal
      ? this.modal.querySelector("#audio-validation-status")
      : null;
    this.audioCameraList = this.modal ? this.modal.querySelector("#audio-camera-list") : null;
    this.notificationTargetsStatus = this.modal ? this.modal.querySelector("#notification-targets-status") : null;
    this.notificationTargetsList = this.modal ? this.modal.querySelector("#notification-targets-list") : null;
    this.notificationTargetEditorTitle = this.modal
      ? this.modal.querySelector("#notification-target-editor-title")
      : null;
    this.notificationTargetName = this.modal
      ? this.modal.querySelector("#notification-target-name")
      : null;
    this.notificationTargetType = this.modal
      ? this.modal.querySelector("#notification-target-type")
      : null;
    this.notificationTargetDestination = this.modal
      ? this.modal.querySelector("#notification-target-destination")
      : null;
    this.notificationTargetThreat = this.modal
      ? this.modal.querySelector("#notification-target-threat")
      : null;
    this.notificationTargetEnabled = this.modal
      ? this.modal.querySelector("#notification-target-enabled")
      : null;
    this.notificationTargetMaxPerHour = this.modal
      ? this.modal.querySelector("#notification-target-max-per-hour")
      : null;
    this.notificationTargetCooldown = this.modal
      ? this.modal.querySelector("#notification-target-cooldown")
      : null;
    this.notificationTargetSave = this.modal
      ? this.modal.querySelector("#notification-target-save")
      : null;
    this.notificationTargetCancel = this.modal
      ? this.modal.querySelector("#notification-target-cancel")
      : null;
    this.notificationQuietWindows = this.modal
      ? this.modal.querySelector("#notification-quiet-windows")
      : null;
    this.notificationQuietAddWindow = this.modal
      ? this.modal.querySelector("#notification-quiet-add-window")
      : null;
    this.notificationTimezoneStatus = this.modal
      ? this.modal.querySelector("#notification-timezone-status")
      : null;
    this.notificationQuietTimezone = this.modal
      ? this.modal.querySelector("#notification-quiet-timezone")
      : null;
    this.notificationMaxPerHour = this.modal
      ? this.modal.querySelector("#notification-max-per-hour")
      : null;
    this.notificationCooldown = this.modal
      ? this.modal.querySelector("#notification-cooldown")
      : null;
    this.notificationMinConfidence = this.modal
      ? this.modal.querySelector("#notification-min-confidence")
      : null;
    this.notificationEventTypes = this.modal
      ? Array.from(this.modal.querySelectorAll("[data-notification-event-type]"))
      : [];
    this.notificationControlsSave = this.modal
      ? this.modal.querySelector("#notification-controls-save")
      : null;
    this.notificationControlsStatus = this.modal
      ? this.modal.querySelector("#notification-controls-status")
      : null;
    this.notificationEditingName = null;
    this.homeAssistantContainer = this.modal ? this.modal.querySelector("#home-assistant-settings") : null;
    this.publicUrlInput = this.modal ? this.modal.querySelector("#setting-public-url") : null;
    this.savePublicUrlBtn = this.modal ? this.modal.querySelector("#save-public-url-btn") : null;
    this.publicUrlEffective = this.modal
      ? this.modal.querySelector("#public-url-effective")
      : null;
    this.companionAppLinksToggle = this.modal
      ? this.modal.querySelector("#setting-companion-app-links")
      : null;
    this.companionAppEffective = this.modal
      ? this.modal.querySelector("#companion-app-effective")
      : null;
    this.fileInput = this.modal ? this.modal.querySelector("#face-file-input") : null;
    this.catalogDropzone = this.modal ? this.modal.querySelector("#catalog-dropzone") : null;
    this.catalogFileInput = this.modal
      ? this.modal.querySelector("#catalog-file-input")
      : null;
    this.versionLabel = this.modal ? this.modal.querySelector("#settings-version") : null;
    this.versionValue = this.modal ? this.modal.querySelector("#settings-version-value") : null;
    this.currentResetScope = null;
    this._lastFocused = null;
    this.activeSection = "appearance";
    this._loadedSections = new Set();
    this._loadingSections = new Set();
    this._pendingSection = null;
    this.sectionLoaders = {
      appearance: async () => {},
      "ai-runtime": () => this.loadSettings(),
      audio: () => this.loadAudioSettings(),
      "focus-view": async () => {},
      "entity-catalog": () => this.loadEntities(),
      "face-gallery": () => this.loadFaces(),
      "home-assistant": () => this.loadHomeAssistant(),
      "camera-management": () => this.loadCameraManagement(),
      notifications: async () => {
        await Promise.all([this.loadNotificationTargets(), this.loadPublicUrl()]);
      },
      integrations: () => this.loadIntegrations(),
      storage: () => this.loadStorage(),
      hardware: async () => {},
      reset: async () => {},
    };

    this.archiveToggle = this.modal ? this.modal.querySelector("#setting-archive-enabled") : null;
    this.archiveFields = this.modal ? this.modal.querySelector("#archive-settings-fields") : null;
    this.saveStorageBtn = this.modal ? this.modal.querySelector("#save-storage-config-btn") : null;
    this.triggerEvictionBtn = this.modal ? this.modal.querySelector("#trigger-eviction-btn") : null;
    this.feedbackEl = this.modal ? this.modal.querySelector("#storage-action-feedback") : null;
    this.saveCameraRetentionBtn = this.modal
      ? this.modal.querySelector("#save-camera-retention-btn")
      : null;
    const cameraUsageTable = this.modal
      ? this.modal.querySelector("#storage-camera-usage")
      : null;
    this.cameraUsageBody = cameraUsageTable
      ? cameraUsageTable.querySelector("tbody")
      : null;
    this.storageForecastEl = this.modal
      ? this.modal.querySelector("#storage-forecast")
      : null;
    this.cameraOverrideSelect = this.modal
      ? this.modal.querySelector("#storage-override-camera")
      : null;
    this.cameraRetentionFeedback = this.modal
      ? this.modal.querySelector("#camera-retention-feedback")
      : null;
    this.cameraUsage = [];
    this.backupDownloadBtn = this.modal
      ? this.modal.querySelector("#backup-download-btn")
      : null;
    this.backupDownloadSecretsBtn = this.modal
      ? this.modal.querySelector("#backup-download-secrets-btn")
      : null;
    this.backupFileInput = this.modal
      ? this.modal.querySelector("#backup-file-input")
      : null;
    this.backupInspectBtn = this.modal
      ? this.modal.querySelector("#backup-inspect-btn")
      : null;
    this.backupInspectResult = this.modal
      ? this.modal.querySelector("#backup-inspect-result")
      : null;

    // The credentials-only wizard is a separate surface; make its launch link
    // ingress-aware and route Done back into this Integrations section.
    try {
      const credentialManager = document.getElementById("open-credential-manager");
      if (credentialManager) {
        const returnPath = `${window.location.pathname}?open=settings&section=integrations`;
        credentialManager.href = resolveUrl(
          `/setup?source=admin&return=${encodeURIComponent(returnPath)}`
        );
      }
    } catch (_) {
      // The DOM shim used by headless tests may not expose a full window.
    }

    this.bindEvents();
  }

  bindEvents() {
    if (!this.modal) return;

    const closeBtn = this.modal.querySelector("#modal-close-btn");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => this.close());
    }

    const tabs = this.modal.querySelectorAll("[data-settings-tab]");
    tabs.forEach((tab) => {
      tab.addEventListener("click", (event) => {
        if (event.preventDefault) event.preventDefault();
        void this.activateSection(tab.dataset.settingsTab);
      });
    });
    const tablist = this.modal.querySelector(".settings-nav");
    if (tablist) {
      tablist.addEventListener("keydown", (event) => this._handleTabKeydown(event));
    }

    if (this.savePublicUrlBtn) {
      this.savePublicUrlBtn.addEventListener("click", () => {
        void this.savePublicUrl();
      });
    }

    if (this.themeSelect) {
      this.themeSelect.value = readThemePreference();
      this.themeSelect.addEventListener("change", (event) => {
        setThemePreference(event.target.value);
      });
    }

    // Focus view preferences apply immediately and are persisted by the app.
    const focusControls = [
      this.focusControlsToggle,
      this.acousticModeSelect,
      this.eventsCollapsedToggle,
    ].filter(Boolean);
    focusControls.forEach((control) => {
      control.addEventListener("change", () => this._emitFocusViewChange());
    });

    if (this.archiveToggle && this.archiveFields) {
      this.archiveToggle.addEventListener("change", (e) => {
        this.archiveFields.style.display = e.target.checked ? "grid" : "none";
      });
    }

    if (this.saveStorageBtn) {
      this.saveStorageBtn.addEventListener("click", () => this.saveStorageConfig());
    }

    if (this.saveCameraRetentionBtn) {
      this.saveCameraRetentionBtn.addEventListener("click", () =>
        this.saveCameraRetention(),
      );
    }

    if (this.cameraOverrideSelect) {
      this.cameraOverrideSelect.addEventListener("change", () =>
        this.fillCameraRetentionForm(),
      );
    }

    if (this.triggerEvictionBtn) {
      this.triggerEvictionBtn.addEventListener("click", () => this.triggerEviction());
    }

    if (this.backupDownloadBtn) {
      this.backupDownloadBtn.addEventListener("click", () => {
        void this.downloadBackup(false);
      });
    }
    if (this.backupDownloadSecretsBtn) {
      this.backupDownloadSecretsBtn.addEventListener("click", () => {
        void this.downloadBackup(true);
      });
    }
    if (this.backupInspectBtn) {
      this.backupInspectBtn.addEventListener("click", () => {
        void this.inspectBackup();
      });
    }
    if (this.backupFileInput) {
      this.backupFileInput.addEventListener("change", () => {
        if (this.backupInspectResult) this.backupInspectResult.textContent = "";
      });
    }

    if (this.audioModelFileInput) {
      this.audioModelFileInput.accept = AUDIO_MODEL_ACCEPT;
    }
    if (this.audioClassMapFileInput) {
      this.audioClassMapFileInput.accept = AUDIO_CLASS_MAP_ACCEPT;
    }
    if (this.audioControlsSave) {
      this.audioControlsSave.addEventListener("click", () => {
        void this.saveAudioControls();
      });
    }
    if (this.audioValidateBtn) {
      this.audioValidateBtn.addEventListener("click", () => {
        void this.validateAudioPair();
      });
    }
    if (this.audioUploadBtn) {
      this.audioUploadBtn.addEventListener("click", () => {
        void this.uploadAudioModel();
      });
    }

    if (this.notificationTargetSave) {
      this.notificationTargetSave.addEventListener("click", () => {
        void this.saveNotificationTarget();
      });
    }
    if (this.notificationTargetCancel) {
      this.notificationTargetCancel.addEventListener("click", () => {
        this.resetNotificationTargetEditor();
      });
    }
    if (this.notificationControlsSave) {
      this.notificationControlsSave.addEventListener("click", () => {
        void this.saveNotificationControls();
      });
    }
    if (this.notificationQuietAddWindow) {
      this.notificationQuietAddWindow.addEventListener("click", () => {
        appendQuietWindow(this.notificationQuietWindows, {});
      });
    }

    const applyProfileBtn = this.modal.querySelector("#apply-hardware-profile-btn");
    const profileSelect = this.modal.querySelector("#setting-hardware-profile");
    const runBenchBtn = this.modal.querySelector("#run-benchmark-btn");
    const benchFeedback = this.modal.querySelector("#benchmark-feedback");

    if (applyProfileBtn && profileSelect) {
      applyProfileBtn.addEventListener("click", async () => {
        const profile = profileSelect.value;
        const result = await runMutation({
          label: "Apply hardware preset",
          path: "api/system/profile",
          options: {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ profile }),
          },
          fetchImpl: this.fetchImpl,
          toastCenter: this.toastCenter,
          control: applyProfileBtn,
          showProgress: false,
        });
        if (benchFeedback) {
          benchFeedback.style.display = "block";
          if (result.ok) {
            benchFeedback.innerHTML = `<span style="color:#34d399;">✓ Preset <strong>${profile}</strong> applied successfully.</span>`;
          } else {
            benchFeedback.style.display = "block";
            benchFeedback.innerHTML = `<span style="color:#ef4444;">Failed to apply preset.</span>`;
          }
        }
      });
    }

    if (runBenchBtn) {
      runBenchBtn.addEventListener("click", async () => {
        if (benchFeedback) {
          benchFeedback.style.display = "block";
          benchFeedback.textContent = "Running empirical hardware diagnostics...";
        }
        const result = await runMutation({
          label: "Run benchmark",
          path: "api/system/benchmark",
          options: { method: "GET" },
          fetchImpl: this.fetchImpl,
          toastCenter: this.toastCenter,
          control: runBenchBtn,
          showProgress: false,
        });
        const data = result.data || {};
        if (result.ok && benchFeedback) {
          benchFeedback.innerHTML = `
                <div><strong>Transcode FPS:</strong> ${data.transcode_fps} fps | <strong>Edge ML Latency:</strong> ${data.inference_latency_ms} ms | <strong>IOPS:</strong> ${data.sqlite_iops}</div>
                <div style="margin-top:4px;"><strong>Recommended Max Cameras:</strong> ${data.recommended_max_cameras} continuous feeds</div>
                <ul style="margin:4px 0 0 16px;padding:0;">${(data.sizing_recommendations || []).map((r) => `<li>${r}</li>`).join("")}</ul>
              `;
        } else if (benchFeedback && result.error) {
          benchFeedback.innerHTML = `<span style="color:#ef4444;">Benchmark error: ${result.error.message}</span>`;
        }
      });
    }

    const dismissWarningBtn = document.querySelector("#dismiss-storage-warning");
    if (dismissWarningBtn) {
      dismissWarningBtn.addEventListener("click", () => {
        const banner = document.querySelector("#storage-warning-banner");
        if (banner) banner.style.display = "none";
      });
    }

    // Reset section multi-confirmation flow.
    const resetButtons = this.modal ? this.modal.querySelectorAll(".reset-btn") : [];
    resetButtons.forEach((btn) => {
      btn.addEventListener("click", () => this.startReset(btn.getAttribute("data-scope")));
    });
    const resetConfirmBtn = this.modal ? this.modal.querySelector("#reset-confirm-btn") : null;
    if (resetConfirmBtn) {
      resetConfirmBtn.addEventListener("click", () => this.confirmReset());
    }
    const resetCancelBtn = this.modal ? this.modal.querySelector("#reset-cancel-btn") : null;
    if (resetCancelBtn) {
      resetCancelBtn.addEventListener("click", () => this.cancelReset());
    }

    this.modal.addEventListener("click", (e) => {
      if (e.target === this.modal) {
        this.close();
      }
    });

    // Entity-catalog create flow: type-driven conditional rows plus one
    // submit path that runs through the shared mutation runner.
    if (this.entityCreateForm) {
      this.entityCreateForm.addEventListener("submit", (event) => {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        void this.createEntity();
      });
    }
    if (this.entityCreateType) {
      this.entityCreateType.addEventListener("change", () => this._syncEntityCreateFields());
      this._syncEntityCreateFields();
    }

    // Keyboard focus lifecycle: Escape closes, Tab is trapped inside the dialog.
    document.addEventListener("keydown", (event) => this._handleKeydown(event));

    if (this.aiSelect) {
      this.aiSelect.addEventListener("change", async (e) => {
        const newMode = e.target.value;
        const previousMode = this._aiMode;
        const result = await runMutation({
          label: "Update AI mode",
          path: "api/settings/ai-mode",
          options: {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ mode: newMode }),
          },
          fetchImpl: this.fetchImpl,
          toastCenter: this.toastCenter,
          control: this.aiSelect,
          successMessage: "AI mode updated",
          showProgress: false,
        });
        if (result.ok) {
          this._aiMode = newMode;
          this._setAiFeedback("AI mode updated.", "success");
          if (this.onAiModeChanged) {
            this.onAiModeChanged(newMode);
          }
        } else {
          // Never leave the optimistic value selected after a failed save.
          this.aiSelect.value = previousMode;
          const detail = result.error && result.error.message ? ` ${result.error.message}` : "";
          this._setAiFeedback(`Couldn't update AI mode.${detail}`, "error");
        }
      });
    }

    if (this.dropzone && this.fileInput) {
      this.dropzone.addEventListener("click", () => this.fileInput.click());

      this.dropzone.addEventListener("dragover", (e) => {
        e.preventDefault();
        this.dropzone.classList.add("dragover");
      });

      this.dropzone.addEventListener("dragleave", () => {
        this.dropzone.classList.remove("dragover");
      });

      this.dropzone.addEventListener("drop", async (e) => {
        e.preventDefault();
        this.dropzone.classList.remove("dragover");
        if (e.dataTransfer.files && e.dataTransfer.files[0]) {
          await this.uploadFace(e.dataTransfer.files[0]);
        }
      });

      this.fileInput.addEventListener("change", async (e) => {
        if (e.target.files && e.target.files[0]) {
          await this.uploadFace(e.target.files[0]);
        }
      });
    }

    if (this.catalogDropzone && this.catalogFileInput) {
      this.catalogDropzone.addEventListener("click", () => this.catalogFileInput.click());

      this.catalogDropzone.addEventListener("dragover", (e) => {
        e.preventDefault();
        this.catalogDropzone.classList.add("dragover");
      });

      this.catalogDropzone.addEventListener("dragleave", () => {
        this.catalogDropzone.classList.remove("dragover");
      });

      this.catalogDropzone.addEventListener("drop", async (e) => {
        e.preventDefault();
        this.catalogDropzone.classList.remove("dragover");
        if (e.dataTransfer.files && e.dataTransfer.files[0]) {
          await this.uploadCatalogPhoto(e.dataTransfer.files[0]);
        }
      });

      this.catalogFileInput.addEventListener("change", async (e) => {
        if (e.target.files && e.target.files[0]) {
          await this.uploadCatalogPhoto(e.target.files[0]);
        }
      });
    }

    // A rotation can make the 11-tab strip overflow; keep the fade affordance
    // truthful without touching the sticky/layout contract. Resize fires at
    // frame rate while dragging, so coalesce the re-measure.
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      let navResizeTimer = null;
      window.addEventListener("resize", () => {
        if (navResizeTimer) clearTimeout(navResizeTimer);
        navResizeTimer = setTimeout(() => {
          navResizeTimer = null;
          this._syncNavAffordance();
        }, 100);
      });
    }
  }

  _emitFocusViewChange() {
    if (!this.onFocusViewChanged) return;
    const acousticMode = this.acousticModeSelect
      ? this.acousticModeSelect.value
      : "below";
    this.onFocusViewChanged({
      controlsOverlay: this.focusControlsToggle
        ? this.focusControlsToggle.checked
        : true,
      acousticMode,
      acousticPinned: acousticMode === "overlay",
      eventsCollapsed: this.eventsCollapsedToggle
        ? this.eventsCollapsedToggle.checked
        : false,
    });
  }

  /** Mirror the persisted preferences into the Settings controls. */
  setFocusViewPreferences(prefs) {
    if (!prefs) return;
    if (this.focusControlsToggle) {
      this.focusControlsToggle.checked = prefs.controlsOverlay !== false;
    }
    if (this.acousticModeSelect) {
      const mode = prefs.acousticMode === "collapsed" ? "hidden" : prefs.acousticMode;
      this.acousticModeSelect.value =
        ["overlay", "below", "hidden"].indexOf(mode) !== -1 ? mode : "below";
    }
    if (this.eventsCollapsedToggle) {
      this.eventsCollapsedToggle.checked = Boolean(prefs.eventsCollapsed);
    }
  }

  _getFocusableElements() {
    if (!this.modal) return [];
    return dialogFocusableElements(this.modal);
  }

  _focusFirst() {
    const focusables = this._getFocusableElements();
    if (focusables.length) {
      focusables[0].focus();
    } else if (this.modal) {
      this.modal.setAttribute("tabindex", "-1");
      this.modal.focus();
    }
  }

  _trapFocus(event) {
    const focusables = this._getFocusableElements();
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    trapTabKey(event, this.modal, {
      first,
      last,
      focusables,
      shiftKey: event.shiftKey,
    });
  }

  _handleKeydown(event) {
    if (!this.modal || !this.modal.classList.contains("open")) return;
    if (event.key === "Escape") {
      event.preventDefault();
      this.close();
    } else if (event.key === "Tab") {
      this._trapFocus(event);
    }
  }

  _setAiFeedback(message, tone) {
    const el = this.aiFeedback;
    if (!el) return;
    el.textContent = message || "";
    el.hidden = !message;
    el.classList.remove("is-success", "is-error");
    if (tone === "success") {
      el.classList.add("is-success");
    } else if (tone === "error") {
      el.classList.add("is-error");
    }
  }

  _sectionAliases() {
    return {
      ai: "ai-runtime",
      focus: "focus-view",
      catalog: "entity-catalog",
      faces: "face-gallery",
      ha: "home-assistant",
      cameras: "camera-management",
    };
  }

  _normalizeSection(name) {
    const key = typeof name === "string" ? name.trim().toLowerCase() : "";
    const aliases = this._sectionAliases();
    return aliases[key] || key;
  }

  _allTabs() {
    return this.modal ? this.modal.querySelectorAll("[data-settings-tab]") : [];
  }

  _panelFor(key) {
    return this.modal ? this.modal.querySelector(`[data-settings-panel="${key}"]`) : null;
  }

  _initialSection() {
    const requested = this._normalizeSection(this._pendingSection || "");
    this._pendingSection = null;
    return requested && this._panelFor(requested) ? requested : "appearance";
  }

  _showPanel(key) {
    this._allTabs().forEach((tab) => {
      const isActive = tab.dataset.settingsTab === key;
      tab.setAttribute("aria-selected", isActive ? "true" : "false");
      tab.setAttribute("tabindex", isActive ? "0" : "-1");
    });
    const panels = this.modal ? this.modal.querySelectorAll("[data-settings-panel]") : [];
    panels.forEach((panel) => {
      panel.hidden = panel.dataset.settingsPanel !== key;
    });
    const active = Array.from(this._allTabs()).find(
      (tab) => tab.dataset.settingsTab === key
    );
    if (active && typeof active.scrollIntoView === "function") {
      active.scrollIntoView({ block: "nearest", inline: "center" });
    }
    this._syncNavAffordance();
  }

  /** Toggle the overflow fade from real layout metrics, never from markup. */
  _syncNavAffordance() {
    if (!this.modal) return;
    const nav = this.modal.querySelector(".settings-nav");
    if (!nav) return;
    if (!Number.isFinite(Number(nav.scrollWidth)) || !Number.isFinite(Number(nav.clientWidth))) {
      return;
    }
    nav.dataset.scrollable = nav.scrollWidth > nav.clientWidth + 2 ? "true" : "false";
  }

  _setPanelStatus(key, message) {
    const panel = this._panelFor(key);
    if (!panel) return;
    let status = panel.querySelector(".settings-panel-status");
    if (!status) {
      status = document.createElement("p");
      status.className = "settings-panel-status";
      status.setAttribute("role", "status");
      status.setAttribute("aria-live", "polite");
      panel.appendChild(status);
    }
    status.textContent = message || "";
    status.hidden = !message;
  }

  async _ensureSectionLoaded(key) {
    const loader = this.sectionLoaders[key];
    if (!loader) return;
    if (this._loadedSections.has(key) || this._loadingSections.has(key)) return;
    this._loadingSections.add(key);
    this._setPanelStatus(key, "Loading…");
    try {
      await loader();
      this._loadedSections.add(key);
      this._setPanelStatus(key, "");
    } catch (_err) {
      this._setPanelStatus(key, "Couldn't load this section.");
    } finally {
      this._loadingSections.delete(key);
    }
  }

  async activateSection(name) {
    const key = this._normalizeSection(name);
    if (!this._panelFor(key)) return this.activeSection;
    this.activeSection = key;
    this._showPanel(key);
    await this._ensureSectionLoaded(key);
    return key;
  }

  _handleTabKeydown(event) {
    if (!event) return;
    const handled = ["ArrowLeft", "ArrowRight", "Home", "End"];
    if (!handled.includes(event.key)) return;
    const tabs = this._allTabs();
    if (!tabs.length) return;
    let index = tabs.findIndex((tab) => tab.dataset.settingsTab === this.activeSection);
    if (index < 0) index = 0;
    if (event.key === "ArrowRight") {
      index = (index + 1) % tabs.length;
    } else if (event.key === "ArrowLeft") {
      index = (index - 1 + tabs.length) % tabs.length;
    } else if (event.key === "Home") {
      index = 0;
    } else if (event.key === "End") {
      index = tabs.length - 1;
    }
    if (event.preventDefault) event.preventDefault();
    const tab = tabs[index];
    if (tab && typeof tab.focus === "function") tab.focus();
    if (tab) void this.activateSection(tab.dataset.settingsTab);
  }

  openSection(section) {
    this._pendingSection = section;
    return this.open();
  }

  /** Open the entity catalog at one row and focus its Edit control. */
  async openEntity(entityId) {
    const id = typeof entityId === "string" ? entityId.trim() : "";
    if (!this.modal) return null;
    await this.openSection("entity-catalog");
    if (!id || !this.entitiesContainer) return null;
    const rows = Array.from(this.entitiesContainer.querySelectorAll(".entity-row"));
    const row =
      rows.find((candidate) => candidate.dataset && candidate.dataset.entityId === id) || null;
    if (row) {
      if (typeof row.scrollIntoView === "function") row.scrollIntoView({ block: "nearest" });
      const edit = row.querySelector(".entity-edit");
      if (edit && typeof edit.focus === "function") edit.focus();
    }
    return row;
  }

  async open() {
    if (!this.modal) return;
    this._lastFocused = document.activeElement;
    this.modal.classList.add("open");
    this.modal.hidden = false;
    this.modal.inert = false;
    this.modal.removeAttribute("inert");
    this._focusFirst();
    void this.loadVersion();
    this._loadedSections = new Set();
    this._loadingSections = new Set();
    await this.activateSection(this._initialSection());
    this._syncNavAffordance();
  }

  close() {
    if (!this.modal) return;
    if (this.providerAuthPanel) {
      this.providerAuthPanel.closeModals();
    }
    this.modal.classList.remove("open");
    this.modal.hidden = true;
    this.modal.inert = true;
    this.modal.setAttribute("inert", "");
    if (this.onClose) {
      this.onClose();
    }
    if (this._lastFocused && this._lastFocused.isConnected) {
      this._lastFocused.focus();
    }
  }

  async startReset(scope) {
    this.currentResetScope = scope;
    const summaryEl = this.modal ? this.modal.querySelector("#reset-impact-summary") : null;
    const confirmBtn = this.modal ? this.modal.querySelector("#reset-confirm-btn") : null;
    if (confirmBtn) confirmBtn.disabled = true;
    const result = await runMutation({
      label: "Reset preview",
      path: "api/system/reset/preview",
      options: {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope }),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: null,
      showProgress: false,
    });
    if (result.ok) {
      const data = result.data || {};
      if (summaryEl) {
        summaryEl.textContent =
          data.summary ||
          data.impact_summary ||
          data.impact ||
          "Preview available. Confirm below to continue.";
      }
      if (confirmBtn) confirmBtn.disabled = false;
    } else if (summaryEl) {
      summaryEl.textContent = `Preview failed: ${
        (result.error && result.error.message) || "request failed"
      }`;
    }
    const wrap = this.modal ? this.modal.querySelector("#reset-confirm-wrap") : null;
    if (wrap) wrap.style.display = "block";
    const input = this.modal ? this.modal.querySelector("#reset-confirm-input") : null;
    if (input) input.value = "";
  }

  cancelReset() {
    const wrap = this.modal ? this.modal.querySelector("#reset-confirm-wrap") : null;
    if (wrap) wrap.style.display = "none";
    this.currentResetScope = null;
  }

  async confirmReset() {
    const input = this.modal ? this.modal.querySelector("#reset-confirm-input") : null;
    if (!input || input.value !== "RESET") {
      window.alert('Type "RESET" to confirm.');
      return;
    }
    // Second confirmation dialog.
    if (!window.confirm("This action cannot be undone. Proceed?")) {
      return;
    }
    const scope = this.currentResetScope;
    const confirmBtn = this.modal ? this.modal.querySelector("#reset-confirm-btn") : null;
    const result = await runMutation({
      label: "Reset",
      path: "api/system/reset/execute",
      options: {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: "RESET", scope }),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control: confirmBtn,
      successMessage: "Reset complete",
      progressMessage: "Resetting…",
    });
    if (result.ok) {
      await this.open();
    }
    const wrap = this.modal ? this.modal.querySelector("#reset-confirm-wrap") : null;
    if (wrap) wrap.style.display = "none";
  }

  async _ensureEntityCameraIds() {
    if (Array.isArray(this._entityCameraIds)) return this._entityCameraIds;
    try {
      const res = await fetch(resolveUrl("/api/cameras"));
      if (!res || !res.ok) {
        this._entityCameraIds = [];
        return this._entityCameraIds;
      }
      const data = await res.json();
      const cameras = Array.isArray(data.cameras) ? data.cameras : [];
      this._entityCameraIds = cameras
        .map((camera) => String((camera && camera.id) || "").trim())
        .filter(Boolean);
    } catch (_err) {
      this._entityCameraIds = [];
    }
    return this._entityCameraIds;
  }

  async loadEntities() {
    if (!this.entitiesContainer) return;
    try {
      await this._ensureEntityCameraIds();
      const res = await fetch(resolveUrl("/api/entities"));
      if (!res.ok) return;
      const data = await res.json();
      this.entitiesContainer.innerHTML = "";

      const entities = data.entities || [];
      this.entityList = entities;
      if (typeof this.onEntitiesChanged === "function") {
        this.onEntitiesChanged(entities);
      }
      if (entities.length === 0) {
        this.entitiesContainer.innerHTML =
          '<span class="text-muted" style="font-size:0.75rem;">No catalog entities enrolled yet</span>';
        return;
      }

      const defaultEmoji = {
        resident: "👤",
        pet: "🐶",
        vehicle: "🚗",
        thing: "📦",
      };

      entities.forEach((ent) => {
        const row = document.createElement("div");
        row.className = "entity-row";
        row.dataset.entityId = ent.id;

        const renderView = () => {
          const icon = ent.emoji || defaultEmoji[ent.entity_type] || "👤";
          row.innerHTML = `
            <div class="entity-meta">
              <span>${icon}</span>
              <div>
                <div style="font-size:0.8125rem;font-weight:600;">${ent.name}</div>
                <div class="text-muted" style="font-size:0.6875rem;">${ent.entity_type} ${ent.species ? `(${ent.species})` : ""}</div>
              </div>
            </div>
            <div class="entity-actions">
              <button class="btn entity-edit" style="padding:2px 6px;font-size:0.6875rem;" title="Edit entity">Edit</button>
              <button class="btn entity-delete" style="padding:2px 6px;font-size:0.6875rem;" title="Delete entity">✕</button>
            </div>
          `;
          this._renderEntityPhotos(row, ent);

          row.querySelector(".entity-edit").addEventListener("click", renderEdit);
          row.querySelector(".entity-delete").addEventListener("click", async (ev) => {
            const confirmOptions = {
              title: "Delete this entity?",
              body: `Delete “${ent.name}” from the entity catalog? This removes the catalog record.`,
              confirmLabel: "Delete entity",
              cancelLabel: "Cancel",
            };
            const confirmed = await (this.confirmFn === confirmDestructive
              ? confirmDestructive(confirmOptions)
              : this.confirmFn(confirmOptions));
            if (!confirmed) return;
            const snapshot = {
              id: ent.id,
              name: ent.name,
              emoji: ent.emoji,
              entity_type: ent.entity_type,
              species: ent.species,
              attributes: ent.attributes || {},
              enrolled_photos: ent.enrolled_photos || [],
              enrolled_faces: ent.enrolled_faces || [],
            };
            const result = await runMutation({
              label: `Delete ${ent.name}`,
              path: `api/entities/${encodeURIComponent(ent.id)}`,
              options: { method: "DELETE" },
              fetchImpl: this.fetchImpl,
              toastCenter: this.toastCenter,
              control: ev.currentTarget || ev.target || null,
              showProgress: false,
              successMessage: `Deleted ${ent.name}`,
              undo: {
                label: "Undo",
                onClick: async () => {
                  await runMutation({
                    label: "Restore entity",
                    path: "api/entities",
                    options: {
                      method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify(snapshot),
                    },
                    fetchImpl: this.fetchImpl,
                    toastCenter: this.toastCenter,
                    showProgress: false,
                    successMessage: `Restored ${ent.name}`,
                  });
                  await this.loadEntities();
                },
              },
            });
            if (result.ok) await this.loadEntities();
          });
        };

        const renderEdit = () => {
          const currentEmoji = ent.emoji || defaultEmoji[ent.entity_type] || "👤";
          row.innerHTML = `
            <div class="entity-edit-form">
              <div class="entity-edit-identity">
                ${emojiInputMarkup({
                  value: currentEmoji,
                  title: "Emoji",
                  className: "entity-emoji-input",
                })}
                <input class="input-control entity-name-input" type="text" value="${ent.name}" title="Name" />
              </div>
              <div class="entity-edit-actions">
                <button class="btn btn-primary entity-save">Save</button>
                <button class="btn entity-cancel">Cancel</button>
              </div>
            </div>
            <div class="entity-edit-error" role="alert" hidden></div>
          `;

          row.querySelector(".entity-cancel").addEventListener("click", renderView);
          row.querySelector(".entity-save").addEventListener("click", async (ev) => {
            const name = row.querySelector(".entity-name-input").value.trim() || ent.name;
            const emoji =
              normalizeEmoji(row.querySelector(".entity-emoji-input").value) || currentEmoji;
            const errorEl = row.querySelector(".entity-edit-error");
            if (errorEl) {
              errorEl.hidden = true;
              errorEl.textContent = "";
            }
            const result = await runMutation({
              label: `Save ${ent.name}`,
              path: "api/entities",
              options: {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  id: ent.id,
                  name: name,
                  emoji: emoji,
                  entity_type: ent.entity_type,
                  species: ent.species,
                  attributes: ent.attributes || {},
                  enrolled_photos: ent.enrolled_photos || [],
                  enrolled_faces: ent.enrolled_faces || [],
                }),
              },
              fetchImpl: this.fetchImpl,
              toastCenter: this.toastCenter,
              control: ev.currentTarget || ev.target || null,
              showProgress: false,
            });
            if (result.ok) {
              await this.loadEntities();
            } else if (errorEl) {
              errorEl.textContent =
                (result.error && result.error.message) || "Couldn't save entity.";
              errorEl.hidden = false;
            }
          });
        };

        renderView();
        this.entitiesContainer.appendChild(row);
      });
    } catch (err) {
      console.warn("Failed to load entities:", err);
    }
  }

  /**
   * Append reference-photo controls for a resident, pet, or vehicle row.
   *
   * Only entity types with a matcher class show the surface; `thing` and
   * unknown types stay excluded. Every thumbnail is the servable URL the
   * matcher reads, with view, remove, and add controls.
   */
  _renderEntityPhotos(row, ent) {
    if (!row || !ent) return;
    if (!["resident", "pet", "vehicle"].includes(ent.entity_type)) return;

    const wrap = document.createElement("div");
    wrap.className = "entity-photos";

    const grid = document.createElement("div");
    grid.className = "faces-grid";
    const photos = Array.isArray(ent.enrolled_photos) ? ent.enrolled_photos : [];
    const placeholderUrl = resolveUrl("/static/placeholder.jpg");

    photos.forEach((photo) => {
      const filename = entityPhotoFilename(photo);
      if (!filename) return;
      const card = document.createElement("div");
      card.className = "face-card";
      const photoUrl = resolveUrl(entityPhotoUrl(ent.id, photo));
      const metadata = entityPhotoMetadata(photo);

      const img = document.createElement("img");
      img.className = "face-img";
      img.src = photoUrl;
      img.alt = ent.name;
      img.addEventListener("error", () => {
        img.src = placeholderUrl;
      });

      const view = document.createElement("a");
      view.className = "face-img-link";
      view.href = photoUrl;
      view.target = "_blank";
      view.rel = "noopener";
      view.title = "View reference photo";
      view.textContent = "View";

      const del = document.createElement("button");
      del.className = "face-card-del";
      del.title = "Delete photo";
      del.textContent = "✕";
      del.addEventListener("click", async (ev) => {
        const confirmed = await this.confirmFn({
          title: "Delete this photo?",
          body: `Delete “${filename}” from ${ent.name}? The image cannot be restored.`,
          confirmLabel: "Delete photo",
          cancelLabel: "Cancel",
        });
        if (!confirmed) return;
        const result = await runMutation({
          label: `Delete ${ent.name} photo`,
          path: `api/entities/${encodeURIComponent(ent.id)}/photos/${encodeURIComponent(filename)}`,
          options: { method: "DELETE" },
          fetchImpl: this.fetchImpl,
          toastCenter: this.toastCenter,
          control: ev.currentTarget || ev.target || null,
          showProgress: false,
          successMessage: "Photo deleted",
        });
        if (result.ok) await this.loadEntities();
      });

      if (metadata.cameraId || metadata.kind !== "unknown") {
        const badges = document.createElement("div");
        badges.className = "entity-photo-badges";
        if (metadata.cameraId) {
          const cameraBadge = document.createElement("span");
          cameraBadge.className = "entity-photo-badge";
          cameraBadge.dataset.entityPhotoBadge = "camera";
          cameraBadge.textContent = metadata.cameraId;
          badges.appendChild(cameraBadge);
        }
        if (metadata.kind !== "unknown") {
          const kindBadge = document.createElement("span");
          kindBadge.className = "entity-photo-badge";
          kindBadge.dataset.entityPhotoBadge = "kind";
          kindBadge.textContent = metadata.kind;
          badges.appendChild(kindBadge);
        }
        card.appendChild(badges);
      }

      card.appendChild(img);
      card.appendChild(view);
      card.appendChild(del);
      grid.appendChild(card);
    });

    const controls = document.createElement("div");
    controls.className = "entity-photo-controls";

    const cameraLabel = document.createElement("label");
    cameraLabel.className = "entity-photo-control";
    cameraLabel.textContent = "Camera";
    const cameraSelect = document.createElement("select");
    cameraSelect.className = "input-control entity-photo-camera";
    cameraSelect.title = "Reference camera scope";
    cameraSelect.dataset.entityPhotoCamera = "1";
    const globalOption = document.createElement("option");
    globalOption.value = "";
    globalOption.textContent = "Global / any camera";
    cameraSelect.appendChild(globalOption);
    const cameraIds = Array.isArray(this._entityCameraIds) ? [...this._entityCameraIds] : [];
    photos.forEach((photo) => {
      const cameraId = entityPhotoMetadata(photo).cameraId;
      if (cameraId && !cameraIds.includes(cameraId)) cameraIds.push(cameraId);
    });
    cameraIds.forEach((cameraId) => {
      const option = document.createElement("option");
      option.value = cameraId;
      option.textContent = cameraId;
      cameraSelect.appendChild(option);
    });
    cameraLabel.appendChild(cameraSelect);

    const kindLabel = document.createElement("label");
    kindLabel.className = "entity-photo-control";
    kindLabel.textContent = "Kind";
    const kindSelect = document.createElement("select");
    kindSelect.className = "input-control entity-photo-kind";
    kindSelect.title = "Reference lighting domain";
    kindSelect.dataset.entityPhotoKind = "1";
    ["unknown", "color", "ir", "night"].forEach((kind) => {
      const option = document.createElement("option");
      option.value = kind;
      option.textContent = kind;
      kindSelect.appendChild(option);
    });
    kindSelect.value = "unknown";
    kindLabel.appendChild(kindSelect);

    controls.appendChild(cameraLabel);
    controls.appendChild(kindLabel);

    const addBtn = document.createElement("button");
    addBtn.className = "btn";
    addBtn.textContent = "Add photo";
    addBtn.title = `Add a reference photo for ${ent.name}`;
    addBtn.dataset.entityPhotoAdd = "1";

    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/jpeg,image/png,image/webp,image/bmp,image/gif";
    input.dataset.entityPhotoInput = "1";
    input.hidden = true;

    addBtn.addEventListener("click", () => input.click());
    input.addEventListener("change", async () => {
      const file = input.files && input.files[0];
      if (!file) return;
      await this._uploadEntityPhoto(ent, file, this._rowEntityPhotoMetadata(row));
      input.value = "";
    });

    row.addEventListener("dragover", (event) => {
      event.preventDefault();
      row.classList.add("dragover");
    });
    row.addEventListener("dragleave", () => {
      row.classList.remove("dragover");
    });
    row.addEventListener("drop", async (event) => {
      event.preventDefault();
      row.classList.remove("dragover");
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) await this._uploadEntityPhoto(ent, file, this._rowEntityPhotoMetadata(row));
    });

    wrap.appendChild(grid);
    wrap.appendChild(controls);
    wrap.appendChild(addBtn);
    wrap.appendChild(input);
    row.appendChild(wrap);
  }

  _rowEntityPhotoMetadata(row) {
    const cameraSelect = row ? row.querySelector("[data-entity-photo-camera]") : null;
    const kindSelect = row ? row.querySelector("[data-entity-photo-kind]") : null;
    const cameraValue = cameraSelect ? String(cameraSelect.value || "").trim() : "";
    const kindValue = kindSelect ? String(kindSelect.value || "unknown").trim().toLowerCase() : "";
    return {
      cameraId: cameraValue || null,
      kind: kindValue || "unknown",
    };
  }

  async _uploadEntityPhoto(ent, file, metadata = {}) {
    const formData = new FormData();
    formData.append("file", file);
    const meta = metadata && typeof metadata === "object" ? metadata : {};
    const rawCamera = meta.cameraId ?? meta.camera_id;
    const cameraId = rawCamera == null ? "" : String(rawCamera).trim();
    const rawKind = meta.kind == null ? "unknown" : String(meta.kind).trim().toLowerCase();
    const kind = rawKind || "unknown";
    if (cameraId) formData.append("camera_id", cameraId);
    if (kind !== "unknown") formData.append("kind", kind);
    const result = await runMutation({
      label: `Upload ${ent.name} photo`,
      path: `api/entities/${encodeURIComponent(ent.id)}/photos`,
      options: { method: "POST", body: formData },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
      successMessage: "Photo uploaded",
    });
    if (result.ok) await this.loadEntities();
    return result;
  }

  /** Derive the drop target: an existing resident by display name, else a new id. */
  _catalogDropTarget(file) {
    const stem = String((file && file.name) || "")
      .replace(/\.[^.]+$/, "")
      .replace(/[-_]+/g, " ")
      .trim();
    const displayName = stem || "Resident";
    const entities = Array.isArray(this.entityList) ? this.entityList : [];
    const existing = entities.find(
      (entity) =>
        entity &&
        entity.entity_type === "resident" &&
        String(entity.name || "").toLowerCase() === displayName.toLowerCase()
    );
    if (existing) {
      return { id: String(existing.id), name: String(existing.name || displayName) };
    }
    const existingIds = entities.map((entity) => entity && entity.id).filter(Boolean);
    return { id: slugifyEntityId(displayName, "resident", existingIds), name: displayName };
  }

  /** Upload a catalog drop, creating or updating the resident in one request. */
  async uploadCatalogPhoto(file) {
    const target = this._catalogDropTarget(file);
    const formData = new FormData();
    formData.append("file", file);
    formData.append("name", target.name);
    formData.append("entity_type", "resident");
    const result = await runMutation({
      label: `Upload ${target.name} photo`,
      path: `api/entities/${encodeURIComponent(target.id)}/photos`,
      options: { method: "POST", body: formData },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
      successMessage: "Reference photo added",
    });
    if (result.ok) await this.loadEntities();
    return result;
  }

  _entityFieldValue(element) {
    if (!element) return "";
    return String(element.value ?? "").trim();
  }

  /** Show only the conditional create rows belonging to the selected type. */
  _syncEntityCreateFields() {
    const type = (this.entityCreateType && this.entityCreateType.value) || "resident";
    this.entityCreateRows.forEach((row) => {
      if (!row) return;
      const field =
        (row.dataset && row.dataset.entityField) ||
        (typeof row.getAttribute === "function" ? row.getAttribute("data-entity-field") : null);
      row.hidden = field !== type;
    });
  }

  /**
   * Build the create payload, or `null` when the display name is blank.
   *
   * The id is derived client-side so re-submitting the same name edits the
   * existing row instead of duplicating it; the server keeps upsert semantics.
   */
  _entityCreatePayload() {
    const name = this._entityFieldValue(this.entityCreateName);
    if (!name) return null;
    const type = (this.entityCreateType && this.entityCreateType.value) || "resident";
    const attributes = {};
    if (type === "pet") {
      const breed = this._entityFieldValue(this.entityCreateBreed);
      if (breed) attributes.breed = breed;
    } else if (type === "vehicle") {
      const make = this._entityFieldValue(this.entityCreateMake);
      const model = this._entityFieldValue(this.entityCreateModel);
      const color = this._entityFieldValue(this.entityCreateColor);
      const plate = this._entityFieldValue(this.entityCreateLicensePlate);
      if (make) attributes.make = make;
      if (model) attributes.model = model;
      if (color) attributes.color = color;
      if (plate) attributes.license_plate = plate;
    } else if (type === "thing") {
      const description = this._entityFieldValue(this.entityCreateDescription);
      if (description) attributes.description = description;
    }
    const species = type === "pet" ? this._entityFieldValue(this.entityCreateSpecies) : "";
    const existingIds = Array.isArray(this.entityList)
      ? this.entityList.map((entity) => entity && entity.id).filter(Boolean)
      : [];
    return {
      id: slugifyEntityId(name, type, existingIds),
      name: name,
      entity_type: type,
      species: species || null,
      attributes: attributes,
      emoji:
        normalizeEmoji(this.entityCreateEmoji ? this.entityCreateEmoji.value : "") ||
        this._defaultEntityEmoji(type),
    };
  }

  _defaultEntityEmoji(type) {
    const defaults = { resident: "👤", pet: "🐶", vehicle: "🚗", thing: "📦" };
    return defaults[type] || "👤";
  }

  /** Validate client-side, then POST through `runMutation` and refresh the list. */
  async createEntity() {
    if (this.entityCreateError) {
      this.entityCreateError.hidden = true;
      this.entityCreateError.textContent = "";
    }
    const payload = this._entityCreatePayload();
    if (!payload) {
      if (this.entityCreateError) {
        this.entityCreateError.textContent = "Enter a name for the entity.";
        this.entityCreateError.hidden = false;
      }
      return;
    }
    const result = await runMutation({
      label: `Add ${payload.name}`,
      path: "api/entities",
      options: {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control: this.entityCreateSubmit,
      showProgress: false,
      successMessage: `Added ${payload.name}`,
    });
    if (result.ok) {
      this.resetEntityCreateForm();
      await this.loadEntities();
    } else if (this.entityCreateError) {
      this.entityCreateError.textContent =
        (result.error && result.error.message) || "Couldn't add entity.";
      this.entityCreateError.hidden = false;
    }
  }

  /** Clear the create inputs while keeping the selected type for quick repeats. */
  resetEntityCreateForm() {
    [
      this.entityCreateName,
      this.entityCreateEmoji,
      this.entityCreateSpecies,
      this.entityCreateBreed,
      this.entityCreateMake,
      this.entityCreateModel,
      this.entityCreateColor,
      this.entityCreateLicensePlate,
      this.entityCreateDescription,
    ].forEach((element) => {
      if (element) element.value = "";
    });
    if (this.entityCreateError) {
      this.entityCreateError.hidden = true;
      this.entityCreateError.textContent = "";
    }
    this._syncEntityCreateFields();
  }

  _setVersionLabel(version) {
    const known = typeof version === "string" && version.trim() !== "";
    const label = known ? version.trim() : "unknown";
    const state = known ? "known" : "unknown";
    if (this.versionLabel) {
      this.versionLabel.textContent = known ? `Version ${label}` : "Version unknown";
      this.versionLabel.dataset.versionState = state;
    }
    if (this.versionValue) {
      this.versionValue.textContent = label;
      this.versionValue.dataset.versionState = state;
    }
  }

  async loadVersion() {
    if (!this.versionLabel && !this.versionValue) return;
    this._setVersionLabel("");
    try {
      const res = await this.fetchImpl("api/health");
      if (!res || typeof res.json !== "function") return;
      // A hard runtime failure still returns 503 with a body carrying `version`.
      const data = await res.json();
      const version = data && typeof data.version === "string" ? data.version : "";
      this._setVersionLabel(version);
    } catch (_err) {
      // Health is optional telemetry; the fallback text already rendered.
    }
  }

  async loadSettings() {
    try {
      const res = await fetch(resolveUrl("/api/settings/ai-mode"));
      if (res.ok) {
        const data = await res.json();
        if (this.aiSelect && data.active_mode && !this.aiSelect.disabled) {
          this.aiSelect.value = data.active_mode;
          this._aiMode = data.active_mode;
        }
        renderAiTierStatus(
          {
            primaryEl: this.aiPrimaryTier,
            escalationEl: this.aiEscalationConfig,
            listEl: this.aiTierStatusList,
          },
          data
        );
      }
    } catch (err) {
      console.warn("Could not load AI mode setting:", err);
    }
    try {
      const visionRes = await this.fetchImpl("api/settings/vision");
      if (visionRes && visionRes.ok && typeof visionRes.json === "function") {
        const vision = await visionRes.json();
        const face = vision && typeof vision.face === "object" ? vision.face : {};
        const photo = vision && typeof vision.photo === "object" ? vision.photo : {};
        if (this.faceRecognitionStatus) {
          const parts = [
            `Face recognition: ${face.available ? "available" : "unavailable"}`,
          ];
          if (face.backend) parts.push(`backend ${face.backend}`);
          if (face.reason) parts.push(`reason ${face.reason}`);
          this.faceRecognitionStatus.textContent = parts.join(" · ");
          this.faceRecognitionStatus.classList.toggle("is-error", !face.available);
        }
        if (this.photoRecognitionStatus) {
          const parts = [
            `Photo recognition: ${photo.available ? "available" : "unavailable"}`,
          ];
          if (photo.backend) parts.push(`backend ${photo.backend}`);
          if (photo.fallback_reason) parts.push(`fallback ${photo.fallback_reason}`);
          else if (photo.reason) parts.push(`reason ${photo.reason}`);
          this.photoRecognitionStatus.textContent = parts.join(" · ");
          this.photoRecognitionStatus.classList.toggle("is-error", !photo.available);
        }
      }
    } catch (_err) {
      // Identity status is informational telemetry; AI mode remains usable.
    }
  }

  async loadAudioSettings() {
    if (!this.audioCapabilityStatus && !this.audioModelPathEl && !this.audioCameraList) {
      return;
    }
    try {
      const res = await this.fetchImpl("api/settings/audio");
      if (!res || !res.ok) {
        this._setAudioCapabilityStatus(
          `Audio settings unavailable (HTTP ${res ? res.status : 0})`
        );
        return;
      }
      const payload = await res.json();
      this._renderAudioSettings(payload);
      await this.loadAudioCameras();
    } catch (_err) {
      this._setAudioCapabilityStatus("Audio settings unavailable");
    }
  }

  _setAudioCapabilityStatus(message) {
    if (!this.audioCapabilityStatus) return;
    const unavailable = message.startsWith("Unavailable") || message.includes("unavailable");
    this.audioCapabilityStatus.textContent = message;
    this.audioCapabilityStatus.classList.toggle("is-error", unavailable);
  }

  _renderAudioSettings(payload) {
    const view = audioProvisioningView(payload);
    this._audioView = view;
    if (this.audioCapabilityStatus) {
      const parts = [view.available ? "Available" : "Unavailable"];
      if (!view.available && view.reason) parts.push(`reason: ${view.reason}`);
      if (view.classCount !== null && view.classCount !== undefined) {
        parts.push(`${view.classCount} classes`);
      }
      this.audioCapabilityStatus.textContent = parts.join(" · ");
      this.audioCapabilityStatus.classList.toggle("is-error", !view.available);
    }
    if (this.audioModelPathEl) {
      this.audioModelPathEl.textContent = view.modelPath || "not configured";
    }
    if (this.audioClassMapPathEl) {
      this.audioClassMapPathEl.textContent = view.classMapPath || "not configured";
    }
    if (this.audioLastValidationEl) {
      if (!view.lastValidation) {
        this.audioLastValidationEl.textContent = "No validation recorded yet";
      } else {
        const stamp = view.lastValidation.checkedAt || "";
        this.audioLastValidationEl.textContent = `${stamp ? `${stamp} — ` : ""}${audioValidationMessage(
          view.lastValidation
        )}`;
      }
    }
    if (this.audioEnabledToggle) this.audioEnabledToggle.checked = view.enabled;
    if (this.audioThresholdInput) {
      this.audioThresholdInput.value =
        view.confidenceThreshold === null || view.confidenceThreshold === undefined
          ? ""
          : String(view.confidenceThreshold);
    }
    if (this.audioTaxonomyInput) {
      try {
        this.audioTaxonomyInput.value = JSON.stringify(view.soundLabelCategories, null, 2);
      } catch (_err) {
        this.audioTaxonomyInput.value = "{}";
      }
    }
    return view;
  }

  _setAudioControlsStatus(message, isError) {
    if (!this.audioControlsStatus) return;
    this.audioControlsStatus.textContent = message || "";
    this.audioControlsStatus.classList.toggle("is-error", Boolean(isError));
  }

  _setAudioValidationStatus(message, isError) {
    if (!this.audioValidationStatus) return;
    this.audioValidationStatus.textContent = message || "";
    this.audioValidationStatus.classList.toggle("is-error", Boolean(isError));
  }

  _audioUploadForm() {
    const modelFile = this.audioModelFileInput?.files
      ? this.audioModelFileInput.files[0]
      : null;
    const classMapFile = this.audioClassMapFileInput?.files
      ? this.audioClassMapFileInput.files[0]
      : null;
    try {
      return buildAudioUploadForm({ modelFile, classMapFile });
    } catch (err) {
      this._setAudioValidationStatus(err && err.message ? err.message : "Choose files first", true);
      return null;
    }
  }

  async saveAudioControls() {
    if (!this.audioControlsSave) return null;
    let taxonomy = {};
    if (this.audioTaxonomyInput && this.audioTaxonomyInput.value.trim()) {
      try {
        taxonomy = JSON.parse(this.audioTaxonomyInput.value);
      } catch (_err) {
        this._setAudioControlsStatus("Taxonomy must be valid JSON", true);
        return null;
      }
    }
    const thresholdValue = this.audioThresholdInput ? this.audioThresholdInput.value : "";
    const payload = {
      enabled: Boolean(this.audioEnabledToggle && this.audioEnabledToggle.checked),
      sound_label_categories: taxonomy,
    };
    if (thresholdValue !== "") payload.confidence_threshold = Number(thresholdValue);
    const result = await runMutation({
      label: "Save audio settings",
      path: "api/settings/audio",
      options: {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control: this.audioControlsSave,
      showProgress: false,
      successMessage: "Audio settings saved",
    });
    if (result.ok) {
      this._setAudioControlsStatus("Saved", false);
      await this.loadAudioSettings();
    } else {
      this._setAudioControlsStatus(
        `Couldn't save: ${(result.error && result.error.message) || "failed"}`,
        true
      );
    }
    return result;
  }

  async validateAudioPair() {
    const form = this._audioUploadForm();
    if (!form) return null;
    let response = null;
    try {
      response = await this.fetchImpl("api/settings/audio/model/validate", {
        method: "POST",
        body: form,
      });
    } catch (err) {
      this._setAudioValidationStatus(
        `Validation failed: ${(err && err.message) || "request failed"}`,
        true
      );
      return null;
    }
    const payload = response && typeof response.json === "function" ? await response.json() : null;
    const validation = payload && payload.validation ? payload.validation : payload;
    if (!validation) {
      this._setAudioValidationStatus("Validation failed: empty response", true);
      return null;
    }
    this._setAudioValidationStatus(
      audioValidationMessage(validation),
      !validation.valid
    );
    return validation;
  }

  async uploadAudioModel() {
    const form = this._audioUploadForm();
    if (!form) return null;
    let response = null;
    try {
      // Never set Content-Type manually: FormData supplies the boundary.
      response = await this.fetchImpl("api/settings/audio/model", {
        method: "POST",
        body: form,
      });
    } catch (err) {
      this._setAudioValidationStatus(
        `Upload failed: ${(err && err.message) || "request failed"}`,
        true
      );
      return null;
    }
    const payload = response && typeof response.json === "function" ? await response.json() : null;
    if (!response || !response.ok) {
      const validation = payload || { valid: false, reason: `http_${response ? response.status : 0}` };
      this._setAudioValidationStatus(audioValidationMessage(validation), true);
      return null;
    }
    if (payload && payload.validation) {
      this._setAudioValidationStatus(audioValidationMessage(payload.validation), false);
    }
    await this.loadAudioSettings();
    return payload;
  }

  async selectAudioPair(modelFile, classMapFile) {
    if (!modelFile || !classMapFile) return null;
    const result = await runMutation({
      label: "Select audio model pair",
      path: "api/settings/audio/model/select",
      options: {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model_file: modelFile, class_map_file: classMapFile }),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
    });
    if (result.ok) await this.loadAudioSettings();
    return result;
  }

  async loadAudioCameras() {
    if (!this.audioCameraList) return;
    try {
      const res = await this.fetchImpl("api/cameras");
      if (!res || !res.ok) {
        this.audioCameraList.textContent = "Camera list unavailable";
        return;
      }
      const data = await res.json();
      const cameras = Array.isArray(data.cameras) ? data.cameras : [];
      this.audioCameraList.textContent = "";
      if (cameras.length === 0) {
        this.audioCameraList.textContent = "No cameras configured";
        return;
      }
      const triStateValue = (value) =>
        value === true ? "true" : value === false ? "false" : "";
      cameras.forEach((cam) => {
        const card = document.createElement("div");
        card.className = "camera-notification-card";
        const header = document.createElement("div");
        header.className = "cam-notif-header";
        const title = document.createElement("div");
        title.className = "cam-notif-title";
        title.textContent = cam.name || cam.id;
        header.appendChild(title);
        const flags = document.createElement("div");
        flags.className = "cam-notif-flags";

        const recordLabel = document.createElement("label");
        const recordText = document.createElement("span");
        recordText.textContent = "Record audio";
        const recordSelect = document.createElement("select");
        recordSelect.className = "input-control";
        [
          ["", "Inherit"],
          ["true", "On"],
          ["false", "Off"],
        ].forEach(([value, label]) => {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = label;
          recordSelect.appendChild(option);
        });
        recordSelect.value = triStateValue(cam.record_audio);
        recordLabel.appendChild(recordText);
        recordLabel.appendChild(recordSelect);

        const label = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = cam.audio_classification_enabled !== false;
        const text = document.createElement("span");
        text.textContent = "Acoustic classification";
        label.appendChild(checkbox);
        label.appendChild(text);
        flags.appendChild(recordLabel);
        flags.appendChild(label);

        const capability = document.createElement("div");
        capability.className = "cam-notif-status";
        capability.textContent = cam.audio_capability
          ? formatAudioCapability(cam.audio_capability)
          : "Audio capability not probed yet";

        const status = document.createElement("div");
        status.className = "cam-notif-status";

        const save = async (previous) => {
          const result = await this.saveCameraAudioSetting(
            cam,
            checkbox.checked,
            recordSelect.value
          );
          if (result && result.ok) {
            status.textContent = "Saved";
            status.classList.remove("is-error");
          } else {
            status.textContent = "Couldn't save";
            status.classList.add("is-error");
            checkbox.checked = previous.checkbox;
            recordSelect.value = previous.record;
          }
        };
        checkbox.addEventListener("change", () => {
          void save({ checkbox: !checkbox.checked, record: recordSelect.value });
        });
        recordSelect.addEventListener("change", () => {
          const previousRecord = triStateValue(cam.record_audio);
          void save({ checkbox: checkbox.checked, record: previousRecord });
        });
        card.appendChild(header);
        card.appendChild(flags);
        card.appendChild(capability);
        card.appendChild(status);
        this.audioCameraList.appendChild(card);
      });
    } catch (_err) {
      this.audioCameraList.textContent = "Camera list unavailable";
    }
  }

  async saveCameraAudioSetting(cam, enabled, recordAudio) {
    const payload = buildCameraSettingsPayload({
      audioClassificationEnabled: enabled,
      recordAudio,
    });
    return runMutation({
      label: `Save audio setting for ${cam.name || cam.id}`,
      path: `api/cameras/${encodeURIComponent(cam.id)}/settings`,
      options: {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
    });
  }

  async loadFaces() {
    if (!this.facesContainer) return;
    try {
      const res = await fetch(resolveUrl("/api/settings/faces"));
      if (!res.ok) return;
      const data = await res.json();
      this.facesContainer.innerHTML = "";

      const faces = data.faces || [];
      if (faces.length === 0) {
        this.facesContainer.innerHTML = '<span class="text-muted" style="font-size:0.75rem;">No faces enrolled yet</span>';
        return;
      }

      faces.forEach((f) => {
        const card = document.createElement("div");
        card.className = "face-card";
        const fallbackUrl = `/media/faces/${encodeURIComponent(f.resident_id)}/${encodeURIComponent(f.filename)}`;
        const faceImgUrl = resolveUrl(f.url || fallbackUrl);
        const placeholderUrl = resolveUrl("/static/placeholder.jpg");
        card.innerHTML = `
          <img class="face-img" src="${faceImgUrl}" alt="${f.filename}" onerror="this.src='${placeholderUrl}'" />
          <button class="face-card-del" title="Delete face">✕</button>
        `;

        const delBtn = card.querySelector(".face-card-del");
        delBtn.addEventListener("click", async (ev) => {
          const confirmed = await this.confirmFn({
            title: "Delete this face?",
            body: `Delete “${f.filename}” from the face gallery? The image cannot be restored.`,
            confirmLabel: "Delete face",
            cancelLabel: "Cancel",
          });
          if (!confirmed) return;
          const result = await runMutation({
            label: "Delete face",
            path: `api/settings/faces/${encodeURIComponent(
              f.resident_id
            )}/${encodeURIComponent(f.filename)}`,
            options: { method: "DELETE" },
            fetchImpl: this.fetchImpl,
            toastCenter: this.toastCenter,
            control: ev.currentTarget || ev.target || null,
            showProgress: false,
            successMessage: "Face deleted",
          });
          if (result.ok) {
            await this.loadFaces();
            await this.loadEntities();
          }
        });

        this.facesContainer.appendChild(card);
      });
    } catch (err) {
      console.warn("Failed to load enrolled faces:", err);
    }
  }

  async uploadFace(file) {
    // The Face Gallery is a resident view over the unified catalog, so an
    // upload here creates the same catalog reference a catalog drop would.
    const result = await this.uploadCatalogPhoto(file);
    if (result.ok) await this.loadFaces();
  }

  async loadNativeDiscovery() {
    if (this.nativeDiscoveryContainer && !this.nativeDiscoveryPanel) {
      this.nativeDiscoveryPanel = new NativeDiscoveryPanel({
        container: this.nativeDiscoveryContainer,
        onAdopted: () => this.onCamerasChanged?.(),
      });
    }
    if (this.nativeDiscoveryPanel) await this.nativeDiscoveryPanel.refresh();
  }

  async loadProviderAccounts() {
    if (!this.integrationsContainer) return;
    if (!this.providerAuthPanel) {
      this.providerAuthPanel = new ProviderAuthPanel({
        container: this.integrationsContainer,
        adoptMode: "api",
        onStatusChange: () => this.nativeDiscoveryPanel?.refresh(),
      });
    }
    await this.providerAuthPanel.refresh();
  }

  async loadIntegrations() {
    await this.loadNativeDiscovery();
    await this.loadProviderAccounts();
  }

  async loadCameraManagement() {
    await this.loadNativeDiscovery();
    await this.loadCameraNotifications();
    await this.loadCameraDiagnostics();
    await this.loadStoryCorrections();
  }

  _bindStoryCorrectionFilters() {
    if (this._storyCorrectionFiltersBound) return;
    this._storyCorrectionFiltersBound = true;
    CORRECTION_ACTIONS.forEach((action) => {
      if (!this.storyCorrectionsActionFilter) return;
      const option = document.createElement("option");
      option.value = action;
      option.textContent = action;
      this.storyCorrectionsActionFilter.appendChild(option);
    });
    [this.storyCorrectionsCameraFilter, this.storyCorrectionsActionFilter, this.storyCorrectionsKindFilter]
      .filter(Boolean)
      .forEach((control) => {
        control.addEventListener("change", () => {
          void this.loadStoryCorrections();
        });
      });
  }

  _setStoryCorrectionStatus(message) {
    if (this.storyCorrectionsStatus) this.storyCorrectionsStatus.textContent = message;
  }

  _storyCorrectionSummaryParams() {
    const params = new URLSearchParams();
    if (this.storyCorrectionsCameraFilter?.value) {
      params.append("camera_id", this.storyCorrectionsCameraFilter.value);
    }
    if (this.storyCorrectionsActionFilter?.value) {
      params.append("action", this.storyCorrectionsActionFilter.value);
    }
    return params;
  }

  _storyCorrectionListParams() {
    const params = this._storyCorrectionSummaryParams();
    if (this.storyCorrectionsKindFilter?.value) {
      params.append("kind", this.storyCorrectionsKindFilter.value);
    }
    return params;
  }

  _syncStoryCorrectionCameraOptions(corrections) {
    if (!this.storyCorrectionsCameraFilter) return;
    const selected = this.storyCorrectionsCameraFilter.value;
    const cameras = Array.from(
      new Set((corrections || []).map((record) => String(record.camera_id || "")).filter(Boolean))
    ).sort();
    if (selected && !cameras.includes(selected)) cameras.unshift(selected);
    this.storyCorrectionsCameraFilter.innerHTML = "";
    const all = document.createElement("option");
    all.value = "";
    all.textContent = "All cameras";
    this.storyCorrectionsCameraFilter.appendChild(all);
    cameras.forEach((cameraId) => {
      const option = document.createElement("option");
      option.value = cameraId;
      option.textContent = cameraId;
      this.storyCorrectionsCameraFilter.appendChild(option);
    });
    if (selected && cameras.includes(selected)) {
      this.storyCorrectionsCameraFilter.value = selected;
    }
  }

  async loadStoryCorrections() {
    if (!this.storyCorrectionsList) return;
    this._bindStoryCorrectionFilters();
    const summaryParams = this._storyCorrectionSummaryParams();
    const listParams = this._storyCorrectionListParams();
    try {
      const [summaryRes, listRes] = await Promise.all([
        apiFetch(`/api/story-corrections/summary?${summaryParams.toString()}`),
        apiFetch(`/api/story-corrections?${listParams.toString()}`),
      ]);
      const summary = summaryRes.ok ? await summaryRes.json() : { counts: [] };
      const listing = listRes.ok ? await listRes.json() : { corrections: [], total: 0 };
      const corrections = Array.isArray(listing.corrections) ? listing.corrections : [];
      renderCorrectionSummary(this.storyCorrectionsSummary, summary.counts || []);
      renderCorrectionList(this.storyCorrectionsList, corrections, {
        onUndo: (correctionId) => this.undoStoryCorrection(correctionId),
      });
      this._syncStoryCorrectionCameraOptions(corrections);
      if (this.storyCorrectionsEmpty) this.storyCorrectionsEmpty.hidden = corrections.length > 0;
      this._setStoryCorrectionStatus(
        `${Number(listing.total || corrections.length)} correction${
          Number(listing.total || corrections.length) === 1 ? "" : "s"
        } recorded.`
      );
    } catch (error) {
      this._setStoryCorrectionStatus("Could not load story corrections.");
    }
  }

  async undoStoryCorrection(correctionId) {
    if (!correctionId) return null;
    try {
      const response = await apiFetch(
        `/api/story-corrections/${encodeURIComponent(correctionId)}`,
        { method: "DELETE" }
      );
      if (!response.ok) {
        this._setStoryCorrectionStatus("Could not undo the correction.");
        return null;
      }
      const data = await response.json();
      await this.loadStoryCorrections();
      this._setStoryCorrectionStatus("Correction undone. The action is no longer marked.");
      return data;
    } catch (error) {
      this._setStoryCorrectionStatus("Could not undo the correction.");
      return null;
    }
  }

  async loadStorage() {
    try {
      const [statusRes, configRes, usageRes] = await Promise.all([
        fetch(resolveUrl("/api/storage/status")),
        fetch(resolveUrl("/api/storage/config")),
        fetch(resolveUrl("/api/storage/cameras")),
      ]);

      if (statusRes.ok) {
        const s = await statusRes.json();
        const localUsedGb = (s.media_total_bytes / (1024 ** 3)).toFixed(2);
        const localMaxGb = (s.max_storage_bytes / (1024 ** 3)).toFixed(1);
        const localStats = this.modal.querySelector("#local-storage-stats");
        if (localStats) localStats.textContent = `${localUsedGb} / ${localMaxGb} GB (${s.media_quota_used_percent}%)`;

        const localFill = this.modal.querySelector("#local-progress-fill");
        if (localFill) {
          localFill.style.width = `${Math.min(100, s.media_quota_used_percent)}%`;
          localFill.classList.toggle("warning", s.is_warning);
        }

        const localQuotaDesc = this.modal.querySelector("#local-quota-desc");
        if (localQuotaDesc) localQuotaDesc.textContent = `Quota: ${s.max_storage_gb} GB | Cap: ${s.max_storage_percent}%`;

        const localRunwayDesc = this.modal.querySelector("#local-runway-desc");
        if (localRunwayDesc) localRunwayDesc.textContent = s.retention_runway_hours !== null ? `Runway: ~${s.retention_runway_hours}h` : "Runway: N/A";

        // Archive tier
        const archStats = this.modal.querySelector("#archive-storage-stats");
        const archFill = this.modal.querySelector("#archive-progress-fill");
        const archQuotaDesc = this.modal.querySelector("#archive-quota-desc");
        const archBadge = this.modal.querySelector("#archive-status-badge");

        if (s.archive_enabled && s.archive_path) {
          const archUsedGb = (s.archive_media_total_bytes / (1024 ** 3)).toFixed(2);
          const archMaxGb = s.archive_max_storage_bytes > 0 ? (s.archive_max_storage_bytes / (1024 ** 3)).toFixed(1) : "Unbounded";
          if (archStats) archStats.textContent = `${archUsedGb} / ${archMaxGb} GB (${s.archive_quota_used_percent}%)`;
          if (archFill) {
            archFill.style.width = `${Math.min(100, s.archive_quota_used_percent)}%`;
            archFill.classList.toggle("warning", s.archive_is_warning);
          }
          if (archQuotaDesc) archQuotaDesc.textContent = `Mount: ${s.archive_path}`;
          if (archBadge) {
            archBadge.textContent = s.archive_available ? "Mounted (Writable)" : "Unavailable / Read-Only";
            archBadge.style.color = s.archive_available ? "#10b981" : "#ef4444";
          }
        } else {
          if (archStats) archStats.textContent = "Disabled";
          if (archFill) archFill.style.width = "0%";
          if (archQuotaDesc) archQuotaDesc.textContent = "Mount: Inactive";
          if (archBadge) {
            archBadge.textContent = "Disabled";
            archBadge.style.color = "var(--text-muted)";
          }
        }

        // Global warning banner
        const banner = document.querySelector("#storage-warning-banner");
        if (banner) {
          if (s.is_warning || s.archive_is_warning) {
            banner.style.display = "flex";
            const text = document.querySelector("#storage-warning-text");
            if (text) {
              text.textContent = s.archive_is_warning
                ? "Archive storage quota exceeded (>90%). Purging oldest archived media."
                : "Local storage quota exceeded (>90%). Evicting oldest media.";
            }
          } else {
            banner.style.display = "none";
          }
        }
      }

      if (configRes.ok) {
        const c = await configRes.json();
        const maxGbInput = this.modal.querySelector("#setting-max-storage-gb");
        if (maxGbInput && c.max_storage_gb !== undefined) maxGbInput.value = c.max_storage_gb;

        const maxPctInput = this.modal.querySelector("#setting-max-storage-pct");
        if (maxPctInput && c.max_storage_percent !== undefined) maxPctInput.value = c.max_storage_percent;

        const retModeInput = this.modal.querySelector("#setting-retention-mode");
        if (retModeInput && c.retention_mode) retModeInput.value = c.retention_mode;

        const bmToggle = this.modal.querySelector("#setting-preserve-bookmarked");
        if (bmToggle && c.preserve_bookmarked !== undefined) bmToggle.checked = c.preserve_bookmarked;

        if (this.archiveToggle && c.archive_enabled !== undefined) {
          this.archiveToggle.checked = c.archive_enabled;
          if (this.archiveFields) this.archiveFields.style.display = c.archive_enabled ? "grid" : "none";
        }

        const archPathInput = this.modal.querySelector("#setting-archive-path");
        if (archPathInput && c.archive_path) archPathInput.value = c.archive_path;

        const archMaxGbInput = this.modal.querySelector("#setting-archive-max-gb");
        if (archMaxGbInput && c.archive_max_storage_gb !== null && c.archive_max_storage_gb !== undefined) {
          archMaxGbInput.value = c.archive_max_storage_gb;
        }

        const archMaxPctInput = this.modal.querySelector("#setting-archive-max-pct");
        if (archMaxPctInput && c.archive_max_storage_percent !== undefined) {
          archMaxPctInput.value = c.archive_max_storage_percent;
        }
      }

      if (usageRes && usageRes.ok) {
        this.renderCameraUsage(await usageRes.json());
      }
    } catch (err) {
      console.warn("Failed to load storage telemetry:", err);
    }
  }

  renderCameraUsage(payload) {
    this.cameraUsage = payload && Array.isArray(payload.cameras) ? payload.cameras : [];
    if (this.cameraUsageBody) {
      this.cameraUsageBody.textContent = "";
      this.cameraUsage.forEach((usage) => {
        const row = document.createElement("tr");
        row.classList.add("storage-camera-row");
        const classes = usage.classes || {};
        const continuous = classes.continuous || {};
        const exportsUsage = classes.exports || {};
        const eventClips = classes.event_clips || {};
        const cells = [
          usage.camera_name || usage.camera_id || "Camera",
          `${Number(continuous.count) || 0} · ${formatBytes(Number(continuous.bytes) || 0)}`,
          `${Number(exportsUsage.count) || 0} · ${formatBytes(Number(exportsUsage.bytes) || 0)}`,
          `${Number(eventClips.count) || 0} · ${formatBytes(Number(eventClips.bytes) || 0)}`,
          `${usage.oldest_at || "—"} / ${usage.newest_at || "—"}`,
        ];
        cells.forEach((value) => {
          const cell = document.createElement("td");
          cell.textContent = value;
          row.appendChild(cell);
        });
        const statusCell = document.createElement("td");
        const badge = document.createElement("span");
        badge.classList.add("storage-usage-badge");
        if (usage.over_quota) {
          badge.classList.add("is-error");
          badge.textContent = `Over quota (${(usage.over_quota_classes || []).join(", ")})`;
        } else {
          badge.classList.add("is-success");
          badge.textContent = "OK";
        }
        statusCell.appendChild(badge);
        row.appendChild(statusCell);
        this.cameraUsageBody.appendChild(row);
      });
    }
    if (this.storageForecastEl) {
      const forecast = this.cameraUsage.length
        ? this.cameraUsage[0].forecast
        : null;
      this.storageForecastEl.textContent = formatRetentionForecast(forecast);
    }
    if (this.cameraOverrideSelect) {
      const previous = this.cameraOverrideSelect.value;
      this.cameraOverrideSelect.textContent = "";
      this.cameraUsage.forEach((usage) => {
        const option = document.createElement("option");
        option.value = usage.camera_id;
        option.textContent = usage.camera_name || usage.camera_id;
        this.cameraOverrideSelect.appendChild(option);
      });
      if (previous && this.cameraUsage.some((usage) => usage.camera_id === previous)) {
        this.cameraOverrideSelect.value = previous;
      }
      if (!this.cameraOverrideSelect.value && this.cameraUsage.length) {
        this.cameraOverrideSelect.value = this.cameraUsage[0].camera_id;
      }
      this.fillCameraRetentionForm();
    }
  }

  _selectedCameraUsage() {
    const cameraId = this.cameraOverrideSelect ? this.cameraOverrideSelect.value : null;
    return this.cameraUsage.find((usage) => usage.camera_id === cameraId) || null;
  }

  fillCameraRetentionForm() {
    const usage = this._selectedCameraUsage();
    const limits = usage && usage.limits ? usage.limits : {};
    const overridden = new Set(limits.overridden || []);
    const fields = [
      ["storage-override-continuous-days", "continuous_retention_days"],
      ["storage-override-export-hours", "export_retention_hours"],
      ["storage-override-max-gb", "max_storage_gb"],
      ["storage-override-max-segments", "max_segments"],
      ["storage-override-max-exports", "max_exports"],
      ["storage-override-max-event-clips", "max_event_clips"],
    ];
    fields.forEach(([elementId, key]) => {
      const input = this.modal.querySelector(`#${elementId}`);
      if (!input) return;
      input.value = overridden.has(key) && limits[key] !== null && limits[key] !== undefined
        ? String(limits[key])
        : "";
    });
  }

  async saveCameraRetention() {
    if (!this.cameraOverrideSelect) return;
    const cameraId = this.cameraOverrideSelect.value;
    if (!cameraId) return;
    const field = (elementId) => {
      const input = this.modal.querySelector(`#${elementId}`);
      if (!input) return null;
      const raw = String(input.value || "").trim();
      return raw === "" ? null : Number(raw);
    };
    const body = {
      continuous_retention_days: field("storage-override-continuous-days"),
      export_retention_hours: field("storage-override-export-hours"),
      max_storage_gb: field("storage-override-max-gb"),
      max_segments: field("storage-override-max-segments"),
      max_exports: field("storage-override-max-exports"),
      max_event_clips: field("storage-override-max-event-clips"),
    };
    if (this.saveCameraRetentionBtn) this.saveCameraRetentionBtn.disabled = true;
    try {
      const response = await this.fetchImpl(
        `/api/storage/cameras/${encodeURIComponent(cameraId)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      if (!response || !response.ok) {
        let detail = "";
        if (response) {
          try {
            const payload = await response.json();
            detail = payload && payload.detail ? String(payload.detail) : "";
          } catch (_error) {
            detail = "";
          }
        }
        if (this.cameraRetentionFeedback) {
          this.cameraRetentionFeedback.textContent =
            detail || "Couldn't save camera retention";
          this.cameraRetentionFeedback.classList.add("is-error");
        }
        return;
      }
      if (this.cameraRetentionFeedback) {
        this.cameraRetentionFeedback.classList.remove("is-error");
        this.cameraRetentionFeedback.textContent = "Camera retention saved";
      }
      await this.loadStorage();
    } catch (_error) {
      if (this.cameraRetentionFeedback) {
        this.cameraRetentionFeedback.textContent = "Couldn't save camera retention";
        this.cameraRetentionFeedback.classList.add("is-error");
      }
    } finally {
      if (this.saveCameraRetentionBtn) this.saveCameraRetentionBtn.disabled = false;
    }
  }

  async downloadBackup(includeSecrets = false) {
    const params = new URLSearchParams();
    if (includeSecrets) {
      const confirmed = await this.confirmFn({
        title: "Download an unredacted backup?",
        body:
          "This archive contains API keys, tokens, and notification destinations in " +
          "plain text. Store it securely and delete it when it is no longer needed.",
        confirmLabel: "Download with secrets",
        cancelLabel: "Cancel",
      });
      if (!confirmed) {
        if (this.backupInspectResult) {
          this.backupInspectResult.textContent = "Secrets export cancelled.";
        }
        return;
      }
      params.set("include_secrets", "true");
      params.set("confirm", "INCLUDE-SECRETS");
    }
    const query = params.toString();
    const path = `api/system/backup/export${query ? `?${query}` : ""}`;
    try {
      const response = await this.fetchImpl(path, { method: "GET" });
      if (!response.ok) {
        let reason = "backup export failed";
        try {
          const body = await response.json();
          reason = body.message || body.detail || reason;
        } catch (_) {
          // Keep the generic reason.
        }
        if (this.backupInspectResult) {
          this.backupInspectResult.textContent = `Export rejected: ${reason}`;
        }
        return;
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = includeSecrets
        ? "lookout-backup-with-secrets.zip"
        : "lookout-backup.zip";
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      if (this.backupInspectResult) {
        this.backupInspectResult.textContent = includeSecrets
          ? "Secrets backup downloaded. Store it securely."
          : "Redacted backup downloaded.";
      }
    } catch (err) {
      if (this.backupInspectResult) {
        this.backupInspectResult.textContent = "Couldn't download backup.";
      }
    }
  }

  async inspectBackup() {
    const file = this.backupFileInput && this.backupFileInput.files
      ? this.backupFileInput.files[0]
      : null;
    if (!file) {
      if (this.backupInspectResult) {
        this.backupInspectResult.textContent = "Choose an archive to validate.";
      }
      return;
    }
    if (this.backupInspectResult) {
      this.backupInspectResult.textContent = "Validating archive...";
    }
    const form = new FormData();
    form.append("archive", file);
    try {
      const response = await this.fetchImpl("api/system/backup/inspect", {
        method: "POST",
        body: form,
      });
      let data = {};
      try {
        data = await response.json();
      } catch (_) {
        data = {};
      }
      if (!response.ok) {
        const reason = data.message || data.detail || "archive unreadable";
        if (this.backupInspectResult) {
          this.backupInspectResult.textContent = `Archive rejected: ${reason}`;
        }
        return;
      }
      this.renderBackupReport(data, file.name);
    } catch (err) {
      if (this.backupInspectResult) {
        this.backupInspectResult.textContent = "Couldn't validate archive.";
      }
    }
  }

  renderBackupReport(data, fallbackName) {
    if (!this.backupInspectResult) return;
    const lines = [];
    lines.push(`Archive format: ${data.archive_version}`);
    lines.push(`Created by: Lookout ${data.app_version}`);
    lines.push(`Archive: ${data.filename || fallbackName} (${formatBytes(data.size || 0)})`);
    if (data.include_secrets) {
      lines.push(`Secrets: included (${(data.redacted_paths || []).length} field(s))`);
    } else {
      lines.push(`Secrets: redacted (${(data.redacted_paths || []).length} field(s))`);
    }
    lines.push("Files:");
    Object.entries(data.files || {}).forEach(([name, entry]) => {
      lines.push(`  ${name} (${formatBytes((entry && entry.size) || 0)})`);
    });
    const config = data.config || {};
    lines.push(
      `Config: ${config.cameras || 0} camera(s), ${config.residents || 0} resident(s), ` +
      `${config.notification_targets || 0} notification target(s)`,
    );
    const entities = data.entities || {};
    const household = entities.household_members || [];
    lines.push(`Entity records: ${household.length}`);
    const database = data.database || {};
    const counts = database.counts || {};
    lines.push(`Database: ${database.filename || "lookout.db"} (integrity ${database.integrity || "unknown"})`);
    Object.entries(counts).forEach(([table, count]) => {
      lines.push(`  ${table}: ${count}`);
    });
    const media = data.media_references || {};
    Object.entries(media).forEach(([kind, bucket]) => {
      const value = bucket || {};
      lines.push(
        `Media ${kind}: ${value.present || 0} present, ${value.missing || 0} missing, ` +
        `${value.unsafe || 0} unsafe`,
      );
    });
    if (!data.valid) {
      lines.push("Issues:");
      (data.issues || []).forEach((issue) => {
        lines.push(`  ${issue.code}: ${issue.message}`);
      });
    } else {
      lines.push("Issues: none");
    }
    this.backupInspectResult.textContent = lines.join("\n");
  }

  async saveStorageConfig() {
    if (!this.saveStorageBtn) return;
    this.saveStorageBtn.disabled = true;
    this.saveStorageBtn.textContent = "Saving...";
    try {
      const maxGb = parseFloat(this.modal.querySelector("#setting-max-storage-gb")?.value || "50");
      const maxPct = parseFloat(this.modal.querySelector("#setting-max-storage-pct")?.value || "80");
      const retentionMode = this.modal.querySelector("#setting-retention-mode")?.value || "fifo_oldest_first";
      const preserveBm = Boolean(this.modal.querySelector("#setting-preserve-bookmarked")?.checked);
      const archiveEnabled = Boolean(this.archiveToggle?.checked);
      const archivePath = this.modal.querySelector("#setting-archive-path")?.value?.trim() || null;
      const rawArchGb = this.modal.querySelector("#setting-archive-max-gb")?.value;
      const archiveMaxGb = rawArchGb ? parseFloat(rawArchGb) : null;
      const archiveMaxPct = parseFloat(this.modal.querySelector("#setting-archive-max-pct")?.value || "90");

      const result = await runMutation({
        label: "Save storage settings",
        path: "api/storage/config",
        options: {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            max_storage_gb: maxGb,
            max_storage_percent: maxPct,
            retention_mode: retentionMode,
            preserve_bookmarked: preserveBm,
            archive_enabled: archiveEnabled,
            archive_path: archivePath,
            archive_max_storage_gb: archiveMaxGb,
            archive_max_storage_percent: archiveMaxPct,
          }),
        },
        fetchImpl: this.fetchImpl,
        toastCenter: this.toastCenter,
        control: this.saveStorageBtn,
        showProgress: false,
        successMessage: "Storage settings saved",
      });

      if (this.feedbackEl) {
        this.feedbackEl.style.display = "block";
        if (result.ok) {
          this.feedbackEl.textContent = "✓ Storage settings saved successfully.";
          this.feedbackEl.style.color = "#10b981";
          await this.loadStorage();
        } else {
          this.feedbackEl.textContent =
            (result.error && result.error.message) ||
            "✕ Failed to save storage settings.";
          this.feedbackEl.style.color = "#ef4444";
        }
      }
    } catch (err) {
      if (this.feedbackEl) {
        this.feedbackEl.style.display = "block";
        this.feedbackEl.textContent = "Error saving settings.";
        this.feedbackEl.style.color = "#ef4444";
      }
    } finally {
      this.saveStorageBtn.disabled = false;
      this.saveStorageBtn.textContent = "Save Storage Settings";
    }
  }

  async triggerEviction() {
    if (!this.triggerEvictionBtn) return;
    this.triggerEvictionBtn.disabled = true;
    this.triggerEvictionBtn.textContent = "Running...";
    try {
      const result = await runMutation({
        label: "Run eviction",
        path: "api/storage/clean",
        options: { method: "POST" },
        fetchImpl: this.fetchImpl,
        toastCenter: this.toastCenter,
        control: this.triggerEvictionBtn,
        showProgress: false,
        successMessage: "Eviction complete",
      });
      if (this.feedbackEl) {
        this.feedbackEl.style.display = "block";
        if (result.ok) {
          const data = result.data || {};
          this.feedbackEl.style.color = "#10b981";
          this.feedbackEl.textContent = `✓ Eviction complete: ${data.files_migrated || 0} migrated, ${data.files_deleted || 0} pruned.`;
        } else {
          this.feedbackEl.style.color = "#ef4444";
          this.feedbackEl.textContent = "Failed to run eviction.";
        }
      }
      if (result.ok) await this.loadStorage();
    } catch (err) {
      if (this.feedbackEl) {
        this.feedbackEl.style.display = "block";
        this.feedbackEl.style.color = "#ef4444";
        this.feedbackEl.textContent = "Failed to run eviction.";
      }
    } finally {
      this.triggerEvictionBtn.disabled = false;
      this.triggerEvictionBtn.textContent = "⚡ Run Eviction / Sync Now";
    }
  }

  async loadCameraNotifications() {
    if (!this.cameraNotificationsContainer) return;
    this.cameraNotificationsContainer.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);">Loading cameras...</div>';
    try {
      const res = await fetch(resolveUrl("/api/cameras"));
      if (!res.ok) throw new Error("Failed to load cameras");
      const data = await res.json();
      const cameras = data.cameras || [];
      if (cameras.length === 0) {
        this.cameraNotificationsContainer.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);">No cameras configured.</div>';
        return;
      }

      this.cameraNotificationsContainer.innerHTML = "";
      const defaultEventTypes = ["motion", "sound", "person", "ding"];
      const eventTypes = ["motion", "sound", "person", "ding", "pet_vocalization"];
      const allCategories = [
        "unknown_visitor",
        "verified_resident",
        "security_intrusion",
        "courier_delivery",
        "food_delivery",
        "known_pet",
        "pet_elimination",
        "animal_wildlife",
        "vehicle",
        "package_event",
        "acoustic_anomaly",
        "false_positive",
        "abstained",
      ];
      const suppressedByDefault = new Set(["false_positive", "abstained"]);
      const defaultCategories = allCategories.filter((name) => !suppressedByDefault.has(name));
      const threatLevels = [
        { value: "", label: "Global Default" },
        { value: "INFO", label: "INFO" },
        { value: "LOW", label: "LOW" },
        { value: "MEDIUM", label: "MEDIUM" },
        { value: "HIGH", label: "HIGH" },
        { value: "CRITICAL", label: "CRITICAL" },
      ];

      for (const cam of cameras) {
        const card = document.createElement("div");
        card.className = "camera-notification-card";

        const enabled = cam.notifications_enabled !== false;
        const minThreat = cam.notification_min_threat || "";
        const selectedTypes = new Set(cam.notification_event_types || defaultEventTypes);
        const pass1 = cam.notify_pass1 !== false;
        const pass2 = cam.notify_pass2 !== false;
        const continuousRecording = cam.continuous_recording === true;
        const continuousSupported = cam.continuous_recording_supported !== false;
        const continuousReason = cam.continuous_recording_reason || "";
        const detectionMode = cam.detection_mode || "";
        const detectionIntervalSeconds = cam.detection_interval_seconds ?? 0;
        const detectionCooldownSeconds = cam.detection_cooldown_seconds;
        const detectionClipSeconds = cam.detection_clip_seconds;
        const detectionAiEnabled = cam.detection_ai_enabled !== false;
        const selectedCategories = new Set(cam.notification_categories ?? defaultCategories);
        const ignoredCategories = new Set(cam.ignored_categories || []);
        const ignoreStationaryVehicles = cam.ignore_stationary_vehicles === true;
        const inheritQuietHours = cam.quiet_hours === null || cam.quiet_hours === undefined;
        const quietHoursTimezone = cam.quiet_hours_timezone || "";
        const quietTimezoneWarning = cam.quiet_hours_timezone_warning || "";
        const effectiveQuietTimezone = cam.effective_quiet_hours_timezone || "";

        card.innerHTML = `
          <div class="cam-notif-header">
            <div class="cam-notif-title">
              ${emojiInputMarkup({
                value: cam.icon_custom || "",
                placeholder: cam.icon || "📷",
                title: "Camera display emoji",
                className: "cam-notif-icon",
              })}
              <span>${cam.name || cam.id}</span>
              <span class="badge">${cam.provider_badge || "generic"}</span>
            </div>
            <label>
              <input type="checkbox" class="cam-notif-enabled" ${enabled ? "checked" : ""}>
              <span>Alerts</span>
            </label>
          </div>
          <div class="cam-notif-status" role="status" aria-live="polite"></div>
          <div class="cam-notif-controls">
            <label>
              <span>Min Threat:</span>
              <select class="cam-notif-threat">
                ${threatLevels.map((t) => `<option value="${t.value}" ${minThreat === t.value ? "selected" : ""}>${t.label}</option>`).join("")}
              </select>
            </label>
            <div class="cam-notif-flags">
              ${eventTypes.map((t) => `<label><input type="checkbox" class="cam-notif-type" value="${t}" ${selectedTypes.has(t) ? "checked" : ""}><span>${t === "pet_vocalization" ? "pet vocalization" : t}</span></label>`).join("")}
            </div>
          </div>
          <div class="cam-notif-flags">
            ${allCategories.map((name) => `<label><input type="checkbox" data-notif-category value="${name}" ${selectedCategories.has(name) ? "checked" : ""}><span>${name.replace(/_/g, " ")}</span></label>`).join("")}
          </div>
          <div class="cam-notif-flags">
            ${allCategories.map((name) => `<label><input type="checkbox" data-ignored-category value="${name}" ${ignoredCategories.has(name) ? "checked" : ""}><span>ignore ${name.replace(/_/g, " ")}</span></label>`).join("")}
          </div>
          <div class="cam-notif-flags">
            <label>
              <input type="checkbox" data-cam-ignore-stationary ${ignoreStationaryVehicles ? "checked" : ""}>
              <span>Ignore stationary vehicles</span>
            </label>
            <label>
              <input type="checkbox" data-cam-quiet-inherit ${inheritQuietHours ? "checked" : ""}>
              <span>Inherit global quiet hours</span>
            </label>
          </div>
          <div class="quiet-windows" data-cam-quiet-windows></div>
          <div class="cam-notif-flags">
            <button class="btn btn-sm" type="button" data-cam-quiet-add>Add quiet window</button>
            <label>
              <span>Quiet timezone</span>
              <input class="input-control" type="text" data-cam-quiet-timezone placeholder="America/Chicago" value="${quietHoursTimezone}">
            </label>
          </div>
          <div class="cam-notif-status" data-cam-quiet-timezone-status role="status"></div>
          <div class="cam-notif-flags">
            <label>
              <input type="checkbox" class="cam-notif-pass1" ${pass1 ? "checked" : ""}>
              <span>Pass 1 (Instant)</span>
            </label>
            <label>
              <input type="checkbox" class="cam-notif-pass2" ${pass2 ? "checked" : ""}>
              <span>Pass 2 (Enriched Clip)</span>
            </label>
            <label>
              <input type="checkbox" class="cam-continuous-recording" ${continuousRecording ? "checked" : ""}${continuousSupported ? "" : " disabled"}>
              <span>Record continuously</span>
            </label>
          </div>
          ${continuousSupported ? "" : `<span class="cam-continuous-recording-reason">${continuousReason}</span>`}
          <div class="cam-notif-flags">
            <label>
              <span>Local detection:</span>
              <select class="input-control" data-detection-field="mode">
                <option value="" ${detectionMode === "" ? "selected" : ""}>Inherit</option>
                <option value="cloud" ${detectionMode === "cloud" ? "selected" : ""}>Cloud only</option>
                <option value="local" ${detectionMode === "local" ? "selected" : ""}>Local only</option>
                <option value="both" ${detectionMode === "both" ? "selected" : ""}>Both</option>
              </select>
            </label>
            <label>
              <span>Interval (s)</span>
              <input class="input-control" type="number" min="0" max="300" step="0.1" data-detection-field="interval" value="${detectionIntervalSeconds}">
            </label>
            <label>
              <span>Cooldown (s)</span>
              <input class="input-control" type="number" min="0" step="1" data-detection-field="cooldown" placeholder="Inherit" value="${detectionCooldownSeconds ?? ""}">
            </label>
            <label>
              <span>Clip (s)</span>
              <input class="input-control" type="number" min="0.1" max="30" step="0.1" data-detection-field="clip" placeholder="Auto" value="${detectionClipSeconds ?? ""}">
            </label>
            <label>
              <input type="checkbox" data-detection-field="ai" ${detectionAiEnabled ? "checked" : ""}>
              <span>AI classification</span>
            </label>
          </div>
          <div class="camera-ha-section">
            <div class="cam-ha-title">Home Assistant</div>
            <label>
              <input type="checkbox" class="cam-ha-enabled" ${cam.ha_enabled !== false ? "checked" : ""}>
              <span>Enabled for HA</span>
            </label>
            <div class="cam-ha-fields">
              <input class="input-control cam-ha-name" type="text" placeholder="Entity name" value="${cam.ha_entity_name || ""}">
              <input class="input-control cam-ha-unique" type="text" placeholder="Unique id" value="${cam.ha_unique_id || ""}">
              <input class="input-control cam-ha-class" type="text" placeholder="Device class" value="${cam.ha_device_class || ""}">
              <input class="input-control cam-ha-icon" type="text" placeholder="Icon" value="${cam.ha_icon || ""}">
            </div>
            <div class="cam-ha-types">
              ${["motion","person","sound","ding"].map((t) => `<label><input type="checkbox" class="cam-ha-type" value="${t}" ${(cam.ha_event_types || []).includes(t) ? "checked" : ""}><span>${t}</span></label>`).join("")}
            </div>
            <div class="cam-ha-status">Loading sync status...</div>
          </div>
        `;

        const statusEl = card.querySelector(".cam-notif-status");
        const setCardStatus = (text, ok) => {
          if (!statusEl) return;
          statusEl.textContent = text;
          statusEl.classList.toggle("is-error", !ok);
        };

        const quietWindowsEl = card.querySelector("[data-cam-quiet-windows]");
        const quietInheritEl = card.querySelector("[data-cam-quiet-inherit]");
        const quietTimezoneStatusEl = card.querySelector("[data-cam-quiet-timezone-status]");
        renderQuietWindows(
          quietWindowsEl,
          inheritQuietHours ? [] : (cam.quiet_hours || [])
        );
        if (quietTimezoneStatusEl) {
          quietTimezoneStatusEl.textContent = quietTimezoneWarning
            ? quietTimezoneWarning
            : `Active timezone: ${effectiveQuietTimezone || "host local"}`;
        }
        const syncQuietOverrideUi = () => {
          const inherit = Boolean(quietInheritEl && quietInheritEl.checked);
          if (quietWindowsEl) quietWindowsEl.hidden = inherit;
        };
        syncQuietOverrideUi();

        const saveChanges = async () => {
          const detectionIntervalValue = card.querySelector(
            '[data-detection-field="interval"]'
          ).value;
          const inheritQuiet = Boolean(quietInheritEl && quietInheritEl.checked);
          let quietHours;
          try {
            quietHours = inheritQuiet ? null : collectQuietWindows(quietWindowsEl);
          } catch (error) {
            setCardStatus(`Couldn't save: ${error?.message || "invalid quiet hours"}`, false);
            return;
          }
          const payload = buildCameraSettingsPayload({
            notificationsEnabled: card.querySelector(".cam-notif-enabled").checked,
            minThreat: card.querySelector(".cam-notif-threat").value || null,
            eventTypes: Array.from(card.querySelectorAll(".cam-notif-type:checked")).map(
              (el) => el.value
            ),
            notifyPass1: card.querySelector(".cam-notif-pass1").checked,
            notifyPass2: card.querySelector(".cam-notif-pass2").checked,
            continuousRecording: continuousSupported
              ? card.querySelector(".cam-continuous-recording").checked
              : undefined,
            icon: card.querySelector(".cam-notif-icon")?.value,
            detectionMode: card.querySelector('[data-detection-field="mode"]').value || null,
            detectionIntervalSeconds:
              detectionIntervalValue === "" ? 0 : Number(detectionIntervalValue),
            detectionCooldownSeconds: card.querySelector(
              '[data-detection-field="cooldown"]'
            ).value,
            detectionClipSeconds: card.querySelector('[data-detection-field="clip"]').value,
            detectionAiEnabled: card.querySelector('[data-detection-field="ai"]').checked,
            notificationCategories: Array.from(
              card.querySelectorAll("[data-notif-category]:checked")
            ).map((el) => el.value),
            ignoredCategories: Array.from(
              card.querySelectorAll("[data-ignored-category]:checked")
            ).map((el) => el.value),
            ignoreStationaryVehicles: card.querySelector("[data-cam-ignore-stationary]")
              .checked,
            quietHours,
            quietHoursTimezone: card.querySelector("[data-cam-quiet-timezone]").value || null,
          });
          setCardStatus("Saving…", true);
          const result = await runMutation({
            label: `Save notifications for ${cam.name || cam.id}`,
            path: `api/cameras/${encodeURIComponent(cam.id)}/settings`,
            options: {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            },
            fetchImpl: this.fetchImpl,
            toastCenter: this.toastCenter,
            showProgress: false,
          });
          if (result.ok) {
            setCardStatus("Saved", true);
            // Refresh the grid/switcher/timeline so a changed emoji appears.
            this.onCamerasChanged?.();
          } else {
            setCardStatus(
              `Couldn't save: ${(result.error && result.error.message) || "failed"}`,
              false
            );
          }
        };

        const saveHA = async () => {
          const payload = {
            ha_enabled: card.querySelector(".cam-ha-enabled").checked,
            ha_entity_name: card.querySelector(".cam-ha-name").value.trim() || null,
            ha_unique_id: card.querySelector(".cam-ha-unique").value.trim() || null,
            ha_device_class: card.querySelector(".cam-ha-class").value.trim() || null,
            ha_icon: card.querySelector(".cam-ha-icon").value.trim() || null,
            ha_event_types: Array.from(card.querySelectorAll(".cam-ha-type:checked")).map((el) => el.value),
          };
          setCardStatus("Saving…", true);
          const result = await runMutation({
            label: `Save Home Assistant settings for ${cam.name || cam.id}`,
            path: `api/cameras/${encodeURIComponent(cam.id)}/settings`,
            options: {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            },
            fetchImpl: this.fetchImpl,
            toastCenter: this.toastCenter,
            showProgress: false,
          });
          if (result.ok) {
            setCardStatus("Saved", true);
          } else {
            setCardStatus(
              `Couldn't save: ${(result.error && result.error.message) || "failed"}`,
              false
            );
          }
        };

        card.querySelectorAll(".camera-ha-section input").forEach((el) => {
          el.addEventListener("change", saveHA);
        });

        // Load sync status + last published for this camera.
        (async () => {
          const statusEl = card.querySelector(".cam-ha-status");
          try {
            const res = await fetch(resolveUrl(`/api/home-assistant/cameras/${encodeURIComponent(cam.id)}`));
            if (res.ok) {
              const data = await res.json();
              if (statusEl) {
                statusEl.textContent = `Last published: ${data.last_published || "never"}`;
              }
            } else if (statusEl) {
              statusEl.textContent = "Sync status unavailable.";
            }
          } catch (e) {
            if (statusEl) statusEl.textContent = "Sync status unavailable.";
          }
        })();

        if (quietInheritEl) {
          quietInheritEl.addEventListener("change", syncQuietOverrideUi);
        }
        const quietAddBtn = card.querySelector("[data-cam-quiet-add]");
        if (quietAddBtn) {
          quietAddBtn.addEventListener("click", () => {
            if (quietInheritEl) quietInheritEl.checked = false;
            syncQuietOverrideUi();
            const row = appendQuietWindow(quietWindowsEl, {});
            if (row) {
              row.querySelectorAll("input, select").forEach((el) => {
                el.addEventListener("change", saveChanges);
              });
            }
          });
        }

        card.querySelectorAll("input, select").forEach((el) => {
          el.addEventListener("change", saveChanges);
        });

        this.cameraNotificationsContainer.appendChild(card);
      }
    } catch (err) {
      this.cameraNotificationsContainer.innerHTML = '<div style="font-size:0.8rem;color:#ef4444;">Failed to load camera notification settings.</div>';
    }
  }

  async loadCameraDiagnostics() {
    if (!this.cameraDiagnosticsContainer) return;
    if (this.cameraDiagnosticsStatus) this.cameraDiagnosticsStatus.textContent = "Loading diagnostics…";
    try {
      const res = await this.fetchImpl("api/cameras");
      if (!res || !res.ok) throw new Error(`Failed to load cameras (HTTP ${res ? res.status : 0})`);
      const data = await res.json();
      const cameras = Array.isArray(data.cameras) ? data.cameras : [];
      this.cameraDiagnosticsContainer.textContent = "";
      if (cameras.length === 0) {
        renderCameraDiagnostics(this.cameraDiagnosticsContainer, []);
        if (this.cameraDiagnosticsStatus) this.cameraDiagnosticsStatus.textContent = "No cameras configured.";
        return;
      }

      const results = await Promise.all(
        cameras.map(async (cam) => {
          try {
            const diagRes = await this.fetchImpl(
              `api/cameras/${encodeURIComponent(cam.id)}/diagnostics`,
            );
            if (!diagRes || !diagRes.ok) {
              throw new Error(`HTTP ${diagRes ? diagRes.status : 0}`);
            }
            return { cam, diag: await diagRes.json(), error: null };
          } catch (err) {
            return { cam, diag: null, error: err };
          }
        }),
      );

      for (const item of results) {
        if (item.diag) {
          renderCameraDiagnostics(this.cameraDiagnosticsContainer, item.diag, {
            onTest: (kind, context) => this.runCameraDiagnostic(kind, context),
          });
          continue;
        }
        const card = document.createElement("div");
        card.className = "camera-diagnostics-card";
        const title = document.createElement("div");
        title.className = "camera-diagnostics-title";
        title.textContent = item.cam.name || item.cam.id;
        const detail = document.createElement("div");
        detail.className = "camera-diagnostics-detail";
        const message = item.error && item.error.message ? item.error.message : "request failed";
        detail.textContent = `diagnostics unavailable: ${redactDiagnosticText(message)}`;
        card.appendChild(title);
        card.appendChild(detail);
        this.cameraDiagnosticsContainer.appendChild(card);
      }

      if (this.cameraDiagnosticsStatus) {
        const failed = results.filter((item) => !item.diag).length;
        this.cameraDiagnosticsStatus.textContent = failed
          ? `${results.length} camera(s) checked · ${failed} unavailable`
          : `${results.length} camera(s) checked`;
      }
    } catch (err) {
      const message = err && err.message ? err.message : err;
      if (this.cameraDiagnosticsStatus) {
        this.cameraDiagnosticsStatus.textContent = `Diagnostics unavailable: ${redactDiagnosticText(message)}`;
      }
    }
  }

  async runCameraDiagnostic(kind, context) {
    const { cameraId, targetName, logsUrl, resultEl, logsEl } = context || {};
    if (resultEl) {
      resultEl.textContent = "Running read-only check…";
      resultEl.dataset.diagnosticsResultState = "loading";
    }
    const result = await runDiagnosticAction(kind, {
      cameraId,
      targetName,
      logsUrl,
      fetchImpl: this.fetchImpl,
    });
    if (resultEl) {
      resultEl.textContent = `${result.label}: ${result.detail}`;
      resultEl.dataset.diagnosticsResultState = result.ok ? "ok" : "error";
    }
    if (kind === "logs" && logsEl) {
      const entries = Array.isArray(result.entries) ? result.entries : [];
      logsEl.textContent = entries.length
        ? entries.map((entry) => redactDiagnosticText(entry.message)).join("\n")
        : "No log entries";
    }
    return result;
  }

  publicUrlSourceLabel(source) {
    if (source === "ha_ingress") return "Home Assistant ingress";
    if (source === "home_assistant") return "Home Assistant";
    if (source === "public_url") return "public URL";
    return "unconfigured";
  }

  async loadPublicUrl() {
    if (!this.publicUrlInput && !this.companionAppLinksToggle) return;
    try {
      const res = await this.fetchImpl("api/settings/links");
      if (!res || !res.ok) return;
      const data = await res.json();
      if (this.publicUrlInput) this.publicUrlInput.value = data.public_url || "";
      if (this.publicUrlEffective) {
        this.publicUrlEffective.style.color = "";
        this.publicUrlEffective.textContent = data.deep_link_base
          ? `${data.deep_link_base} (${this.publicUrlSourceLabel(data.deep_link_source)})`
          : "no base configured — notification links are omitted";
      }
      if (this.companionAppLinksToggle) {
        this.companionAppLinksToggle.checked = data.companion_app_links !== false;
        this.companionAppLinksToggle.disabled = data.companion_app_available === false;
      }
      if (this.companionAppEffective) {
        if (data.companion_app_available === false) {
          this.companionAppEffective.textContent =
            "Home Assistant is not configured — Companion App links unavailable";
        } else {
          this.companionAppEffective.textContent = data.companion_app_links === false
            ? "Companion App links disabled — web links only"
            : "Companion App links enabled";
        }
      }
    } catch (_) {
      // Keep the field usable when the endpoint is unavailable.
    }
  }

  async savePublicUrl() {
    const value = this.publicUrlInput ? this.publicUrlInput.value.trim() : "";
    if (value && !/^https?:\/\/[^\s]+$/i.test(value)) {
      if (this.publicUrlEffective) {
        this.publicUrlEffective.textContent = "Enter an absolute http:// or https:// URL.";
        this.publicUrlEffective.style.color = "#ef4444";
      }
      return;
    }
    const payload = { public_url: value || null };
    if (this.companionAppLinksToggle) {
      payload.companion_app_links = Boolean(this.companionAppLinksToggle.checked);
    }
    const result = await runMutation({
      label: "Save notification link base",
      path: "api/settings/links",
      options: {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control: this.savePublicUrlBtn,
      showProgress: false,
      successMessage: "Notification link base saved",
    });
    if (result.ok) await this.loadPublicUrl();
  }

  async loadHomeAssistant() {
    if (!this.homeAssistantContainer) return;
    this.homeAssistantContainer.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);">Loading Home Assistant settings...</div>';
    try {
      const [cfgRes, statusRes] = await Promise.all([
        fetch(resolveUrl("/api/home-assistant/config")),
        fetch(resolveUrl("/api/home-assistant/status")),
      ]);
      const cfg = cfgRes.ok ? await cfgRes.json() : {};
      const status = statusRes.ok ? await statusRes.json() : {};
      const st = status.status || status || {};

      const ha = cfg.home_assistant && typeof cfg.home_assistant === "object" ? cfg.home_assistant : cfg;
      const MQTT_ONLY_MSG = "MQTT-only mode — no HA credentials configured";
      const mode = st.mode || status.mode || cfg.mode || ha.mode || "";
      const mqttOnly = mode === "mqtt-only";
      const rawLastError = String(st.last_error || "");
      const isHttp401 = /HTTP\s*401/i.test(rawLastError);
      // A bare HTTP 401 in mqtt-only mode is misleading (no REST call is made
      // there). Suppress only that text; genuine sync/MQTT errors must stay
      // visible (AC8). In REST mode, keep the friendlier credential hint.
      let lastError = rawLastError || null;
      if (isHttp401) {
        lastError = mqttOnly
          ? null
          : rawLastError.replace(/HTTP\s*401/i, "Authentication failed (check HA credentials)");
      }

      this.homeAssistantContainer.innerHTML = `
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
          <label style="display:flex;align-items:center;gap:6px;font-size:0.8rem;grid-column:1 / -1;">
            <input type="checkbox" id="ha-enabled" ${ha.enabled !== false ? "checked" : ""}>
            <span>Enable Home Assistant sync</span>
          </label>
          <div>
            <label class="setting-desc" style="font-weight:600;" for="ha-base-url">HA Base URL</label>
            <input class="input-control" type="text" id="ha-base-url" value="${ha.base_url || ""}" placeholder="http://homeassistant:8123">
          </div>
          <div>
            <label class="setting-desc" style="font-weight:600;" for="ha-ingress-url">Ingress URL</label>
            <input class="input-control" type="text" id="ha-ingress-url" value="${ha.ingress_url || ""}" placeholder="https://ha.example/api/hassio_ingress/...">
          </div>
          <div>
            <label class="setting-desc" style="font-weight:600;" for="ha-mqtt-host">MQTT Host</label>
            <input class="input-control" type="text" id="ha-mqtt-host" value="${ha.mqtt_host || ""}" placeholder="127.0.0.1">
          </div>
          <div>
            <label class="setting-desc" style="font-weight:600;" for="ha-mqtt-port">MQTT Port</label>
            <input class="input-control" type="number" id="ha-mqtt-port" value="${ha.mqtt_port || ""}" placeholder="1883">
          </div>
          <div>
            <label class="setting-desc" style="font-weight:600;" for="ha-mqtt-username">MQTT Username</label>
            <input class="input-control" type="text" id="ha-mqtt-username" value="${ha.mqtt_username || ""}">
          </div>
        </div>
        <details id="ha-advanced" style="margin-top:8px;">
          <summary style="cursor:pointer;font-size:0.8rem;font-weight:600;">Advanced (access token)</summary>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px;">
            <div>
              <label class="setting-desc" style="font-weight:600;" for="ha-access-token">Access Token</label>
              <input class="input-control" type="password" id="ha-access-token" value="" placeholder="${ha.access_token || "masked"}">
            </div>
            <div>
              <label class="setting-desc" style="font-weight:600;" for="ha-mqtt-password">MQTT Password</label>
              <input class="input-control" type="password" id="ha-mqtt-password" value="" placeholder="${ha.mqtt_password || "masked"}">
            </div>
          </div>
        </details>
        <div style="display:flex;gap:8px;margin-top:10px;align-items:center;">
          <button class="btn btn-primary" id="ha-save-btn" type="button">Save</button>
          <button class="btn" id="ha-test-btn" type="button">Test Connection</button>
          <button class="btn" id="ha-sync-btn" type="button">Sync Now</button>
          <span id="ha-test-result" style="font-size:0.75rem;"></span>
        </div>
        <div style="margin-top:10px;font-size:0.8rem;">
          <div><strong>Mode:</strong> ${mqttOnly ? "MQTT-only" : "REST"}</div>
          <div><strong>Last sync:</strong> ${st.last_sync || "never"}</div>
          <div><strong>Last error:</strong> ${lastError || "none"}</div>
          <div class="text-muted" style="font-size:0.7rem;">${mqttOnly ? MQTT_ONLY_MSG : "Connection settings under Advanced are optional for MQTT discovery."}</div>
        </div>
        <div style="margin-top:10px;">
          <div style="font-weight:600;font-size:0.8rem;margin-bottom:4px;">Published entities</div>
          <div id="ha-published-entities" style="font-size:0.75rem;color:var(--text-muted);"></div>
        </div>
      `;

      const publishedEl = this.homeAssistantContainer.querySelector("#ha-published-entities");
      const topics = st.published_topics || {};
      const topicKeys = Object.keys(topics);
      if (publishedEl) {
        if (topicKeys.length === 0) {
          publishedEl.textContent = "No entities published yet.";
        } else {
          publishedEl.innerHTML = topicKeys.map((k) => `<div>${k}: ${(topics[k] || []).length} topics</div>`).join("");
        }
      }

      const saveBtn = this.homeAssistantContainer.querySelector("#ha-save-btn");
      if (saveBtn) {
        saveBtn.addEventListener("click", async () => {
          const payload = {
            enabled: this.homeAssistantContainer.querySelector("#ha-enabled").checked,
            base_url: this.homeAssistantContainer.querySelector("#ha-base-url").value.trim() || null,
            ingress_url: this.homeAssistantContainer.querySelector("#ha-ingress-url").value.trim() || null,
            mqtt_host: this.homeAssistantContainer.querySelector("#ha-mqtt-host").value.trim() || null,
            mqtt_port: parseInt(this.homeAssistantContainer.querySelector("#ha-mqtt-port").value, 10) || null,
            mqtt_username: this.homeAssistantContainer.querySelector("#ha-mqtt-username").value.trim() || null,
          };
          const tokenVal = this.homeAssistantContainer.querySelector("#ha-access-token").value.trim();
          if (tokenVal) payload.access_token = tokenVal;
          const mqttPw = this.homeAssistantContainer.querySelector("#ha-mqtt-password").value.trim();
          if (mqttPw) payload.mqtt_password = mqttPw;
          const result = await runMutation({
            label: "Save Home Assistant config",
            path: "api/home-assistant/config",
            options: {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            },
            fetchImpl: this.fetchImpl,
            toastCenter: this.toastCenter,
            control: saveBtn,
            showProgress: false,
            successMessage: "Home Assistant config saved",
          });
          const resultEl = this.homeAssistantContainer.querySelector("#ha-test-result");
          if (resultEl) {
            resultEl.textContent = result.ok ? "Saved" : "Save failed";
            resultEl.style.color = result.ok ? "#10b981" : "#ef4444";
          }
          if (result.ok) await this.loadHomeAssistant();
        });
      }

      const testBtn = this.homeAssistantContainer.querySelector("#ha-test-btn");
      if (testBtn) {
        testBtn.addEventListener("click", async () => {
          const resultEl = this.homeAssistantContainer.querySelector("#ha-test-result");
          if (resultEl) resultEl.textContent = "Testing...";
          const result = await runMutation({
            label: "Test Home Assistant connection",
            path: "api/home-assistant/test",
            options: { method: "POST" },
            fetchImpl: this.fetchImpl,
            toastCenter: this.toastCenter,
            control: testBtn,
            showProgress: false,
          });
          const data = result.data || {};
          if (resultEl) {
            const effectiveMode = data.mode || mode;
            if (result.ok && effectiveMode === "mqtt-only") {
              resultEl.textContent = data.message || MQTT_ONLY_MSG;
              resultEl.style.color = "#10b981";
            } else if (result.ok) {
              resultEl.textContent = data.ok
                ? `OK (${data.status || "connected"})`
                : `Failed: ${data.error || ""}`;
              resultEl.style.color = data.ok ? "#10b981" : "#ef4444";
            } else {
              resultEl.textContent = "Error";
              resultEl.style.color = "#ef4444";
            }
          }
        });
      }

      const syncBtn = this.homeAssistantContainer.querySelector("#ha-sync-btn");
      if (syncBtn) {
        syncBtn.addEventListener("click", async () => {
          const result = await runMutation({
            label: "Sync Home Assistant",
            path: "api/home-assistant/sync",
            options: { method: "POST" },
            fetchImpl: this.fetchImpl,
            toastCenter: this.toastCenter,
            control: syncBtn,
            showProgress: true,
            progressMessage: "Syncing Home Assistant…",
            successMessage: "Home Assistant synced",
          });
          if (result.ok) await this.loadHomeAssistant();
        });
      }
    } catch (err) {
      this.homeAssistantContainer.innerHTML = '<div style="font-size:0.8rem;color:#ef4444;">Failed to load Home Assistant settings.</div>';
      console.warn("Failed to load HA settings:", err);
    }

    await this.loadPublicUrl();
  }
  _setNotificationText(el, message, isError = false) {
    if (!el) return;
    el.textContent = message || "";
    el.classList.toggle("is-error", Boolean(isError));
  }

  _formatNotificationTimestamp(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString();
  }

  _notificationTargetLastDelivery(target) {
    const parts = [];
    if (target.last_success_at) {
      parts.push(`success ${this._formatNotificationTimestamp(target.last_success_at)}`);
    }
    if (target.last_failure_at) {
      parts.push(`failure ${this._formatNotificationTimestamp(target.last_failure_at)}`);
    }
    if (target.last_error) parts.push(`error ${target.last_error}`);
    if (target.suppressed_total) parts.push(`suppressed ${target.suppressed_total}`);
    return parts.length ? parts.join(" · ") : "never delivered";
  }

  _renderNotificationTargets(targets) {
    if (!this.notificationTargetsList) return;
    if (!targets.length) {
      this.notificationTargetsList.innerHTML =
        '<div class="cam-notif-status">No notification targets configured.</div>';
      return;
    }
    this.notificationTargetsList.innerHTML = targets
      .map((target) => {
        const enabledLabel = target.enabled ? "enabled" : "disabled";
        const toggleLabel = target.enabled ? "Disable" : "Enable";
        return `
          <div class="camera-notification-card" data-notification-target="${target.name}">
            <div class="cam-notif-header">
              <div class="cam-notif-title">
                <span>${target.name}</span>
                <span class="badge">${target.target_type}</span>
                <span class="badge">${enabledLabel}</span>
              </div>
            </div>
            <div class="cam-notif-controls">
              <span>Min threat: ${target.min_threat_level}</span>
              <span>Destination: ${target.destination}</span>
              <span>Max/hour: ${target.max_per_hour || "unlimited"}</span>
              <span>Cooldown: ${target.cooldown_seconds || 0}s</span>
            </div>
            <div class="cam-notif-status">Last delivery: ${this._notificationTargetLastDelivery(target)}</div>
            <div class="cam-notif-flags">
              <button class="btn btn-sm" type="button" data-notif-action="test" data-target-name="${target.name}">Send test</button>
              <button class="btn btn-sm" type="button" data-notif-action="edit" data-target-name="${target.name}">Edit</button>
              <button class="btn btn-sm" type="button" data-notif-action="toggle" data-target-name="${target.name}">${toggleLabel}</button>
              <button class="btn btn-sm" type="button" data-notif-action="remove" data-target-name="${target.name}">Remove</button>
            </div>
          </div>
        `;
      })
      .join("");

    this.notificationTargetsList
      .querySelectorAll("[data-notif-action]")
      .forEach((button) => {
        button.addEventListener("click", () => {
          const name = button.dataset.targetName;
          const action = button.dataset.notifAction;
          if (action === "test") void this.testNotificationTarget(name);
          else if (action === "edit") this.editNotificationTarget(name);
          else if (action === "toggle") void this.toggleNotificationTarget(name);
          else if (action === "remove") void this.deleteNotificationTarget(name);
        });
      });
  }

  _renderNotificationTimezoneStatus(status) {
    const container = this.notificationTimezoneStatus;
    if (!container) return;
    container.textContent = "";
    if (!status) return;
    const active = document.createElement("span");
    active.textContent = `Active timezone: ${status.active_timezone || "UTC"}`;
    container.appendChild(active);
    if (status.warning) {
      const warning = document.createElement("span");
      warning.className = "timezone-warning";
      warning.textContent = status.warning;
      container.appendChild(warning);
    }
  }

  _renderNotificationControls(controls, timezoneStatus = null) {
    renderQuietWindows(this.notificationQuietWindows, (controls && controls.quiet_hours) || []);
    if (this.notificationQuietTimezone) {
      this.notificationQuietTimezone.value = (controls && controls.timezone) || "";
    }
    this._renderNotificationTimezoneStatus(timezoneStatus);
    if (this.notificationMaxPerHour) {
      this.notificationMaxPerHour.value = Number(controls?.max_per_hour || 0);
    }
    if (this.notificationCooldown) {
      this.notificationCooldown.value = Number(controls?.cooldown_seconds || 0);
    }
    if (this.notificationMinConfidence) {
      this.notificationMinConfidence.value = Number(controls?.min_confidence || 0);
    }
    const selected = new Set((controls && controls.event_types) || []);
    this.notificationEventTypes.forEach((input) => {
      input.checked = selected.has(input.value);
    });
  }

  async loadNotificationTargets() {
    if (!this.notificationTargetsList) return;
    this._setNotificationText(this.notificationTargetsStatus, "Loading notification targets…");
    try {
      const res = await fetch(resolveUrl("/api/settings/notification-targets"));
      if (!res.ok) throw new Error("Failed to load notification targets");
      const data = await res.json();
      this._notificationSnapshot = data;
      this._renderNotificationControls(data.controls || {}, data.timezone_status || null);
      const targets = data.targets || [];
      this._renderNotificationTargets(targets);
      const suppressed = Number(data.status?.suppressed?.total || 0);
      this._setNotificationText(
        this.notificationTargetsStatus,
        `${targets.length} target(s) · suppressed ${suppressed}`
      );
    } catch (error) {
      this._setNotificationText(
        this.notificationTargetsStatus,
        "Failed to load notification targets.",
        true
      );
      console.warn("Failed to load notification targets:", error);
    }
  }

  resetNotificationTargetEditor() {
    this.notificationEditingName = null;
    if (this.notificationTargetEditorTitle) {
      this.notificationTargetEditorTitle.textContent = "Add target";
    }
    if (this.notificationTargetName) this.notificationTargetName.value = "";
    if (this.notificationTargetType) this.notificationTargetType.value = "ntfy";
    if (this.notificationTargetDestination) this.notificationTargetDestination.value = "";
    if (this.notificationTargetThreat) this.notificationTargetThreat.value = "LOW";
    if (this.notificationTargetEnabled) this.notificationTargetEnabled.checked = true;
    if (this.notificationTargetMaxPerHour) this.notificationTargetMaxPerHour.value = "";
    if (this.notificationTargetCooldown) this.notificationTargetCooldown.value = "";
  }

  editNotificationTarget(name) {
    const target = (this._notificationSnapshot?.targets || []).find(
      (item) => item.name === name
    );
    if (!target) return;
    this.notificationEditingName = name;
    if (this.notificationTargetEditorTitle) {
      this.notificationTargetEditorTitle.textContent = `Edit ${name}`;
    }
    if (this.notificationTargetName) this.notificationTargetName.value = name;
    if (this.notificationTargetType) this.notificationTargetType.value = target.target_type;
    if (this.notificationTargetDestination) {
      this.notificationTargetDestination.value = "";
      this.notificationTargetDestination.placeholder = target.destination;
    }
    if (this.notificationTargetThreat) {
      this.notificationTargetThreat.value = target.min_threat_level;
    }
    if (this.notificationTargetEnabled) {
      this.notificationTargetEnabled.checked = Boolean(target.enabled);
    }
    if (this.notificationTargetMaxPerHour) {
      this.notificationTargetMaxPerHour.value = target.max_per_hour ?? "";
    }
    if (this.notificationTargetCooldown) {
      this.notificationTargetCooldown.value = target.cooldown_seconds ?? "";
    }
  }

  _notificationTargetPayload() {
    const name = (this.notificationTargetName?.value || "").trim();
    const destination = (this.notificationTargetDestination?.value || "").trim();
    const maxValue = this.notificationTargetMaxPerHour?.value;
    const cooldownValue = this.notificationTargetCooldown?.value;
    const payload = {
      name,
      target_type: (this.notificationTargetType?.value || "ntfy").trim().toLowerCase(),
      min_threat_level: this.notificationTargetThreat?.value || "LOW",
      enabled: Boolean(this.notificationTargetEnabled?.checked),
      max_per_hour: maxValue === "" || maxValue == null ? null : Number(maxValue),
      cooldown_seconds:
        cooldownValue === "" || cooldownValue == null ? null : Number(cooldownValue),
    };
    if (destination) payload.destination = destination;
    return payload;
  }

  async saveNotificationTarget() {
    const payload = this._notificationTargetPayload();
    if (!payload.name) {
      this._setNotificationText(this.notificationTargetsStatus, "Target name is required.", true);
      return;
    }
    const editing = this.notificationEditingName;
    if (!editing && !payload.destination) {
      this._setNotificationText(
        this.notificationTargetsStatus,
        "Target destination is required.",
        true
      );
      return;
    }
    const path = editing
      ? `api/settings/notification-targets/${encodeURIComponent(editing)}`
      : "api/settings/notification-targets";
    const result = await runMutation({
      label: editing ? `Update ${editing}` : "Add notification target",
      path,
      options: {
        method: editing ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control: this.notificationTargetSave,
      showProgress: false,
    });
    if (result.ok) {
      this._setNotificationText(this.notificationTargetsStatus, "Notification target saved.");
      this.resetNotificationTargetEditor();
      await this.loadNotificationTargets();
    } else {
      this._setNotificationText(
        this.notificationTargetsStatus,
        `Couldn't save: ${(result.error && result.error.message) || "failed"}`,
        true
      );
    }
  }

  async testNotificationTarget(name) {
    const result = await runMutation({
      label: `Send test notification to ${name}`,
      path: `api/settings/notification-targets/${encodeURIComponent(name)}/test`,
      options: { method: "POST" },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
    });
    if (result.ok) {
      const data = result.data || {};
      const detail = data.sent
        ? `Test delivered${data.status_code ? ` (HTTP ${data.status_code})` : ""}`
        : `Test failed: ${data.last_error || data.message || "delivery failed"}`;
      this._setNotificationText(this.notificationTargetsStatus, detail, !data.sent);
    } else {
      this._setNotificationText(
        this.notificationTargetsStatus,
        `Test failed: ${(result.error && result.error.message) || "failed"}`,
        true
      );
    }
    await this.loadNotificationTargets();
  }

  async toggleNotificationTarget(name) {
    const target = (this._notificationSnapshot?.targets || []).find(
      (item) => item.name === name
    );
    if (!target) return;
    const result = await runMutation({
      label: `${target.enabled ? "Disable" : "Enable"} ${name}`,
      path: `api/settings/notification-targets/${encodeURIComponent(name)}`,
      options: {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !target.enabled }),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
    });
    if (result.ok) await this.loadNotificationTargets();
  }

  async deleteNotificationTarget(name) {
    const confirmed = await this.confirmFn({
      title: "Remove notification target",
      message: `Remove the notification target "${name}"?`,
      confirmLabel: "Remove",
    });
    if (!confirmed) return;
    const result = await runMutation({
      label: `Remove ${name}`,
      path: `api/settings/notification-targets/${encodeURIComponent(name)}`,
      options: { method: "DELETE" },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      showProgress: false,
    });
    if (result.ok) {
      if (this.notificationEditingName === name) this.resetNotificationTargetEditor();
      await this.loadNotificationTargets();
    }
  }

  async saveNotificationControls() {
    const timezone = (this.notificationQuietTimezone?.value || "").trim();
    let windows;
    try {
      windows = collectQuietWindows(this.notificationQuietWindows);
    } catch (error) {
      this._setNotificationText(
        this.notificationControlsStatus,
        error?.message || "Invalid quiet-hours window.",
        true
      );
      return;
    }
    const eventTypes = this.notificationEventTypes
      .filter((input) => input.checked)
      .map((input) => input.value);
    const payload = {
      quiet_hours: windows,
      timezone: timezone || null,
      max_per_hour: Number(this.notificationMaxPerHour?.value || 0),
      cooldown_seconds: Number(this.notificationCooldown?.value || 0),
      event_types: eventTypes.length ? eventTypes : null,
      min_confidence: Number(this.notificationMinConfidence?.value || 0),
    };
    const result = await runMutation({
      label: "Save notification controls",
      path: "api/settings/notification-controls",
      options: {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control: this.notificationControlsSave,
      showProgress: false,
    });
    if (result.ok) {
      this._setNotificationText(this.notificationControlsStatus, "Notification controls saved.");
      await this.loadNotificationTargets();
    } else {
      this._setNotificationText(
        this.notificationControlsStatus,
        `Couldn't save: ${(result.error && result.error.message) || "failed"}`,
        true
      );
    }
  }

}

