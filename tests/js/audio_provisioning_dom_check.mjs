// Headless harness for the Settings -> Audio provisioning panel (#289).
// Builds the real SettingsModal against a shim modal containing the Audio
// panel ids, then proves status/paths/last-validation rendering, the failed
// validation message, FormData uploads, and the per-camera PATCH toggle.
// Invoked as:
//   node tests/js/audio_provisioning_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";

import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node audio_provisioning_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { body, documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", search: "", href: "", pathname: "/" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

const {
  AUDIO_CLASS_MAP_ACCEPT,
  AUDIO_MODEL_ACCEPT,
  audioProvisioningView,
  audioValidationMessage,
  buildAudioUploadForm,
} = await import(pathToFileURL(`${jsDir}/utils/audio-provisioning.js`).href);

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

const fakeFile = (name) => new File([new Uint8Array([0x01])], name);

const STAMP = "2026-12-12T18:00:00+00:00";

const availablePayload = {
  config: {
    enabled: true,
    model_path: "models/yamnet-0123456789abcdef.onnx",
    class_map_path: "models/yamnet-class-map-fedcba9876543210.csv",
    confidence_threshold: 0.5,
    sample_rate: 16000,
    sound_label_categories: { dog_bark: null, siren: "acoustic_anomaly" },
  },
  status: {
    enabled: true,
    available: true,
    reason: null,
    model_path: "models/yamnet-0123456789abcdef.onnx",
    class_map_path: "models/yamnet-class-map-fedcba9876543210.csv",
    class_count: 5,
  },
  provisioning: {
    model_exists: true,
    class_map_exists: true,
    last_validation: {
      valid: true,
      reason: null,
      detail: "validated 5 classes; smoke label dog_bark (0.94)",
      class_count: 5,
      smoke_label: "dog_bark",
      smoke_confidence: 0.94,
      checked_at: STAMP,
    },
  },
};

const unavailablePayload = {
  config: {
    enabled: true,
    model_path: "models/yamnet.tflite",
    class_map_path: "models/yamnet_class_map.csv",
  },
  status: {
    enabled: true,
    available: false,
    reason: "model_format_unsupported",
    model_path: "models/yamnet.tflite",
    class_map_path: "models/yamnet_class_map.csv",
    class_count: null,
  },
  provisioning: { model_exists: false, class_map_exists: false, last_validation: null },
};

const patches = [];
const uploads = [];
let uploadShouldFail = false;

const fetchImpl = async (path, options = {}) => {
  const requestPath = String(path);
  if (requestPath === "api/settings/audio") {
    return { ok: true, status: 200, json: async () => availablePayload };
  }
  if (requestPath === "api/settings/audio/model/validate") {
    return {
      ok: false,
      status: 422,
      json: async () => ({
        valid: false,
        reason: "class_map_model_mismatch",
        detail: "The model outputs 5 classes but the class map has 2",
      }),
    };
  }
  if (requestPath === "api/settings/audio/model") {
    uploads.push(options.body);
    if (uploadShouldFail) {
      return {
        ok: false,
        status: 422,
        json: async () => ({
          valid: false,
          reason: "model_format_unsupported",
          detail: "Only .onnx YAMNet models are supported",
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ status: "ok", validation: availablePayload.provisioning.last_validation }),
    };
  }
  if (requestPath === "api/cameras") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        cameras: [
          { id: "cam1", name: "Front", audio_classification_enabled: null },
          { id: "cam2", name: "Back", audio_classification_enabled: true },
        ],
      }),
    };
  }
  if (requestPath === "api/cameras/cam1/settings") {
    patches.push({ path: requestPath, options });
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  }
  throw new Error(`unexpected request: ${requestPath}`);
};

function el(tag, id, parent) {
  const node = new El(tag);
  if (id) node.id = id;
  parent.appendChild(node);
  return node;
}

function buildModal() {
  const root = new El("div");
  root.id = "settings-modal";
  const nav = new El("nav");
  nav.className = "settings-nav";
  root.appendChild(nav);

  const panel = new El("section");
  panel.className = "settings-section settings-panel";
  panel.dataset.settingsPanel = "audio";
  const tab = new El("a");
  tab.className = "btn btn-sm settings-tab";
  tab.dataset.settingsTab = "audio";
  nav.appendChild(tab);
  root.appendChild(panel);

  const capability = el("div", "audio-capability-status", panel);
  capability.className = "cam-notif-status";
  const modelPath = el("span", "audio-model-path", panel);
  const classMapPath = el("span", "audio-class-map-path", panel);
  const lastValidation = el("span", "audio-last-validation", panel);
  const enabled = el("input", "setting-audio-enabled", panel);
  enabled.type = "checkbox";
  const threshold = el("input", "setting-audio-threshold", panel);
  threshold.type = "number";
  const taxonomy = el("textarea", "audio-taxonomy-json", panel);
  const controlsStatus = el("div", "audio-controls-status", panel);
  const controlsSave = el("button", "audio-controls-save", panel);
  const modelFile = el("input", "audio-model-file", panel);
  modelFile.type = "file";
  const classMapFile = el("input", "audio-class-map-file", panel);
  classMapFile.type = "file";
  const validateBtn = el("button", "audio-validate-btn", panel);
  const uploadBtn = el("button", "audio-upload-btn", panel);
  const validationStatus = el("div", "audio-validation-status", panel);
  const cameraList = el("div", "audio-camera-list", panel);

  body.appendChild(root);
  return {
    root,
    capability,
    modelPath,
    classMapPath,
    lastValidation,
    enabled,
    threshold,
    taxonomy,
    controlsStatus,
    controlsSave,
    modelFile,
    classMapFile,
    validateBtn,
    uploadBtn,
    validationStatus,
    cameraList,
  };
}

// --- pure helper contract --------------------------------------------------
assert(AUDIO_MODEL_ACCEPT.includes(".onnx"), "model accept must be .onnx");
assert(AUDIO_CLASS_MAP_ACCEPT.includes(".csv"), "class-map accept must be .csv");
const view = audioProvisioningView(availablePayload);
assert(view.available === true, "available status must be true");
assert(view.modelPath === availablePayload.config.model_path, "model path must render");
assert(view.classCount === 5, "class count must render");
assert(
  audioValidationMessage({ valid: false, reason: "class_map_model_mismatch" }).includes(
    "class_map_model_mismatch"
  ),
  "failure message must name the reason"
);
const syntheticForm = buildAudioUploadForm({
  modelFile: fakeFile("yamnet.onnx"),
  classMapFile: fakeFile("yamnet_class_map.csv"),
  FormDataImpl: FormData,
});
assert(syntheticForm.get("model") !== null, "model must be a FormData part");
assert(syntheticForm.get("class_map") !== null, "class map must be a FormData part");

// --- panel rendering -------------------------------------------------------
const dom = buildModal();
const modal = new SettingsModal({ modalBackdrop: dom.root, fetchImpl });
await modal.loadAudioSettings();

assert(dom.capability.textContent.includes("Available"), dom.capability.textContent);
assert(dom.capability.textContent.includes("5 classes"), dom.capability.textContent);
assert(
  dom.modelPath.textContent === "models/yamnet-0123456789abcdef.onnx",
  dom.modelPath.textContent
);
assert(
  dom.classMapPath.textContent === "models/yamnet-class-map-fedcba9876543210.csv",
  dom.classMapPath.textContent
);
assert(dom.lastValidation.textContent.includes("Valid"), dom.lastValidation.textContent);
assert(dom.lastValidation.textContent.includes("dog_bark"), dom.lastValidation.textContent);
assert(dom.threshold.value === "0.5", dom.threshold.value);
assert(dom.taxonomy.value.includes("acoustic_anomaly"), dom.taxonomy.value);
assert(dom.enabled.checked === true, "global switch must reflect config");

modal._renderAudioSettings(unavailablePayload);
assert(
  dom.capability.textContent.includes("Unavailable") &&
    dom.capability.textContent.includes("model_format_unsupported"),
  dom.capability.textContent
);

modal._renderAudioSettings(availablePayload);

// --- failed validation names the reason and keeps the active paths ---------
dom.modelFile.files = [fakeFile("yamnet.onnx")];
dom.classMapFile.files = [fakeFile("short.csv")];
const failed = await modal.validateAudioPair();
assert(failed && failed.valid === false, "validation must report invalid");
assert(
  dom.validationStatus.textContent.includes("class_map_model_mismatch"),
  dom.validationStatus.textContent
);
assert(
  dom.modelPath.textContent === availablePayload.config.model_path,
  "a failed validation must not erase the active model path"
);
assert(
  dom.classMapPath.textContent === availablePayload.config.class_map_path,
  "a failed validation must not erase the active class-map path"
);

// --- upload always uses FormData ------------------------------------------
dom.modelFile.files = [fakeFile("yamnet.onnx")];
dom.classMapFile.files = [fakeFile("yamnet_class_map.csv")];
await modal.uploadAudioModel();
assert(uploads.length === 1, "exactly one upload must be issued");
assert(uploads[0] && typeof uploads[0].get === "function", "upload body must be FormData");
assert(uploads[0].get("model") !== null, "model part must be present");
assert(uploads[0].get("class_map") !== null, "class map part must be present");

uploadShouldFail = true;
await modal.uploadAudioModel();
assert(
  dom.validationStatus.textContent.includes("model_format_unsupported"),
  dom.validationStatus.textContent
);
uploadShouldFail = false;

// --- per-camera toggle issues one PATCH -----------------------------------
const checkbox = dom.cameraList.querySelector("input");
assert(checkbox !== null, "camera list must render a toggle");
checkbox.checked = false;
checkbox.dispatch("change");
for (let index = 0; index < 20; index += 1) {
  await new Promise((resolve) => setImmediate(resolve));
}
assert(patches.length === 1, `expected one PATCH, got ${patches.length}`);
const patchBody = JSON.parse(patches[0].options.body);
assert(
  patchBody.audio_classification_enabled === false,
  "toggle must send audio_classification_enabled=false"
);

console.log(
  "PASS: audio provisioning harness rendered available/unavailable status, active paths, " +
    "last validation, controls, a named failed validation, a FormData upload, and one camera PATCH"
);
