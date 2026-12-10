// Headless harness for AI-mode inline save feedback (issue #208).
// Drives the real SettingsModal change handler with a failing and a succeeding
// fetch, proving the select reverts/keeps its value and the inline status takes
// the right tone.
//   node settings_ai_feedback_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node settings_ai_feedback_dom_check.mjs <js-dir>");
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

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);

function build(fetchImpl, { onAiModeChanged = null, toastCenter = null } = {}) {
  const modal = new El("div");
  modal.id = "settings-modal";

  const aiSelect = new El("select");
  aiSelect.id = "setting-ai-mode";
  aiSelect.value = "auto";
  modal.appendChild(aiSelect);

  const feedback = new El("div");
  feedback.id = "ai-mode-feedback";
  feedback.hidden = true;
  modal.appendChild(feedback);

  body.appendChild(modal);
  return new SettingsModal({
    modalBackdrop: modal,
    fetchImpl,
    onAiModeChanged,
    toastCenter,
  });
}

const failingFetch = async () => ({
  ok: false,
  status: 500,
  json: async () => ({ detail: "simulated failure" }),
});
const succeedingFetch = async () => ({
  ok: true,
  status: 200,
  json: async () => ({}),
});

// --- failure reverts the select and reports inline ------------------------
const failureToasts = [];
const failureModal = build(failingFetch, {
  toastCenter: {
    show(entry) {
      failureToasts.push(entry.kind);
      return { remove() {} };
    },
  },
});
const failureHandler = failureModal.aiSelect.listeners.change[0];
failureModal.aiSelect.value = "local_only";
failureModal._aiMode = "auto";
await failureHandler({ target: failureModal.aiSelect });
const failure = {
  value: failureModal.aiSelect.value,
  feedbackText: failureModal.aiFeedback.textContent,
  feedbackHidden: Boolean(failureModal.aiFeedback.hidden),
  isError: failureModal.aiFeedback.classList.contains("is-error"),
  isSuccess: failureModal.aiFeedback.classList.contains("is-success"),
  toasts: failureToasts,
};

// --- success keeps the value and reports inline ---------------------------
const successToasts = [];
let aiModeChanges = 0;
const successModal = build(succeedingFetch, {
  onAiModeChanged() {
    aiModeChanges += 1;
  },
  toastCenter: {
    show(entry) {
      successToasts.push(entry.kind);
      return { remove() {} };
    },
  },
});
const successHandler = successModal.aiSelect.listeners.change[0];
successModal.aiSelect.value = "local_only";
successModal._aiMode = "auto";
await successHandler({ target: successModal.aiSelect });
const success = {
  value: successModal.aiSelect.value,
  storedMode: successModal._aiMode,
  feedbackText: successModal.aiFeedback.textContent,
  feedbackHidden: Boolean(successModal.aiFeedback.hidden),
  isSuccess: successModal.aiFeedback.classList.contains("is-success"),
  isError: successModal.aiFeedback.classList.contains("is-error"),
  onAiModeChangedCalls: aiModeChanges,
  toasts: successToasts,
};

console.log("DOM_RESULT=" + JSON.stringify({ failure, success }));
