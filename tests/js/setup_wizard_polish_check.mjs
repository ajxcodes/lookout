// Headless polish harness for the Setup Wizard (#207).
// Exercises the real ES modules with the shared DOM shim: provider-driven
// fields, camera validation, face-upload failures, hardened camera rows and
// the credentials panel loading placeholder.
// Invoked as:
//   node setup_wizard_polish_check.mjs <absolute-path-to-static/js> <scenario>
// where <scenario> is providers | camera | face | camera-rows | loading.

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
const scenario = process.argv[3];
if (!jsDir || !scenario) {
  console.error(
    "usage: node setup_wizard_polish_check.mjs <js-dir> <providers|camera|face|camera-rows|loading>"
  );
  process.exit(2);
}

const { body, documentShim } = createDom();
documentShim.querySelector = (sel) => body.querySelector(sel);
documentShim.querySelectorAll = (sel) => body.querySelectorAll(sel);

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", pathname: "/setup", search: "", href: "" },
  sessionStorage: makeStorage(),
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

function makeStorage() {
  const map = new Map();
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => {
      map.set(key, String(value));
    },
    removeItem: (key) => {
      map.delete(key);
    },
  };
}

function append(tag, { id, className, parent } = {}) {
  const el = documentShim.createElement(tag);
  if (id) el.id = id;
  if (className) el.className = className;
  (parent || body).appendChild(el);
  return el;
}

function jsonResponse(payload, ok = true, status = ok ? 200 : 500) {
  const response = {
    ok,
    status,
    json: async () => payload,
    clone() {
      return response;
    },
  };
  return response;
}

function assert(condition, message) {
  if (!condition) {
    console.error(`POLISH CHECK FAILED (${scenario}): ${message}`);
    process.exit(1);
  }
}

const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);

if (scenario === "providers") {
  // Step 1 controls, attached so getElementById resolves them.
  append("select", { id: "ai-provider" });
  for (const option of ["ollama", "gemini", "opencode", "local_edge"]) {
    const opt = append("option", { parent: documentShim.getElementById("ai-provider") });
    opt.value = option;
  }
  append("p", { id: "ai-provider-note" });
  append("div", { id: "host-group", className: "form-group" });
  append("label", { id: "ai-host-label" });
  append("input", { id: "ai-host" });
  append("div", { id: "key-group", className: "form-group" });
  append("label", { id: "ai-key-label" });
  append("input", { id: "ai-key" });
  append("p", { id: "ai-key-status" });
  append("div", { id: "model-group", className: "form-group" });
  append("label", { id: "ai-model-label" });
  append("input", { id: "ai-model" });

  globalThis.fetch = async () => jsonResponse({});

  const wizard = new SetupWizard({ storage: makeStorage(), navigate: () => {} });
  // Simulate a stored Gemini secret so the cloud key is already configured.
  wizard.secretStatus = { "gemini.api_key": true };

  const snapshot = () => ({
    hostHidden: wizard.hostGroup.hidden === true,
    keyHidden: wizard.keyGroup.hidden === true,
    modelHidden: wizard.modelGroup.hidden === true,
    hostLabel: wizard.aiHostLabel.textContent,
    keyLabel: wizard.aiKeyLabel.textContent,
    modelLabel: wizard.aiModelLabel.textContent,
    hostRequired: wizard.aiHostInput.getAttribute("aria-required"),
    keyRequired: wizard.aiKeyInput.getAttribute("aria-required"),
    modelRequired: wizard.aiModelInput.getAttribute("aria-required"),
    note: wizard.aiProviderNote.textContent,
  });

  const states = {};
  for (const provider of ["ollama", "gemini", "opencode", "local_edge"]) {
    wizard.aiProviderSelect.value = provider;
    wizard.aiProviderSelect.dispatch("change");
    states[provider] = snapshot();
  }

  // A typed Gemini key survives a round trip through another provider.
  wizard.aiProviderSelect.value = "gemini";
  wizard.aiProviderSelect.dispatch("change");
  wizard.aiKeyInput.value = "DRAFT-GEMINI-KEY-207";
  wizard.aiKeyInput.dispatch("input");
  wizard.aiProviderSelect.value = "ollama";
  wizard.aiProviderSelect.dispatch("change");
  wizard.aiProviderSelect.value = "gemini";
  wizard.aiProviderSelect.dispatch("change");
  const retainedKey = wizard.aiKeyInput.value;
  // The retained draft must also reach the finalize payload: the progress
  // save that runs on every provider change must not erase it.
  const finalizeKey = wizard.buildFinalizePayload()?.gemini?.api_key;

  assert(states.ollama.hostHidden === false, "ollama must show the host field");
  assert(states.ollama.keyHidden === true, "ollama must hide the API key field");
  assert(states.ollama.modelHidden === false, "ollama must show the model field");
  assert(states.ollama.hostRequired === "true", "ollama host must be aria-required");
  assert(states.gemini.hostHidden === true, "gemini must hide the host field");
  assert(states.gemini.keyHidden === false, "gemini must show the key field");
  assert(states.gemini.modelHidden === false, "gemini must show the model field");
  assert(states.opencode.hostHidden === true, "opencode must hide the host field");
  assert(states.opencode.keyHidden === false, "opencode must show the key field");
  assert(states.local_edge.hostHidden === true, "local_edge must hide the host field");
  assert(states.local_edge.keyHidden === true, "local_edge must hide the key field");
  assert(states.local_edge.modelHidden === true, "local_edge must hide the model field");
  assert(
    states.gemini.modelRequired === "true",
    "the visible model field must be aria-required"
  );
  assert(
    states.gemini.keyRequired === null,
    "a cloud key with a stored secret must not be aria-required"
  );
  for (const provider of ["ollama", "gemini", "opencode", "local_edge"]) {
    assert(states[provider].note.trim().length > 0, `${provider} has no provider note`);
  }
  assert(retainedKey === "DRAFT-GEMINI-KEY-207", `typed key was lost: ${retainedKey}`);
  assert(
    finalizeKey === "DRAFT-GEMINI-KEY-207",
    `finalize payload dropped the typed key: ${finalizeKey}`
  );

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({ states, retainedKey, finalizeKey, keyConfigured: true })
  );
} else if (scenario === "camera") {
  append("input", { id: "cam-id" });
  append("input", { id: "cam-name" });
  append("input", { id: "cam-url" });
  append("input", { id: "cam-location" });
  append("select", { id: "cam-type" });
  append("p", { id: "cam-id-error" });
  append("p", { id: "cam-url-error" });
  append("div", { id: "cameras-list" });

  globalThis.fetch = async () => jsonResponse({});

  const wizard = new SetupWizard({ storage: makeStorage(), navigate: () => {} });
  wizard.configData.cameras = [];

  const errorState = () => ({
    count: wizard.configData.cameras.length,
    idError: wizard.camIdError.textContent,
    idHidden: wizard.camIdError.hidden,
    idInvalid: wizard.camIdInput.getAttribute("aria-invalid"),
    urlError: wizard.camUrlError.textContent,
    urlHidden: wizard.camUrlError.hidden,
    urlInvalid: wizard.camUrlInput.getAttribute("aria-invalid"),
  });

  // 1. Empty submit.
  wizard.addCameraFromForm();
  const empty = errorState();

  // 2. Invalid scheme.
  wizard.camIdInput.value = "porch";
  wizard.camUrlInput.value = "not-a-url";
  wizard.addCameraFromForm();
  const badScheme = errorState();

  // 3. Duplicate id.
  wizard.configData.cameras = [
    { id: "porch", name: "Porch", stream_url: "rtsp://camera/porch", camera_type: "generic" },
  ];
  wizard.camIdInput.value = "porch";
  wizard.camUrlInput.value = "rtsp://camera/other";
  wizard.addCameraFromForm();
  const duplicate = errorState();
  wizard.configData.cameras = [];

  // 4. Valid draft adds exactly one row.
  wizard.camIdInput.value = "front-door";
  wizard.camNameInput.value = "Front Door";
  wizard.camUrlInput.value = "rtsps://camera/front";
  wizard.addCameraFromForm();
  const valid = {
    count: wizard.configData.cameras.length,
    id: wizard.configData.cameras[0].id,
    rows: wizard.cameraListEl.children.length,
    idErrorHidden: wizard.camIdError.hidden,
    urlErrorHidden: wizard.camUrlError.hidden,
  };

  assert(empty.count === 0, "an empty camera draft added a row");
  assert(empty.idError.length > 0 && empty.idInvalid === "true", "empty id was not reported");
  assert(badScheme.count === 0, "an invalid scheme added a row");
  assert(
    badScheme.urlError.toLowerCase().includes("rtsp"),
    `scheme error does not name an allowed scheme: ${badScheme.urlError}`
  );
  assert(duplicate.count === 1, "a duplicate id changed the camera list");
  assert(
    duplicate.idError.toLowerCase().includes("already"),
    `duplicate error missing: ${duplicate.idError}`
  );
  assert(valid.count === 1 && valid.rows === 1, "a valid draft did not add exactly one row");

  console.log("DOM_RESULT=" + JSON.stringify({ empty, badScheme, duplicate, valid }));
} else if (scenario === "face") {
  append("input", { id: "resident-name" });
  append("p", { id: "resident-name-error" });
  append("input", { id: "resident-id" });
  append("input", { id: "setup-face-file" });
  append("p", { id: "face-upload-status" });

  let uploadRequests = 0;
  let uploadMode = "server-error";
  globalThis.fetch = async (url) => {
    if (String(url).endsWith("/api/setup/upload-face")) {
      uploadRequests += 1;
      if (uploadMode === "server-error") {
        return jsonResponse({ detail: "Unsupported image payload" }, false, 500);
      }
      return jsonResponse({ status: "uploaded" });
    }
    return jsonResponse({});
  };

  const wizard = new SetupWizard({ storage: makeStorage(), navigate: () => {} });
  wizard.residentNameInput.value = "Alice";
  wizard.residentIdInput.value = "alice";

  const state = () => ({
    statusClass: wizard.faceUploadStatus.className,
    statusText: wizard.faceUploadStatus.textContent,
    fileValue: wizard.faceFileInput.value,
    uploadRequests,
  });

  wizard.faceFileInput.value = "stale.txt";
  await wizard.uploadFace({ name: "notes.txt", type: "text/plain", size: 12 });
  const wrongType = state();

  wizard.faceFileInput.value = "stale.jpg";
  await wizard.uploadFace({
    name: "huge.jpg",
    type: "image/jpeg",
    size: 6 * 1024 * 1024,
  });
  const oversize = state();

  wizard.faceFileInput.value = "stale.jpg";
  await wizard.uploadFace({ name: "face.jpg", type: "image/jpeg", size: 4096 });
  const serverError = state();

  uploadMode = "ok";
  wizard.faceFileInput.value = "stale.jpg";
  await wizard.uploadFace({ name: "face.jpg", type: "image/jpeg", size: 4096 });
  const success = state();

  assert(wrongType.statusClass.includes("is-error"), "a text upload is not styled as an error");
  assert(
    /jpeg|png|webp/i.test(wrongType.statusText),
    `wrong-type message must name the accepted formats: ${wrongType.statusText}`
  );
  assert(wrongType.uploadRequests === 0, "a text upload still issued a request");
  assert(oversize.statusClass.includes("is-error"), "an oversize upload is not an error");
  assert(/5 MB/i.test(oversize.statusText), `oversize message missing: ${oversize.statusText}`);
  assert(oversize.uploadRequests === 0, "an oversize upload still issued a request");
  assert(serverError.statusClass.includes("is-error"), "a 500 is not styled as an error");
  assert(
    serverError.statusText.includes("Unsupported image payload"),
    `server detail missing: ${serverError.statusText}`
  );
  assert(wrongType.fileValue === "", "the file input was not reset after a type failure");
  assert(oversize.fileValue === "", "the file input was not reset after a size failure");
  assert(serverError.fileValue === "", "the file input was not reset after an HTTP failure");
  assert(success.statusClass.includes("is-success"), "a successful upload is not styled");
  assert(success.statusText.startsWith("Uploaded"), `success text missing: ${success.statusText}`);

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({ wrongType, oversize, serverError, success })
  );
} else if (scenario === "camera-rows") {
  append("div", { id: "cameras-list" });
  globalThis.fetch = async () => jsonResponse({});

  const wizard = new SetupWizard({ storage: makeStorage(), navigate: () => {} });
  const payload = '<img src=x onerror="alert(1)">';
  wizard.configData.cameras = [
    { id: "evil-cam", name: payload, stream_url: "rtsp://camera/evil", camera_type: "generic" },
  ];
  wizard.renderCameraList();

  const row = wizard.cameraListEl.children[0];
  const nameEl = row.children[0];
  const urlEl = row.children[1];
  const removeBtn = row.children[2];
  const result = {
    rowHtml: row.innerHTML,
    nameClass: nameEl.className,
    nameText: nameEl.textContent,
    urlClass: urlEl.className,
    urlText: urlEl.textContent,
    removeLabel: removeBtn.getAttribute("aria-label"),
  };

  assert(!result.rowHtml.includes("<img"), "a camera name reached innerHTML");
  assert(
    result.nameText.includes(payload),
    "the camera name was not rendered as literal text"
  );
  assert(result.nameClass === "setup-camera-name", "camera name span class changed");
  assert(result.urlClass === "setup-camera-url", "camera url span class changed");
  assert(
    result.removeLabel === `Remove ${payload} camera`,
    `remove aria-label missing: ${result.removeLabel}`
  );

  console.log("DOM_RESULT=" + JSON.stringify(result));
} else if (scenario === "loading") {
  const container = append("div", { id: "sidecar-providers-list" });

  let releaseProviders;
  const providersPromise = new Promise((resolve) => {
    releaseProviders = resolve;
  });
  let providerStatusRequests = 0;
  globalThis.fetch = async (url) => {
    if (String(url).endsWith("/api/providers")) return providersPromise;
    if (/\/api\/auth\/[^/]+\/status$/.test(String(url))) {
      providerStatusRequests += 1;
      return jsonResponse({ status: "authenticated" });
    }
    return jsonResponse({});
  };

  const { ProviderAuthPanel } = await import(
    pathToFileURL(`${jsDir}/components/provider-auth-card.js`).href
  );
  const panel = new ProviderAuthPanel({ container, adoptMode: "callback" });

  const pending = panel.refresh();
  const before = {
    ariaBusy: container.getAttribute("aria-busy"),
    skeletons: container.querySelectorAll(".provider-auth-card-skeleton").length,
    text: container.textContent,
  };

  releaseProviders(
    jsonResponse({
      providers: [
        { id: "wyze", display_name: "Wyze Cam Bridge" },
        { id: "ring", display_name: "Ring Video Doorbell" },
      ],
    })
  );
  await pending;

  const after = {
    ariaBusy: container.getAttribute("aria-busy"),
    cards: container.querySelectorAll(".provider-auth-card").length,
    skeletons: container.querySelectorAll(".provider-auth-card-skeleton").length,
    hasWyze: Boolean(container.querySelector("#card-provider-wyze")),
    hasRing: Boolean(container.querySelector("#card-provider-ring")),
    providerStatusRequests,
  };

  assert(before.ariaBusy === "true", "the panel did not announce aria-busy before resolution");
  assert(before.skeletons === 2, `expected 2 skeleton cards, got ${before.skeletons}`);
  assert(before.text.includes("Loading providers"), `busy text missing: ${before.text}`);
  assert(after.ariaBusy === "false", "the panel kept aria-busy after resolution");
  assert(after.cards === 2, `expected 2 provider cards, got ${after.cards}`);
  assert(after.skeletons === 0, "skeleton cards survived resolution");
  assert(after.hasWyze && after.hasRing, "provider cards did not render");

  console.log("DOM_RESULT=" + JSON.stringify({ before, after }));
} else {
  console.error(`unknown scenario: ${scenario}`);
  process.exit(2);
}
