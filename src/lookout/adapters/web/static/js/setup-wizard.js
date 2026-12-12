/**
 * 5-Step First-Run Onboarding Setup Wizard Controller.
 */
import { resolveUrl } from "./utils/url.js";
import { readErrorDetail } from "./utils/api.js";
import { resolveSetupContext, SETUP_SOURCES } from "./utils/entry-context.js";
import { ProviderAuthPanel } from "./components/provider-auth-card.js";
import {
  NativeDiscoveryPanel,
  mergeAdoptedCameras,
} from "./components/native-discovery.js";

// Mirrors lookout.config.schema.SENSITIVE_KEYS + {session_id, totp_key} (#204).
const WIZARD_SECRET_FIELD_NAMES = new Set([
  "password",
  "auth_token",
  "refresh_token",
  "api_key",
  "api_id",
  "key_id",
  "client_secret",
  "home_assistant_access_token",
  "home_assistant_token",
  "ha_access_token",
  "access_token",
  "mqtt_password",
  "user_id",
  "session_id",
  "totp_key",
]);
const URL_CREDENTIAL_FIELDS = new Set(["stream_url", "camUrl"]);
const URL_USERINFO = /([a-z][a-z0-9+.-]*:\/\/)[^/@\s]+@/gi;

const AI_PROVIDER_LABELS = {
  ollama: "Ollama (Local Private LAN)",
  gemini: "Google Gemini Cloud",
  opencode: "OpenCode Cloud",
  local_edge: "Tier 3 (Edge CPU Heuristic)",
};

// Sole source of step-1 field visibility, labels, placeholders and provider
// notes. Prefill values are still written for hidden groups so a later
// finalize keeps the configured host/model.
const AI_PROVIDER_FIELDS = {
  ollama: {
    showHost: true,
    showKey: false,
    showModel: true,
    hostRequired: true,
    hostLabel: "Server Endpoint / Host URL",
    hostPlaceholder: "http://localhost:11434",
    keyLabel: "API Key",
    keyPlaceholder: "Not needed for Ollama",
    modelLabel: "Model Name / Tag",
    modelPlaceholder: "moondream",
    note: "Ollama runs on your private LAN. Lookout only contacts the host URL you enter; frames never leave your network.",
  },
  gemini: {
    showHost: false,
    showKey: true,
    showModel: true,
    hostRequired: false,
    hostLabel: "Base URL",
    hostPlaceholder: "https://generativelanguage.googleapis.com/v1beta",
    keyLabel: "Gemini API Key",
    keyPlaceholder: "Paste your Gemini API key",
    modelLabel: "Model Name / Tag",
    modelPlaceholder: "gemini-3.5-flash-lite",
    note: "Gemini is a cloud provider: it requires an API key and sends sampled frames off your network.",
  },
  opencode: {
    showHost: false,
    showKey: true,
    showModel: true,
    hostRequired: false,
    hostLabel: "Base URL",
    hostPlaceholder: "https://api.opencode.ai/v1",
    keyLabel: "OpenCode API Key",
    keyPlaceholder: "Paste your OpenCode API key",
    modelLabel: "Model Name / Tag",
    modelPlaceholder: "deepseek-v4.1-flash",
    note: "OpenCode is a cloud provider: it requires an API key and sends sampled frames off your network.",
  },
  local_edge: {
    showHost: false,
    showKey: false,
    showModel: false,
    hostRequired: false,
    hostLabel: "Base URL",
    hostPlaceholder: "",
    keyLabel: "API Key",
    keyPlaceholder: "",
    modelLabel: "Model Name / Tag",
    modelPlaceholder: "",
    note: "The bundled ONNX detector runs on this device. No host, API key, or model name is needed.",
  },
};

const STEP_LABELS = ["AI Inference", "Cameras", "Household", "Alerts", "Finalize"];

const STREAM_SCHEMES = ["rtsp", "rtsps", "http", "https", "ring", "wyze"];
const FACE_IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp"];
const FACE_MAX_BYTES = 5 * 1024 * 1024;

export class SetupWizard {
  constructor({ locationSearch, storage, navigate } = {}) {
    this.locationSearch =
      locationSearch !== undefined
        ? locationSearch
        : typeof window !== "undefined" && window.location
          ? window.location.search || ""
          : "";
    this.context = resolveSetupContext(this.locationSearch, resolveUrl("/"));
    this.progressKey = `lookout.setupWizard.draft.v2.${this.context.source}`;
    this.storage = storage !== undefined ? storage : this.defaultStorage();
    this.navigate = navigate || null;
    this.progressCleared = false;
    this.purgeLegacyDrafts();

    this.currentStep = 1;
    this.totalSteps = 5;

    this.configData = this.defaultConfig();
    this.secretStatus = {};
    this.pendingSecrets = {};
    this.lastAiProvider = null;
    this.loadedFromExisting = false;
    this.configCompatible = true;
    this.configReason = "";
    this.dirty = {
      aiProvider: false,
      aiHost: false,
      aiKey: false,
      aiModel: false,
      resident: false,
      pet: false,
      notification: false,
      publicUrl: false,
    };

    this.initElements();
    this.bindEvents();
    this.applyEntryContext();
    if (!this.context.credentialsOnly) {
      this.updateStepView();
    }
  }

  defaultStorage() {
    try {
      return typeof window !== "undefined" ? window.sessionStorage || null : null;
    } catch (_) {
      return null;
    }
  }

  defaultConfig() {
    return {
      system_name: "Lookout",
      public_url: null,
      residents: [],
      pets: [],
      cameras: [],
      notification_targets: [],
      storage: {
        base_path: "./data",
        database_path: "./data/lookout.db",
        wal_mode: true,
        routine_retention_days: 7,
        critical_retention_days: 30,
        busy_timeout_ms: 5000,
        retention_days: 30,
        max_storage_gb: 100.0,
      },
      go2rtc: {
        api_url: "http://localhost:1984",
        timeout_seconds: 10.0,
      },
      ring: {
        auth_token: null,
        api_url: "https://api.ring.com",
        timeout_seconds: 15.0,
      },
      transcode: {
        ffmpeg_path: "ffmpeg",
        ffprobe_path: "ffprobe",
        use_stream_copy: true,
        max_threads: 2,
        nice_level: 10,
        temp_dir: "/dev/shm",
        gif_fps: 6,
        gif_width: 320,
        gif_duration: 2.5,
        thumbnail_count: 5,
      },
      cascade: {
        tiers: ["ollama", "opencode_go", "gemini", "opencode_free", "local_edge", "offline"],
        total_timeout_seconds: 25.0,
        fallback_category: "abstained",
      },
      ollama: {
        host: "http://localhost:11434",
        model: "moondream",
        timeout_seconds: 5.0,
        enabled: true,
      },
      opencode: {
        api_key: null,
        api_url: "https://api.opencode.ai/v1",
        model_go: "deepseek-v4.1-flash",
        model_free: "deepseek-v4.1-flash-free",
        timeout_seconds: 8.0,
        enabled: true,
      },
      gemini: {
        api_key: null,
        api_url: "https://generativelanguage.googleapis.com/v1beta",
        model: "gemini-3.5-flash-lite",
        timeout_seconds: 8.0,
        enabled: true,
      },
      face_recognition: {
        similarity_threshold: 0.6,
        model_name: "facenet-light",
        gallery_dir: null,
        enabled: true,
      },
      immich: {
        url: "http://localhost:2283",
        api_key: null,
        sync_interval_hours: 24,
        include_persons: [],
        enabled: true,
      },
      audio_classifier: {
        model_path: "models/yamnet.onnx",
        class_map_path: "models/yamnet_class_map.csv",
        confidence_threshold: 0.5,
        sample_rate: 16000,
        sound_label_categories: {
          glass_break: "acoustic_anomaly",
          car_alarm: "acoustic_anomaly",
          smoke_alarm: "acoustic_anomaly",
          siren: "acoustic_anomaly",
          gunshot: "acoustic_anomaly",
          scream: "acoustic_anomaly",
          alarm: null,
          other: null,
          ambient: null,
          silence: null,
          doorbell: null,
          speech: null,
          bark: null,
          dog_bark: null,
          dog_whimper: null,
          cat_meow: null,
        },
        emergency_labels: ["glass_break", "alarm", "smoke_alarm", "gunshot", "scream"],
        pet_labels: ["dog_bark", "dog_whimper", "cat_meow"],
        enabled: true,
      },
    };
  }

  initElements() {
    this.indicators = document.querySelectorAll(".step-indicator");
    this.panels = document.querySelectorAll(".step-panel");
    this.stepperNav = document.querySelector(".stepper-nav");
    this.setupFooter = document.querySelector(".setup-footer");
    this.setupMain = document.getElementById("setup-main");
    this.stepAnnouncement = document.getElementById("step-announcement");
    this.btnPrev = document.getElementById("btn-prev");
    this.btnNext = document.getElementById("btn-next");
    this.btnFinalize = document.getElementById("btn-finalize");

    // Entry-context chrome: title/subtitle and the credentials-only surface.
    this.setupTitle = document.getElementById("setup-title");
    this.setupSubtitle = document.getElementById("setup-subtitle");
    this.authOnlyPanel = document.getElementById("auth-only-panel");
    this.authOnlyTitle = document.getElementById("auth-only-title");
    this.authOnlyDesc = document.getElementById("auth-only-desc");
    this.authOnlyProvidersList = document.getElementById("auth-only-providers-list");
    this.btnAuthOnlyClose = document.getElementById("btn-auth-only-close");

    // Step 1: AI
    this.aiProviderSelect = document.getElementById("ai-provider");
    this.aiProviderNote = document.getElementById("ai-provider-note");
    this.hostGroup = document.getElementById("host-group");
    this.keyGroup = document.getElementById("key-group");
    this.modelGroup = document.getElementById("model-group");
    this.aiHostLabel = document.getElementById("ai-host-label");
    this.aiKeyLabel = document.getElementById("ai-key-label");
    this.aiModelLabel = document.getElementById("ai-model-label");
    this.aiHostInput = document.getElementById("ai-host");
    this.aiKeyInput = document.getElementById("ai-key");
    this.aiKeyStatus = document.getElementById("ai-key-status");
    this.aiModelInput = document.getElementById("ai-model");
    this.btnTestAi = document.getElementById("btn-test-ai");
    this.aiStatusPill = document.getElementById("ai-status-pill");

    // Step 2: Camera
    this.camIdInput = document.getElementById("cam-id");
    this.camNameInput = document.getElementById("cam-name");
    this.camUrlInput = document.getElementById("cam-url");
    this.camLocationInput = document.getElementById("cam-location");
    this.camEnabledInput = document.getElementById("cam-enabled");
    this.camTypeSelect = document.getElementById("cam-type");
    this.camIdError = document.getElementById("cam-id-error");
    this.camUrlError = document.getElementById("cam-url-error");
    this.btnTestCam = document.getElementById("btn-test-cam");
    this.camStatusPill = document.getElementById("cam-status-pill");
    this.btnAddCam = document.getElementById("btn-add-cam");
    this.cameraListEl = document.getElementById("cameras-list");

    // Step 2: provider accounts are rendered by the shared auth component.
    const onboardingMount = document.getElementById("sidecar-providers-list");
    this.providerCardsContainer = this.context.credentialsOnly
      ? this.authOnlyProvidersList || onboardingMount
      : onboardingMount;
    this.providerAuthPanel = new ProviderAuthPanel({
      container: this.providerCardsContainer,
      adoptMode: this.context.credentialsOnly ? "api" : "callback",
      onAdopt: this.context.credentialsOnly
        ? null
        : (manifest) =>
            this.adoptBridgeStream(
              manifest.id,
              manifest.default_stream_url || `rtsp://localhost:8554/${manifest.id}`,
              `${manifest.id}-camera`,
              manifest.default_camera_name || manifest.display_name || manifest.name || manifest.id
            ),
      onAuthComplete: (provider, status) => this.handleAuthComplete(provider, status),
    });

    this.nativeDiscoveryPanel = new NativeDiscoveryPanel({
      container: document.getElementById("native-discovery-panel"),
      onAdopted: (result) => this.handleNativeAdopted(result),
    });

    // Step 3: Residents & Pets
    this.residentNameInput = document.getElementById("resident-name");
    this.residentNameError = document.getElementById("resident-name-error");
    this.residentIdInput = document.getElementById("resident-id");
    this.faceDropzone = document.getElementById("setup-face-dropzone");
    this.faceFileInput = document.getElementById("setup-face-file");
    this.faceUploadStatus = document.getElementById("face-upload-status");
    this.petNameInput = document.getElementById("pet-name");
    this.petSpeciesSelect = document.getElementById("pet-species");

    // Step 4: Notifications
    this.notifNameInput = document.getElementById("notif-name");
    this.notifTypeSelect = document.getElementById("notif-type");
    this.notifDestInput = document.getElementById("notif-dest");
    this.notifDestError = document.getElementById("notif-dest-error");
    this.notifPublicUrlInput = document.getElementById("notif-public-url");
    this.notifPublicUrlError = document.getElementById("notif-public-url-error");
    this.btnTestNotif = document.getElementById("btn-test-notif");
    this.notifStatusPill = document.getElementById("notif-status-pill");

    // Step 5: Finalize
    this.reviewEl = document.getElementById("setup-review");
    this.setupError = document.getElementById("setup-error");
    if (this.setupError) this.setupError.hidden = true;
  }

  bindEvents() {
    this.btnPrev.addEventListener("click", () => this.prevStep());
    this.btnNext.addEventListener("click", () => this.nextStep());
    this.btnFinalize.addEventListener("click", () => this.finalize());
    if (this.btnAuthOnlyClose) {
      this.btnAuthOnlyClose.addEventListener("click", () => this.closeAndReturn());
    }

    // Dirty tracking: only edited fields are gathered into the payload.
    const markDirty = (flag, element, eventName = "input") => {
      if (element) {
        element.addEventListener(eventName, () => {
          this.dirty[flag] = true;
          this.saveProgress();
        });
      }
    };
    markDirty("aiHost", this.aiHostInput);
    markDirty("aiKey", this.aiKeyInput);
    markDirty("aiModel", this.aiModelInput);
    markDirty("resident", this.residentNameInput);
    markDirty("resident", this.residentIdInput);
    markDirty("pet", this.petNameInput);
    markDirty("pet", this.petSpeciesSelect, "change");
    markDirty("notification", this.notifNameInput);
    markDirty("notification", this.notifTypeSelect, "change");
    markDirty("notification", this.notifDestInput);
    markDirty("publicUrl", this.notifPublicUrlInput);
    if (this.notifPublicUrlInput) {
      this.notifPublicUrlInput.addEventListener("input", () =>
        this.clearFieldError(this.notifPublicUrlError, this.notifPublicUrlInput)
      );
    }

    if (this.aiProviderSelect) {
      this.aiProviderSelect.addEventListener("change", () => {
        this.dirty.aiProvider = true;
        this.dirty.aiHost = false;
        this.dirty.aiKey = false;
        this.dirty.aiModel = false;
        this.prefillAiFields(this.aiProviderSelect.value);
        this.saveProgress();
      });
    }

    // Secrets stay in memory per provider: a typed key is remembered on input
    // and survives switching away and back, but is never persisted.
    if (this.aiKeyInput) {
      this.aiKeyInput.addEventListener("input", () => {
        const provider = this.aiProviderSelect ? this.aiProviderSelect.value : null;
        this.rememberPendingSecret(
          this.secretPathForProvider(provider),
          this.aiKeyInput.value
        );
      });
    }

    if (this.indicators && typeof this.indicators.forEach === "function") {
      this.indicators.forEach((indicator) => {
        indicator.addEventListener("click", () => {
          this.goToStep(Number.parseInt(indicator.dataset.step, 10));
        });
      });
    }

    // Camera form edits persist a draft without claiming an onboarding step
    // edit (the fields are only gathered when the camera is added).
    const saveOnly = (element, eventName = "input") => {
      if (element) element.addEventListener(eventName, () => this.saveProgress());
    };
    saveOnly(this.camIdInput);
    saveOnly(this.camNameInput);
    saveOnly(this.camUrlInput);
    saveOnly(this.camLocationInput);
    saveOnly(this.camTypeSelect, "change");
    saveOnly(this.camEnabledInput, "change");

    if (typeof window !== "undefined" && window.addEventListener) {
      window.addEventListener("beforeunload", () => this.saveProgress());
      window.addEventListener("pagehide", () => this.saveProgress());
    }

    // Step 1: AI Test
    this.btnTestAi.addEventListener("click", async () => {
      const provider = this.aiProviderSelect.value;
      const host = this.aiHostInput.value.trim() || undefined;
      const apiKey = this.aiKeyInput.value.trim() || undefined;
      const model = this.aiModelInput.value.trim() || undefined;

      this.setStatus(this.aiStatusPill, "loading", "Testing connection...");
      try {
        const res = await fetch(resolveUrl("/api/setup/test-ai"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ provider, host, api_key: apiKey, model }),
        });
        const data = await res.json();
        if (data.status === "ok") {
          this.setStatus(this.aiStatusPill, "success", `Connected: ${data.message}`);
        } else {
          this.setStatus(this.aiStatusPill, "error", data.message || "Failed");
        }
      } catch (err) {
        this.setStatus(this.aiStatusPill, "error", err.message);
      }
    });

    // Step 2: Camera Test & Add
    this.btnTestCam.addEventListener("click", async () => {
      const streamUrl = this.camUrlInput.value.trim();
      if (!streamUrl) {
        this.setFieldError(
          this.camUrlError,
          this.camUrlInput,
          "Enter a stream URL before probing."
        );
        this.setStatus(this.camStatusPill, "error", "Stream URL is required.");
        return;
      }
      this.clearFieldError(this.camUrlError, this.camUrlInput);

      this.setStatus(this.camStatusPill, "loading", "Probing stream...");
      try {
        const res = await fetch(resolveUrl("/api/setup/test-camera"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ stream_url: streamUrl }),
        });
        if (!res.ok) {
          const detail = (await readErrorDetail(res)) || "Probe failed";
          this.setStatus(this.camStatusPill, "error", detail);
          return;
        }
        const data = await res.json();
        if (data.reachable) {
          this.setStatus(this.camStatusPill, "success", "Stream Reachable");
        } else {
          this.setStatus(
            this.camStatusPill,
            "error",
            data.error || data.message || "Unreachable"
          );
        }
      } catch (err) {
        this.setStatus(this.camStatusPill, "error", err.message);
      }
    });

    this.btnAddCam.addEventListener("click", () => this.addCameraFromForm());

    // Clear an inline error as soon as the offending control is edited.
    const clearOnInput = (input, errorEl) => {
      if (input) {
        input.addEventListener("input", () => this.clearFieldError(errorEl, input));
      }
    };
    clearOnInput(this.camIdInput, this.camIdError);
    clearOnInput(this.camUrlInput, this.camUrlError);
    clearOnInput(this.residentNameInput, this.residentNameError);
    clearOnInput(this.notifDestInput, this.notifDestError);

    // Step 3: Face Upload (click, keyboard, and drag & drop)
    if (this.faceDropzone && this.faceFileInput) {
      const openPicker = () => this.faceFileInput.click();
      this.faceDropzone.addEventListener("click", openPicker);
      this.faceDropzone.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
          if (event.preventDefault) event.preventDefault();
          openPicker();
        }
      });
      this.faceDropzone.addEventListener("dragover", (event) => {
        if (event.preventDefault) event.preventDefault();
        this.faceDropzone.classList.add("dragover");
      });
      this.faceDropzone.addEventListener("dragleave", () => {
        this.faceDropzone.classList.remove("dragover");
      });
      this.faceDropzone.addEventListener("drop", async (event) => {
        if (event.preventDefault) event.preventDefault();
        this.faceDropzone.classList.remove("dragover");
        const files =
          event.dataTransfer && event.dataTransfer.files ? event.dataTransfer.files : null;
        if (files && files[0]) await this.uploadFace(files[0]);
      });
      this.faceFileInput.addEventListener("change", async (e) => {
        if (e.target.files && e.target.files[0]) {
          await this.uploadFace(e.target.files[0]);
        }
      });
    }

    // Step 4: Notification Test
    this.btnTestNotif.addEventListener("click", async () => {
      const targetType = this.notifTypeSelect.value;
      const destination = this.notifDestInput.value.trim();
      if (!destination) {
        this.setFieldError(
          this.notifDestError,
          this.notifDestInput,
          "Enter a destination URL or topic before testing."
        );
        this.setStatus(this.notifStatusPill, "error", "Destination is required.");
        return;
      }
      this.clearFieldError(this.notifDestError, this.notifDestInput);

      this.setStatus(this.notifStatusPill, "loading", "Dispatching ping...");
      try {
        const res = await fetch(resolveUrl("/api/setup/test-notification"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            target_type: targetType,
            destination,
            public_url: this.notifPublicUrlInput
              ? this.notifPublicUrlInput.value.trim() || null
              : null,
          }),
        });
        if (!res.ok) {
          const detail = (await readErrorDetail(res)) || "Notification test failed";
          this.setStatus(this.notifStatusPill, "error", detail);
          return;
        }
        const data = await res.json();
        if (data.sent) {
          this.setStatus(this.notifStatusPill, "success", "Ping Delivered");
        } else {
          this.setStatus(
            this.notifStatusPill,
            "error",
            data.error || data.message || "Notification test failed"
          );
        }
      } catch (err) {
        this.setStatus(this.notifStatusPill, "error", err.message);
      }
    });
  }

  async loadExistingConfig() {
    try {
      const res = await fetch(resolveUrl("/api/setup/config"));
      if (res.ok) {
        const data = await res.json();
        if (data && typeof data === "object") {
          if (data.config && typeof data.config === "object") {
            this.configData = this.deepMerge(this.defaultConfig(), data.config);
          }
          this.secretStatus =
            data.secrets && typeof data.secrets === "object" ? data.secrets : {};
          this.loadedFromExisting = Boolean(data.configured);
          this.configCompatible = data.compatible !== false;
          this.configReason = data.reason || "";
          this.prefillFields();
          this.renderCameraList();
        }
      }
    } catch (_) {
      // Keep the hardcoded defaults when prefill is unavailable.
    }
    this.restoreProgress();
  }

  // ---------------------------------------------------------------------------
  // Entry context (onboarding / admin / reauth)
  // ---------------------------------------------------------------------------

  applyEntryContext() {
    if (!this.context.credentialsOnly) return;

    const hide = (element) => {
      if (!element) return;
      element.hidden = true;
      element.style.display = "none";
    };
    hide(this.stepperNav);
    hide(this.setupFooter);
    this.panels.forEach((panel) => panel.classList.remove("active"));

    // Paint the busy placeholder synchronously so the credentials surface
    // never flashes empty before /api/providers resolves.
    if (this.providerAuthPanel) this.providerAuthPanel.renderSkeleton();

    if (this.authOnlyPanel) this.authOnlyPanel.hidden = false;

    if (this.context.source === "reauth") {
      const provider = this.context.reauthProvider;
      const label = provider ? provider.charAt(0).toUpperCase() + provider.slice(1) : "";
      if (this.setupTitle) {
        this.setupTitle.textContent = provider
          ? `${label} Reauthentication`
          : "Provider Reauthentication";
      }
      if (this.setupSubtitle) {
        this.setupSubtitle.textContent =
          "Enter your credentials to restore access. You will return to the camera when finished.";
      }
      if (this.btnAuthOnlyClose) this.btnAuthOnlyClose.textContent = "Back to camera";
    } else {
      if (this.setupTitle) this.setupTitle.textContent = "Provider Credentials";
      if (this.setupSubtitle) {
        this.setupSubtitle.textContent =
          "Authenticate, rotate, or log out of your camera provider accounts. Changes save immediately.";
      }
      if (this.btnAuthOnlyClose) this.btnAuthOnlyClose.textContent = "Done";
    }
  }

  handleAuthComplete(provider, status) {
    if (this.nativeDiscoveryPanel) this.nativeDiscoveryPanel.refresh();
    if (this.context.source !== "reauth") return;
    if (this.providerAuthPanel) this.providerAuthPanel.closeModals();
    this.navigateTo(this.context.returnPath);
  }

  handleNativeAdopted(result) {
    if (!result || typeof result !== "object") return;
    const provider = String(result.provider || "").toLowerCase();
    this.configData.cameras = mergeAdoptedCameras(this.configData.cameras, result.cameras);
    if (provider) {
      if (!this.configData[provider] || typeof this.configData[provider] !== "object") {
        this.configData[provider] = {};
      }
      this.configData[provider].native_ingestion = true;
      this.configData[provider].native_device_ids = Array.isArray(result.native_device_ids)
        ? result.native_device_ids.slice()
        : [];
    }
    this.renderCameraList();
    this.saveProgress();
  }

  closeAndReturn() {
    if (!this.context.credentialsOnly) this.saveProgress();
    this.navigateTo(this.context.returnPath);
  }

  navigateTo(url) {
    if (this.navigate) {
      this.navigate(url);
      return;
    }
    if (typeof window !== "undefined" && window.location) {
      window.location.href = url;
    }
  }

  // ---------------------------------------------------------------------------
  // Draft progress
  // ---------------------------------------------------------------------------

  purgeLegacyDrafts() {
    if (!this.storage) return;
    // A v1 draft may already hold a cleartext secret, so it is deleted, not
    // migrated. In-progress wizard state is intentionally lost once.
    for (const source of SETUP_SOURCES) {
      try {
        this.storage.removeItem(`lookout.setupWizard.draft.v1.${source}`);
      } catch (_) {
        // Storage may be unavailable (private mode).
      }
    }
  }

  redactUrlForDisplay(url) {
    if (typeof url !== "string") return url;
    return url.replace(URL_USERINFO, "$1***@");
  }

  redactForStorage(value, key) {
    if (Array.isArray(value)) {
      return value.map((entry) => this.redactForStorage(entry, key));
    }
    if (value && typeof value === "object") {
      const clone = {};
      for (const [childKey, childValue] of Object.entries(value)) {
        clone[childKey] = this.redactForStorage(childValue, childKey);
      }
      return clone;
    }
    if (key && WIZARD_SECRET_FIELD_NAMES.has(key)) return null;
    if (key && URL_CREDENTIAL_FIELDS.has(key) && typeof value === "string") {
      return this.redactUrlForDisplay(value);
    }
    return value;
  }

  snapshotFormValues() {
    return {
      aiProvider: this.aiProviderSelect ? this.aiProviderSelect.value : "",
      aiHost: this.aiHostInput ? this.aiHostInput.value : "",
      aiModel: this.aiModelInput ? this.aiModelInput.value : "",
      camId: this.camIdInput ? this.camIdInput.value : "",
      camName: this.camNameInput ? this.camNameInput.value : "",
      camUrl: this.camUrlInput ? this.camUrlInput.value : "",
      camLocation: this.camLocationInput ? this.camLocationInput.value : "",
      camType: this.camTypeSelect ? this.camTypeSelect.value : "",
      camEnabled: this.camEnabledInput ? Boolean(this.camEnabledInput.checked) : true,
      residentName: this.residentNameInput ? this.residentNameInput.value : "",
      residentId: this.residentIdInput ? this.residentIdInput.value : "",
      petName: this.petNameInput ? this.petNameInput.value : "",
      petSpecies: this.petSpeciesSelect ? this.petSpeciesSelect.value : "",
      notifName: this.notifNameInput ? this.notifNameInput.value : "",
      notifType: this.notifTypeSelect ? this.notifTypeSelect.value : "",
      notifDest: this.notifDestInput ? this.notifDestInput.value : "",
      notifPublicUrl: this.notifPublicUrlInput ? this.notifPublicUrlInput.value : "",
    };
  }

  applyFormValues(values) {
    if (!values || typeof values !== "object") return;
    const setValue = (element, value) => {
      if (element && typeof value === "string") element.value = value;
    };
    setValue(this.aiProviderSelect, values.aiProvider);
    setValue(this.aiHostInput, values.aiHost);
    setValue(this.aiModelInput, values.aiModel);
    setValue(this.camIdInput, values.camId);
    setValue(this.camNameInput, values.camName);
    setValue(this.camUrlInput, values.camUrl);
    setValue(this.camLocationInput, values.camLocation);
    setValue(this.camTypeSelect, values.camType);
    if (this.camEnabledInput && typeof values.camEnabled === "boolean") {
      this.camEnabledInput.checked = values.camEnabled;
    }
    setValue(this.residentNameInput, values.residentName);
    setValue(this.residentIdInput, values.residentId);
    setValue(this.petNameInput, values.petName);
    setValue(this.petSpeciesSelect, values.petSpecies);
    setValue(this.notifNameInput, values.notifName);
    setValue(this.notifTypeSelect, values.notifType);
    setValue(this.notifDestInput, values.notifDest);
    setValue(this.notifPublicUrlInput, values.notifPublicUrl);
    this.applyProviderFields(
      this.aiProviderSelect ? this.aiProviderSelect.value : this.currentAiProvider()
    );
  }

  readProgress() {
    if (!this.storage) return null;
    try {
      const raw = this.storage.getItem(this.progressKey);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  saveProgress() {
    if (this.context.credentialsOnly || this.progressCleared || !this.storage) return;
    try {
      this.gatherStepData();
      this.storage.setItem(
        this.progressKey,
        JSON.stringify({
          version: 2,
          source: this.context.source,
          currentStep: this.currentStep,
          configData: this.redactForStorage(this.configData),
          dirty: this.dirty,
          formValues: this.redactForStorage(this.snapshotFormValues()),
          savedAt: Date.now(),
        })
      );
    } catch (_) {
      // Storage may be unavailable (private mode) or over quota.
    }
  }

  restoreProgress() {
    const draft = this.readProgress();
    if (!draft || draft.version !== 2 || draft.source !== this.context.source) return;

    if (draft.configData && typeof draft.configData === "object") {
      this.configData = this.deepMerge(this.defaultConfig(), draft.configData);
    }
    if (draft.dirty && typeof draft.dirty === "object") {
      this.dirty = { ...this.dirty, ...draft.dirty };
    }
    const step = Number.parseInt(draft.currentStep, 10);
    this.currentStep = Number.isFinite(step) ? Math.min(this.totalSteps, Math.max(1, step)) : 1;

    this.prefillFields();
    this.renderCameraList();
    this.applyFormValues(draft.formValues);
    this.updateStepView();
  }

  clearProgress() {
    this.progressCleared = true;
    if (!this.storage) return;
    try {
      this.storage.removeItem(this.progressKey);
    } catch (_) {
      // Nothing to clear when storage is unavailable.
    }
  }

  // ---------------------------------------------------------------------------
  // Navigation & finalize
  // ---------------------------------------------------------------------------

  async start() {
    await this.loadExistingConfig();
    if (!this.context.credentialsOnly) return;
    await this.checkSidecars();
    if (this.context.source === "reauth" && this.context.reauthProvider) {
      await this.startAuth(this.context.reauthProvider, true);
    }
  }

  deepMerge(base, override) {
    if (Array.isArray(override)) return override.slice();
    if (override && typeof override === "object") {
      const result =
        base && typeof base === "object" && !Array.isArray(base) ? { ...base } : {};
      for (const [key, value] of Object.entries(override)) {
        result[key] = this.deepMerge(result[key], value);
      }
      return result;
    }
    return override === undefined ? base : override;
  }

  currentAiProvider() {
    const tier = this.configData?.cascade?.tiers?.[0];
    if (tier === "opencode_go" || tier === "opencode_free") return "opencode";
    if (tier === "local_edge" || tier === "offline") return "local_edge";
    if (tier === "gemini") return "gemini";
    return "ollama";
  }

  secretPathForProvider(provider) {
    if (provider === "gemini") return "gemini.api_key";
    if (provider === "opencode") return "opencode.api_key";
    return null;
  }

  rememberPendingSecret(path, value) {
    if (!path) return;
    if (value === null || value === undefined || String(value).trim() === "") {
      delete this.pendingSecrets[path];
      return;
    }
    this.pendingSecrets[path] = value;
  }

  prefillFields() {
    const provider = this.currentAiProvider();
    if (this.aiProviderSelect) this.aiProviderSelect.value = provider;
    this.prefillAiFields(provider);

    const resident = this.configData.residents?.[0];
    if (resident) {
      if (this.residentNameInput) this.residentNameInput.value = resident.name || "";
      if (this.residentIdInput) this.residentIdInput.value = resident.id || "";
    }

    const pet = this.configData.pets?.[0];
    if (pet) {
      if (this.petNameInput) this.petNameInput.value = pet.name || "";
      if (this.petSpeciesSelect) this.petSpeciesSelect.value = pet.species || "dog";
    }

    const target = this.configData.notification_targets?.[0];
    if (target) {
      if (this.notifNameInput) this.notifNameInput.value = target.name || "";
      const targetType = target.target_type || "ntfy";
      if (this.notifTypeSelect) this.notifTypeSelect.value = targetType;
      if (this.notifDestInput) this.notifDestInput.value = target.destination || "";
      if (targetType !== "ntfy" && this.notifStatusPill) {
        this.setStatus(
          this.notifStatusPill,
          "error",
          `Target type "${targetType}" is unsupported — only ntfy can be dispatched.`
        );
      }
    }

    if (this.notifPublicUrlInput) {
      this.notifPublicUrlInput.value = this.configData.public_url || "";
    }
  }

  prefillAiFields(provider) {
    let host = "";
    let model = "";
    let secretKey = null;

    this.lastAiProvider = provider;

    if (provider === "ollama") {
      host = this.configData.ollama?.host || "";
      model = this.configData.ollama?.model || "";
    } else if (provider === "gemini") {
      host = this.configData.gemini?.api_url || "";
      model = this.configData.gemini?.model || "";
      secretKey = "gemini.api_key";
    } else if (provider === "opencode") {
      host = this.configData.opencode?.api_url || "";
      model = this.configData.opencode?.model_go || "";
      secretKey = "opencode.api_key";
    }

    if (this.aiHostInput) this.aiHostInput.value = host;
    if (this.aiModelInput) this.aiModelInput.value = model;
    if (this.aiKeyInput) {
      const pending = secretKey ? this.pendingSecrets[secretKey] : "";
      this.aiKeyInput.value = pending || "";
    }
    this.setSecretStatus(
      this.aiKeyStatus,
      secretKey ? Boolean(this.secretStatus[secretKey]) : false
    );
    this.applyProviderFields(provider);
  }

  /**
   * Derive step-1 visibility, labels, placeholders and aria-required state from
   * AI_PROVIDER_FIELDS. This is the only writer of provider-driven fields.
   */
  applyProviderFields(provider) {
    const fields = AI_PROVIDER_FIELDS[provider] || AI_PROVIDER_FIELDS.ollama;

    if (this.hostGroup) this.hostGroup.hidden = !fields.showHost;
    if (this.keyGroup) this.keyGroup.hidden = !fields.showKey;
    if (this.modelGroup) this.modelGroup.hidden = !fields.showModel;

    if (this.aiHostLabel) this.aiHostLabel.textContent = fields.hostLabel;
    if (this.aiKeyLabel) this.aiKeyLabel.textContent = fields.keyLabel;
    if (this.aiModelLabel) this.aiModelLabel.textContent = fields.modelLabel;

    if (this.aiHostInput) this.aiHostInput.setAttribute("placeholder", fields.hostPlaceholder);
    if (this.aiKeyInput) this.aiKeyInput.setAttribute("placeholder", fields.keyPlaceholder);
    if (this.aiModelInput) {
      this.aiModelInput.setAttribute("placeholder", fields.modelPlaceholder);
    }

    const setRequired = (input, required) => {
      if (!input) return;
      if (required) input.setAttribute("aria-required", "true");
      else input.removeAttribute("aria-required");
    };
    const secretPath = this.secretPathForProvider(provider);
    const keyConfigured = secretPath
      ? Boolean(this.secretStatus[secretPath] || this.pendingSecrets[secretPath])
      : false;
    setRequired(this.aiHostInput, Boolean(fields.showHost && fields.hostRequired));
    setRequired(this.aiModelInput, Boolean(fields.showModel));
    setRequired(this.aiKeyInput, Boolean(fields.showKey && !keyConfigured));

    if (this.aiProviderNote) this.aiProviderNote.textContent = fields.note;
  }

  setSecretStatus(element, configured) {
    if (!element) return;
    element.textContent = configured
      ? "Configured — leave blank to keep existing"
      : "Not configured";
    element.dataset.configured = configured ? "true" : "false";
  }

  setFaceStatus(tone, text) {
    if (!this.faceUploadStatus) return;
    this.faceUploadStatus.className = "field-status";
    this.faceUploadStatus.classList.remove("is-success", "is-error", "is-loading");
    if (tone === "error") this.faceUploadStatus.classList.add("is-error");
    else if (tone === "success") this.faceUploadStatus.classList.add("is-success");
    else this.faceUploadStatus.classList.add("is-loading");
    this.faceUploadStatus.textContent = text;
  }

  resetFaceFileInput() {
    if (this.faceFileInput) this.faceFileInput.value = "";
  }

  setFieldError(errorEl, input, message) {
    if (errorEl) {
      errorEl.textContent = message;
      errorEl.hidden = false;
    }
    if (input) input.setAttribute("aria-invalid", "true");
  }

  clearFieldError(errorEl, input) {
    if (errorEl) {
      errorEl.textContent = "";
      errorEl.hidden = true;
    }
    if (input) input.removeAttribute("aria-invalid");
  }

  validatePublicUrl() {
    const value = this.notifPublicUrlInput
      ? this.notifPublicUrlInput.value.trim()
      : "";
    if (!value) {
      this.clearFieldError(this.notifPublicUrlError, this.notifPublicUrlInput);
      return true;
    }
    if (!/^https?:\/\/[^\s]+$/i.test(value)) {
      this.setFieldError(
        this.notifPublicUrlError,
        this.notifPublicUrlInput,
        "Enter an absolute http:// or https:// URL, or leave this blank."
      );
      return false;
    }
    this.clearFieldError(this.notifPublicUrlError, this.notifPublicUrlInput);
    return true;
  }

  async uploadFace(file) {
    const residentName = this.residentNameInput
      ? this.residentNameInput.value.trim()
      : "";
    if (!residentName) {
      const message = "Enter the resident name before uploading a face photo.";
      this.setFieldError(this.residentNameError, this.residentNameInput, message);
      this.setFaceStatus("error", message);
      this.resetFaceFileInput();
      return;
    }
    this.clearFieldError(this.residentNameError, this.residentNameInput);

    const type = String(file.type || "").toLowerCase();
    if (!FACE_IMAGE_TYPES.includes(type)) {
      this.setFaceStatus("error", "Unsupported file type. Use a JPEG, PNG, or WebP image.");
      this.resetFaceFileInput();
      return;
    }
    if (typeof file.size === "number" && file.size > FACE_MAX_BYTES) {
      this.setFaceStatus("error", "Face photo must be 5 MB or smaller.");
      this.resetFaceFileInput();
      return;
    }

    const residentId = this.residentIdInput.value.trim() || "resident-1";
    const formData = new FormData();
    formData.append("file", file);
    formData.append("resident_id", residentId);

    this.setFaceStatus("loading", "Uploading face...");
    try {
      const res = await fetch(resolveUrl("/api/setup/upload-face"), {
        method: "POST",
        body: formData,
      });
      if (!res.ok) {
        const detail = (await readErrorDetail(res)) || "Upload failed";
        this.setFaceStatus("error", `Upload failed: ${detail}`);
        this.resetFaceFileInput();
        return;
      }
      this.setFaceStatus("success", `Uploaded ${file.name} for ${residentId}`);
    } catch (err) {
      this.setFaceStatus("error", `Upload failed: ${err.message}`);
      this.resetFaceFileInput();
    }
  }

  readCameraDraft() {
    const id = this.camIdInput ? this.camIdInput.value.trim() : "";
    return {
      id,
      name: this.camNameInput ? this.camNameInput.value.trim() || id : id,
      stream_url: this.camUrlInput ? this.camUrlInput.value.trim() : "",
      camera_type: this.camTypeSelect ? this.camTypeSelect.value : "generic",
      location: this.camLocationInput ? this.camLocationInput.value.trim() || null : null,
      enabled: this.camEnabledInput ? this.camEnabledInput.checked : true,
    };
  }

  validateCameraDraft(draft) {
    const errors = [];
    if (!draft.id) {
      errors.push({
        errorEl: this.camIdError,
        input: this.camIdInput,
        message: "Camera ID is required.",
      });
    } else if (
      Array.isArray(this.configData.cameras) &&
      this.configData.cameras.some((camera) => camera.id === draft.id)
    ) {
      errors.push({
        errorEl: this.camIdError,
        input: this.camIdInput,
        message: `Camera ID "${draft.id}" is already in use.`,
      });
    }

    const match = /^([a-z][a-z0-9+.-]*):/i.exec(draft.stream_url);
    const scheme = match ? match[1].toLowerCase() : "";
    if (!draft.stream_url) {
      errors.push({
        errorEl: this.camUrlError,
        input: this.camUrlInput,
        message: "Stream URL is required.",
      });
    } else if (!STREAM_SCHEMES.includes(scheme)) {
      errors.push({
        errorEl: this.camUrlError,
        input: this.camUrlInput,
        message: `Allowed schemes: ${STREAM_SCHEMES.join(", ")}.`,
      });
    }
    return errors;
  }

  addCameraFromForm() {
    const draft = this.readCameraDraft();
    this.clearFieldError(this.camIdError, this.camIdInput);
    this.clearFieldError(this.camUrlError, this.camUrlInput);

    const errors = this.validateCameraDraft(draft);
    if (errors.length > 0) {
      errors.forEach((entry) => this.setFieldError(entry.errorEl, entry.input, entry.message));
      if (errors[0].input && typeof errors[0].input.focus === "function") {
        errors[0].input.focus();
      }
      return;
    }

    const isNative = draft.camera_type === "ring" || draft.camera_type === "wyze";
    this.configData.cameras.push({
      id: draft.id,
      name: draft.name,
      stream_url: draft.stream_url,
      camera_type: draft.camera_type,
      provider:
        draft.camera_type === "ring"
          ? "ring"
          : draft.camera_type === "wyze"
            ? "wyze"
            : draft.camera_type === "go2rtc"
              ? "go2rtc"
              : "generic",
      native_provider: isNative ? draft.camera_type : null,
      native_device_id: isNative ? draft.id : null,
      location: draft.location,
      enabled: draft.enabled,
      sensitivity: 0.5,
      record_duration: 10.0,
    });

    this.renderCameraList();
    this.camIdInput.value = "";
    this.camNameInput.value = "";
    this.camUrlInput.value = "";
    if (this.camLocationInput) this.camLocationInput.value = "";
    this.clearFieldError(this.camIdError, this.camIdInput);
    this.clearFieldError(this.camUrlError, this.camUrlInput);
    this.saveProgress();
  }

  renderCameraList() {
    if (!this.cameraListEl) return;
    this.cameraListEl.innerHTML = "";

    this.configData.cameras.forEach((c, idx) => {
      const item = document.createElement("div");
      item.className = "setup-camera-row";

      // Built from textContent so a camera name can never inject markup.
      const nameEl = document.createElement("span");
      nameEl.className = "setup-camera-name";
      nameEl.textContent = `${c.name} (${c.id})`;

      const urlEl = document.createElement("span");
      urlEl.className = "setup-camera-url";
      urlEl.textContent = c.stream_url;

      const removeBtn = document.createElement("button");
      removeBtn.className = "btn btn-danger setup-camera-remove";
      removeBtn.type = "button";
      removeBtn.textContent = "Remove";
      removeBtn.setAttribute("aria-label", `Remove ${c.name || c.id} camera`);
      removeBtn.addEventListener("click", () => {
        this.configData.cameras.splice(idx, 1);
        this.renderCameraList();
        this.saveProgress();
      });

      item.appendChild(nameEl);
      item.appendChild(urlEl);
      item.appendChild(removeBtn);
      this.cameraListEl.appendChild(item);
    });
  }

  setStatus(pillEl, type, text) {
    if (!pillEl) return;
    pillEl.className = `status-pill ${type}`;
    pillEl.textContent = text;
  }

  goToStep(step) {
    const target = Number.parseInt(step, 10);
    if (!Number.isFinite(target)) return;
    const clamped = Math.min(this.totalSteps, Math.max(1, target));
    if (clamped === this.currentStep) {
      this.updateStepView();
      return;
    }
    this.gatherStepData();
    this.currentStep = clamped;
    this.updateStepView();
    this.saveProgress();
  }

  nextStep() {
    this.gatherStepData();
    if (this.currentStep < this.totalSteps) {
      this.currentStep += 1;
      this.updateStepView();
      this.saveProgress();
    }
  }

  prevStep() {
    if (this.currentStep > 1) {
      this.gatherStepData();
      this.saveProgress();
      this.currentStep -= 1;
      this.updateStepView();
    }
  }

  resetStepScroll() {
    if (this.setupMain) this.setupMain.scrollTop = 0;
    const panel = this.panels ? this.panels[this.currentStep - 1] : null;
    if (panel && typeof panel.focus === "function") panel.focus();
    if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
      window.scrollTo({ top: 0 });
    }
  }

  announceStep() {
    if (!this.stepAnnouncement) return;
    const label = STEP_LABELS[this.currentStep - 1] || "";
    this.stepAnnouncement.textContent = `Step ${this.currentStep} of ${this.totalSteps}: ${label}`;
  }

  gatherStepData() {
    if (this.currentStep === 1) {
      const p = this.aiProviderSelect.value;
      const host = this.aiHostInput.value.trim();
      const model = this.aiModelInput.value.trim();
      const key = this.aiKeyInput.value.trim();

      if (p === "ollama") {
        if (this.dirty.aiHost && host) this.configData.ollama.host = host;
        if (this.dirty.aiModel && model) this.configData.ollama.model = model;
      } else if (p === "gemini") {
        if (this.dirty.aiHost && host) this.configData.gemini.api_url = host;
        if (this.dirty.aiModel && model) this.configData.gemini.model = model;
      } else if (p === "opencode") {
        if (this.dirty.aiHost && host) this.configData.opencode.api_url = host;
        if (this.dirty.aiModel && model) this.configData.opencode.model_go = model;
      }
      // Only an edited key field may change the retained secret. A provider
      // change resets the dirty flag before restoring a pending value into the
      // input, so writing unconditionally would erase the key that is visible.
      if (this.dirty.aiKey) {
        this.rememberPendingSecret(this.secretPathForProvider(p), key);
      }
    } else if (this.currentStep === 3) {
      const resName = this.residentNameInput.value.trim();
      const resId = this.residentIdInput.value.trim() || "resident-1";
      if (this.dirty.resident && resName) {
        if (!Array.isArray(this.configData.residents)) this.configData.residents = [];
        if (this.configData.residents.length === 0) {
          this.configData.residents.push({
            id: resId,
            name: resName,
            notification_targets: [],
            enrolled_faces: [],
          });
        } else {
          this.configData.residents[0].name = resName;
          this.configData.residents[0].id = resId;
        }
      }
      const petName = this.petNameInput.value.trim();
      if (this.dirty.pet && petName) {
        if (!Array.isArray(this.configData.pets)) this.configData.pets = [];
        if (this.configData.pets.length === 0) {
          this.configData.pets.push({
            id: petName.toLowerCase(),
            name: petName,
            species: this.petSpeciesSelect.value,
          });
        } else {
          this.configData.pets[0].name = petName;
          this.configData.pets[0].species = this.petSpeciesSelect.value;
        }
      }
    } else if (this.currentStep === 4) {
      const publicUrl = this.notifPublicUrlInput
        ? this.notifPublicUrlInput.value.trim()
        : "";
      if (this.dirty.publicUrl && this.validatePublicUrl()) {
        this.configData.public_url = publicUrl || null;
      }
      if (!this.dirty.notification) return;
      const targetName = this.notifNameInput.value.trim();
      const targetType = this.notifTypeSelect.value;
      const dest = this.notifDestInput.value.trim();
      if (!targetName || !dest) return;
      if (!Array.isArray(this.configData.notification_targets)) {
        this.configData.notification_targets = [];
      }
      if (this.configData.notification_targets.length === 0) {
        this.configData.notification_targets.push({
          name: targetName,
          target_type: targetType,
          destination: dest,
          min_threat_level: 1,
          enabled: true,
        });
      } else {
        const target = this.configData.notification_targets[0];
        const previousName = target.name;
        target.name = targetName;
        target.target_type = targetType;
        target.destination = dest;
        if (
          previousName !== targetName &&
          Array.isArray(this.configData.residents) &&
          this.configData.residents.length > 0
        ) {
          const resident = this.configData.residents[0];
          resident.notification_targets = (resident.notification_targets || []).map(
            (name) => (name === previousName ? targetName : name)
          );
        }
      }
    }
  }

  renderReviewSummary() {
    if (!this.reviewEl) return;
    for (const child of [...this.reviewEl.children]) this.reviewEl.removeChild(child);

    const provider = this.aiProviderSelect ? this.aiProviderSelect.value : this.currentAiProvider();
    const ai = this.reviewAiValues(provider);

    this.appendReviewRow("System name", this.configData.system_name || "Lookout");
    this.appendReviewRow("AI provider", AI_PROVIDER_LABELS[provider] || provider);
    this.appendReviewRow("AI model", ai.model);
    this.appendReviewRow("AI host", ai.host);
    this.appendReviewRow("AI API key", this.reviewSecretStatus(provider));

    const cameras = Array.isArray(this.configData.cameras) ? this.configData.cameras : [];
    if (cameras.length === 0) {
      this.appendReviewRow("Cameras", "None");
    } else {
      for (const camera of cameras) {
        const url = this.redactUrlForDisplay(camera.stream_url || "");
        this.appendReviewRow(
          "Camera",
          `${camera.name || camera.id} (${camera.id}, ${camera.camera_type || "generic"}) — ${url}`
        );
      }
    }

    this.appendReviewRow("Residents", this.joinNames(this.configData.residents));
    this.appendReviewRow("Pets", this.joinNames(this.configData.pets));

    const targets = Array.isArray(this.configData.notification_targets)
      ? this.configData.notification_targets
      : [];
    this.appendReviewRow(
      "Notifications",
      targets.length === 0
        ? "None"
        : targets
            .map(
              (target) =>
                `${target.target_type || "ntfy"} → ${this.notificationDestinationDisplay(
                  target.destination
                )}`
            )
            .join(", ")
    );
    this.appendReviewRow(
      "Notification links",
      this.configData.public_url || "not set (links omitted)"
    );

    this.appendReviewRow("Storage", this.configData.storage?.base_path || "None");
    this.appendReviewRow(
      "Retention",
      `${this.configData.storage?.routine_retention_days ?? 7} routine / ${
        this.configData.storage?.critical_retention_days ?? 30
      } critical days`
    );
  }

  reviewAiValues(provider) {
    if (provider === "gemini") {
      return {
        model: this.configData.gemini?.model || "",
        host: this.configData.gemini?.api_url || "",
      };
    }
    if (provider === "opencode") {
      return {
        model: this.configData.opencode?.model_go || "",
        host: this.configData.opencode?.api_url || "",
      };
    }
    if (provider === "ollama") {
      return {
        model: this.configData.ollama?.model || "",
        host: this.configData.ollama?.host || "",
      };
    }
    return { model: "", host: "" };
  }

  reviewSecretStatus(provider) {
    const path = this.secretPathForProvider(provider);
    if (!path) return "None";
    if (this.pendingSecrets[path]) return "new key will be saved (hidden)";
    if (this.secretStatus[path]) return "configured (hidden)";
    return "not set";
  }

  joinNames(entries) {
    const names = (Array.isArray(entries) ? entries : [])
      .map((entry) => (entry && entry.name ? String(entry.name) : ""))
      .filter(Boolean);
    return names.length === 0 ? "None" : names.join(", ");
  }

  notificationDestinationDisplay(destination) {
    const value = typeof destination === "string" ? destination : "";
    if (!value) return "None";
    try {
      const parsed = new URL(value);
      return parsed.host || value;
    } catch (_) {
      return value;
    }
  }

  appendReviewRow(label, value) {
    if (!this.reviewEl) return;
    const row = document.createElement("div");
    row.className = "setup-review-row";

    const term = document.createElement("span");
    term.className = "setup-review-term";
    term.textContent = label;

    const valueEl = document.createElement("span");
    valueEl.className = "setup-review-value";
    valueEl.textContent =
      value === null || value === undefined || value === "" ? "None" : String(value);

    row.appendChild(term);
    row.appendChild(valueEl);
    this.reviewEl.appendChild(row);
  }

  updateStepView() {
    this.clearSetupError();
    this.indicators.forEach((ind, idx) => {
      const stepIdx = idx + 1;
      const active = stepIdx === this.currentStep;
      ind.classList.toggle("active", active);
      ind.classList.toggle("completed", stepIdx < this.currentStep);
      if (active) ind.setAttribute("aria-current", "step");
      else ind.removeAttribute("aria-current");
    });

    this.panels.forEach((panel, idx) => {
      panel.classList.toggle("active", idx + 1 === this.currentStep);
    });

    this.btnPrev.style.display = this.currentStep === 1 ? "none" : "inline-flex";
    this.btnNext.style.display = this.currentStep === this.totalSteps ? "none" : "inline-flex";
    this.btnFinalize.style.display = this.currentStep === this.totalSteps ? "inline-flex" : "none";

    if (this.currentStep === 2) {
      this.checkSidecars();
    }

    if (this.currentStep === 5) {
      this.gatherStepData();
      // No default/mock camera or notification target is auto-seeded; both
      // must be added explicitly by the operator.
      this.renderReviewSummary();
    }

    // Every step opens at the top with the footer pinned, and the change is
    // announced to assistive technology.
    this.resetStepScroll();
    this.announceStep();
  }

  buildFinalizePayload() {
    const payload = JSON.parse(JSON.stringify(this.configData));
    for (const [path, value] of Object.entries(this.pendingSecrets)) {
      const parts = path.split(".");
      let node = payload;
      for (let i = 0; i < parts.length - 1; i += 1) {
        const part = parts[i];
        if (!node[part] || typeof node[part] !== "object") node[part] = {};
        node = node[part];
      }
      node[parts[parts.length - 1]] = value;
    }
    return payload;
  }

  findRedactedStreamUrl(payload) {
    const cameras = Array.isArray(payload?.cameras) ? payload.cameras : [];
    for (const camera of cameras) {
      if (typeof camera.stream_url === "string" && camera.stream_url.includes("***@")) {
        return `Camera "${camera.name || camera.id}" (${camera.id}) needs its stream URL re-entered: the saved draft stripped its credentials. Remove and re-add the camera, then finalize.`;
      }
    }
    return null;
  }

  showSetupError(message) {
    if (!this.setupError) return;
    this.setupError.textContent = String(message || "");
    this.setupError.hidden = false;
  }

  clearSetupError() {
    if (!this.setupError) return;
    this.setupError.textContent = "";
    this.setupError.hidden = true;
  }

  async finalize() {
    if (this.context.credentialsOnly) {
      this.closeAndReturn();
      return;
    }

    this.clearSetupError();
    if (!this.configCompatible) {
      this.showSetupError(
        "This configuration was written by a newer Lookout" +
          (this.configReason ? ` (${this.configReason})` : "") +
          "; upgrade Lookout instead of rewriting it."
      );
      return;
    }
    this.gatherStepData();
    if (!this.validatePublicUrl()) {
      this.showSetupError(
        "Enter an absolute http:// or https:// public Lookout URL, or leave it blank."
      );
      return;
    }
    const payload = this.buildFinalizePayload();
    const blocked = this.findRedactedStreamUrl(payload);
    if (blocked) {
      this.showSetupError(blocked);
      return;
    }

    this.btnFinalize.disabled = true;
    this.btnFinalize.textContent = "Writing Configuration...";

    try {
      const res = await fetch(resolveUrl("/api/setup/finalize"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (!res.ok) {
        throw new Error((await readErrorDetail(res)) || "Setup finalization failed.");
      }

      // Success - Return to the launch surface (the viewer by default).
      this.pendingSecrets = {};
      this.clearProgress();
      this.navigateTo(this.context.returnPath);
    } catch (err) {
      this.showSetupError(`Could not finalize setup: ${err.message}`);
      this.btnFinalize.disabled = false;
      this.btnFinalize.textContent = "Finalize & Launch";
    }
  }

  async checkSidecars() {
    if (this.providerAuthPanel) await this.providerAuthPanel.refresh();
    if (this.nativeDiscoveryPanel) await this.nativeDiscoveryPanel.refresh();
  }

  startAuth(provider, force = false) {
    if (!this.providerAuthPanel) return;
    return this.providerAuthPanel.startAuth(provider, force);
  }

  adoptBridgeStream(provider, defaultUrl, defaultId, defaultName) {
    if (this.camIdInput) this.camIdInput.value = defaultId;
    if (this.camNameInput) this.camNameInput.value = defaultName;
    if (this.camUrlInput) this.camUrlInput.value = defaultUrl;
    if (this.camTypeSelect) this.camTypeSelect.value = provider;
    if (this.btnAddCam) this.btnAddCam.click();
  }
}


document.addEventListener("DOMContentLoaded", async () => {
  const wizard = new SetupWizard();
  await wizard.start();
  // Expose the wizard so the viewer's "Reauthenticate" camera action can open
  // this same credential modal with force=true (the AC4 Rotate path).
  window.lookoutWizard = wizard;
});
