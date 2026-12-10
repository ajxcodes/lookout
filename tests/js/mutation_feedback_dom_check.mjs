// Headless DOM harness for the shared mutation feedback surfaces (issue #203).
// Invoked as:
//   node mutation_feedback_dom_check.mjs <absolute-path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node mutation_feedback_dom_check.mjs <js-dir>");
  process.exit(2);
}

function memoryStorage() {
  const map = new Map();
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
    removeItem(key) {
      map.delete(key);
    },
  };
}

const { body, documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost" },
  addEventListener() {},
  removeEventListener() {},
  sessionStorage: memoryStorage(),
  localStorage: memoryStorage(),
};
globalThis.localStorage = globalThis.window.localStorage;
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });

const { ToastCenter } = await import(
  pathToFileURL(`${jsDir}/components/toast.js`).href
);
const { runMutation } = await import(
  pathToFileURL(`${jsDir}/utils/mutation.js`).href
);
const { confirmDestructive } = await import(
  pathToFileURL(`${jsDir}/components/confirm-dialog.js`).href
);
const { EventActions } = await import(
  pathToFileURL(`${jsDir}/components/event-actions.js`).href
);
const { ConnectionState } = await import(
  pathToFileURL(`${jsDir}/utils/connection-state.js`).href
);
const { TimelineList } = await import(
  pathToFileURL(`${jsDir}/components/timeline.js`).href
);
const { LiveGrid } = await import(
  pathToFileURL(`${jsDir}/components/live-grid.js`).href
);

const stack = documentShim.createElement("div");
stack.id = "capture-toast-stack";
stack.className = "capture-toast-stack";
body.appendChild(stack);
const toastCenter = new ToastCenter({ container: stack });

function clearToasts() {
  toastCenter.toasts.slice().forEach((entry) => entry.remove());
}

function jsonResponse(status, payload) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  };
}

// ---------------------------------------------------------------------------
// TR-1: toast kinds, actions and dedupe
// ---------------------------------------------------------------------------
const errorEntry = toastCenter.show({
  kind: "error",
  title: "Save failed",
  message: "boom",
});
assert.ok(errorEntry.element.classList.contains("capture-toast-error"));
assert.equal(errorEntry.element.getAttribute("role"), "alert");
assert.equal(errorEntry.element.dataset.kind, "error");
assert.ok(
  toastCenter.toasts.some((entry) => entry.element === errorEntry.element),
  "error toasts stay until dismissed"
);

const successEntry = toastCenter.show({ kind: "success", title: "Saved" });
assert.ok(successEntry.element.classList.contains("capture-toast-success"));

const progressEntry = toastCenter.show({ kind: "progress", title: "Saving…" });
assert.ok(progressEntry.element.classList.contains("capture-toast-progress"));

let actionCalls = 0;
toastCenter.show({
  title: "Upload failed",
  message: "try again",
  action: {
    label: "Retry",
    onClick: () => {
      actionCalls += 1;
    },
  },
});
const actionBtn = stack.querySelector(".capture-toast-action");
assert.ok(actionBtn, "action button renders");
actionBtn.click();
assert.equal(actionCalls, 1, "action click runs the handler");

toastCenter.show({ key: "load-events", title: "first" });
toastCenter.show({ key: "load-events", title: "second" });
assert.equal(
  toastCenter.toasts.filter((entry) => entry.key === "load-events").length,
  1,
  "two shows with one key leave exactly one toast"
);
clearToasts();

// ---------------------------------------------------------------------------
// TR-2: runner success disables the control and reports success
// ---------------------------------------------------------------------------
let resolveSuccess = null;
const successControl = documentShim.createElement("button");
successControl.disabled = false;
const successPromise = runMutation({
  label: "Save",
  path: "api/settings",
  fetchImpl: () =>
    new Promise((resolve) => {
      resolveSuccess = () => resolve(jsonResponse(200, { saved: true }));
    }),
  toastCenter,
  control: successControl,
  successMessage: "Saved",
});
assert.equal(successControl.disabled, true, "control disabled in flight");
assert.equal(successControl.getAttribute("aria-busy"), "true");
resolveSuccess();
const successResult = await successPromise;
assert.equal(successResult.ok, true);
assert.equal(successResult.data.saved, true);
assert.equal(successControl.disabled, false, "control restored afterwards");
assert.equal(successControl.getAttribute("aria-busy"), null);
assert.ok(
  stack.querySelector(".capture-toast-success"),
  "success toast renders"
);
assert.ok(
  stack.querySelector(".capture-toast-success").textContent.includes("Saved")
);
clearToasts();

// ---------------------------------------------------------------------------
// TR-3: runner failure surfaces the server detail and never throws
// ---------------------------------------------------------------------------
const failureControl = documentShim.createElement("button");
const failureResult = await runMutation({
  label: "Save",
  path: "api/settings",
  fetchImpl: async () => jsonResponse(500, { detail: "Camera 'cam1' not found" }),
  toastCenter,
  control: failureControl,
});
assert.equal(failureResult.ok, false);
assert.equal(failureResult.status, 500);
assert.equal(failureResult.error.message, "Camera 'cam1' not found");
assert.ok(
  stack.querySelector(".capture-toast-error").textContent.includes(
    "Camera 'cam1' not found"
  )
);
assert.equal(failureControl.disabled, false);
clearToasts();

const networkControl = documentShim.createElement("button");
const networkResult = await runMutation({
  label: "Save",
  path: "api/settings",
  fetchImpl: async () => {
    throw new TypeError("network down");
  },
  toastCenter,
  control: networkControl,
});
assert.equal(networkResult.ok, false);
assert.ok(
  stack.querySelector(".capture-toast-error").textContent.includes("network down")
);
assert.equal(networkControl.disabled, false);
clearToasts();

// ---------------------------------------------------------------------------
// TR-4: destructive confirmation cancels, confirms and closes on Escape
// ---------------------------------------------------------------------------
const confirmLayer = documentShim.getElementById("confirm-layer");

const cancelled = confirmDestructive({
  title: "Delete this event?",
  body: "Delete “Front door motion” from Front Porch? This removes the event record.",
  confirmLabel: "Delete event",
  layer: confirmLayer,
});
let dialog = confirmLayer.querySelector(".confirm-dialog");
assert.ok(dialog, "confirmation dialog renders");
assert.equal(dialog.getAttribute("role"), "dialog");
assert.equal(dialog.getAttribute("aria-modal"), "true");
assert.ok(dialog.querySelector(".confirm-body").textContent.includes("Front door motion"));
dialog.querySelector(".confirm-cancel").click();
assert.equal(await cancelled, false);
assert.equal(confirmLayer.hidden, true);
assert.equal(confirmLayer.children.length, 0);

const confirmed = confirmDestructive({
  title: "Delete this event?",
  body: "Delete it?",
  confirmLabel: "Delete event",
  layer: confirmLayer,
});
dialog = confirmLayer.querySelector(".confirm-dialog");
dialog.querySelector(".confirm-confirm").click();
assert.equal(await confirmed, true);
assert.equal(confirmLayer.hidden, true);
assert.equal(confirmLayer.children.length, 0);

const escaped = confirmDestructive({
  title: "Delete this event?",
  body: "Delete it?",
  confirmLabel: "Delete event",
  layer: confirmLayer,
});
dialog = confirmLayer.querySelector(".confirm-dialog");
dialog.dispatch("keydown", { key: "Escape" });
assert.equal(await escaped, false);
assert.equal(confirmLayer.hidden, true);
assert.equal(confirmLayer.children.length, 0);

// ---------------------------------------------------------------------------
// Shared timeline helpers for the action checks below
// ---------------------------------------------------------------------------
const timelineContainer = documentShim.createElement("div");
const timeline = new TimelineList({
  container: timelineContainer,
  onSelectEvent: () => {},
  onDeleteEvent: () => {},
  onToggleBookmark: () => {},
});
timeline.setCameras([{ id: "cam1", name: "Front Porch", enabled: true }]);

function makeEvent(id = "evt-1", summary = "Front door motion") {
  return {
    id,
    camera_id: "cam1",
    timestamp: new Date().toISOString(),
    category: "unknown_visitor",
    threat_level: 0,
    summary,
    metadata: {},
  };
}

// ---------------------------------------------------------------------------
// TR-5: event delete confirms before requesting, defers and undoes
// ---------------------------------------------------------------------------
const requests = [];
let commitTimer = null;
const event = makeEvent();
timeline.setEvents([event]);
const actions = new EventActions({
  timeline,
  toastCenter,
  confirmFn: async () => false,
  fetchImpl: async (url, options) => {
    requests.push({ url, options });
    return jsonResponse(200, { deleted: true });
  },
  setTimeoutRef: (fn) => {
    commitTimer = fn;
    return 1;
  },
  clearTimeoutRef: () => {},
});

assert.equal(await actions.requestDelete(event, { control: null }), false);
assert.equal(requests.length, 0, "cancel sends nothing");
assert.equal(timelineContainer.querySelectorAll(".event-card").length, 1);

actions.confirmFn = async () => true;
assert.equal(await actions.requestDelete(event, { control: null }), true);
assert.equal(timelineContainer.querySelectorAll(".event-card").length, 0);
assert.equal(requests.length, 0, "no request during the undo window");
assert.equal(actions.pendingCount(), 1);
const undoButton = stack.querySelector(".capture-toast-action");
assert.ok(undoButton, "undo toast renders");
assert.equal(undoButton.textContent, "Undo");
assert.equal(await actions.requestDelete(event, { control: null }), false);
assert.equal(actions.pendingCount(), 1, "double delete is ignored");
assert.ok(commitTimer, "commit timer scheduled");

await commitTimer();
assert.equal(actions.pendingCount(), 0);
assert.equal(requests.length, 1, "commit sends exactly one DELETE");
assert.ok(requests[0].url.includes("api/events/evt-1"));
assert.equal(requests[0].options.method, "DELETE");
clearToasts();

// Undo before the timer fires restores the row with zero requests.
const undoEvent = makeEvent("evt-2", "Courier delivered package");
timeline.setEvents([undoEvent]);
const undoRequests = [];
const undoActions = new EventActions({
  timeline,
  toastCenter,
  confirmFn: async () => true,
  fetchImpl: async (url, options) => {
    undoRequests.push({ url, options });
    return jsonResponse(200, { deleted: true });
  },
  setTimeoutRef: () => 1,
  clearTimeoutRef: () => {},
});
await undoActions.requestDelete(undoEvent, { control: null });
assert.equal(undoActions.undo("evt-2"), true);
assert.equal(timelineContainer.querySelectorAll(".event-card").length, 1);
assert.equal(undoRequests.length, 0, "undo sends zero requests");
assert.equal(undoActions.pendingCount(), 0);
clearToasts();

// ---------------------------------------------------------------------------
// TR-6: failed delete commit restores the row with retry
// ---------------------------------------------------------------------------
const failedEvent = makeEvent("evt-3", "Person at gate");
timeline.setEvents([failedEvent]);
const commits = [];
let failedCommitTimer = null;
const failedActions = new EventActions({
  timeline,
  toastCenter,
  confirmFn: async () => true,
  fetchImpl: async () => jsonResponse(500, { detail: "Event 'evt-3' not found" }),
  onCommitted: (evt, ok) => commits.push([evt.id, ok]),
  setTimeoutRef: (fn) => {
    failedCommitTimer = fn;
    return 1;
  },
  clearTimeoutRef: () => {},
});
await failedActions.requestDelete(failedEvent, { control: null });
await failedCommitTimer();
assert.ok(
  timeline.events.some((evt) => evt.id === "evt-3"),
  "failed commit re-inserts the row"
);
assert.deepEqual(commits, [["evt-3", false]]);
const retryToast = stack.querySelector(".capture-toast-error");
assert.ok(retryToast, "failed commit renders an error toast");
assert.ok(retryToast.textContent.includes("Event 'evt-3' not found"));
assert.equal(stack.querySelector(".capture-toast-action").textContent, "Retry");
assert.equal(failedActions.isSuppressed("evt-3"), true);
failedActions.clearSuppressed("evt-3");
assert.equal(failedActions.isSuppressed("evt-3"), false);
clearToasts();

// ---------------------------------------------------------------------------
// TR-7: connection state maps open, error, offline and recovery
// ---------------------------------------------------------------------------
const pill = documentShim.createElement("span");
const pillStates = [];
let retries = 0;
const connection = new ConnectionState({
  pill,
  onRetry: () => {
    retries += 1;
  },
  onStateChange: (state) => pillStates.push(state),
});
assert.equal(pill.textContent, "Reconnecting…");
connection.opened();
assert.equal(pill.dataset.state, "live");
assert.equal(pill.textContent, "Live");
connection.failed();
assert.equal(pill.dataset.state, "reconnecting");
connection.failed();
connection.failed();
assert.equal(pill.dataset.state, "offline");
connection.wentOffline();
assert.equal(pill.dataset.state, "offline");
connection.wentOnline();
assert.equal(pill.dataset.state, "reconnecting");
assert.equal(retries, 1, "wentOnline asks the app to reconnect");
connection.opened();
assert.equal(pill.dataset.state, "live");
assert.equal(connection.consecutiveFailures, 0);
connection.idle();
assert.equal(pill.hidden, true);

// ---------------------------------------------------------------------------
// TR-8: list failures render an error with retry instead of an empty state
// ---------------------------------------------------------------------------
let timelineRetries = 0;
const errorTimeline = new TimelineList({
  container: documentShim.createElement("div"),
  onSelectEvent: () => {},
  onDeleteEvent: () => {},
});
errorTimeline.setOnRetry(() => {
  timelineRetries += 1;
});
errorTimeline.setLoadError("Couldn't load events — Retry.");
const timelineError = errorTimeline.container.querySelector(".timeline-load-error");
assert.ok(timelineError, "timeline load error renders");
assert.ok(timelineError.textContent.includes("Couldn't load events"));
assert.equal(
  errorTimeline.container.querySelectorAll(".timeline-empty-message").length,
  0
);
timelineError.querySelector(".list-error-retry").click();
assert.equal(timelineRetries, 1);
errorTimeline.setLoadError(null);
assert.ok(errorTimeline.container.querySelector(".timeline-empty-message"));

let gridRetries = 0;
const gridContainer = documentShim.createElement("div");
const grid = new LiveGrid({
  container: gridContainer,
  densitySelector: null,
  onFocusCamera: () => {},
});
grid.setOnRetry(() => {
  gridRetries += 1;
});
grid.setLoadError("Couldn't load cameras — Retry.");
grid.setCameras([]);
const gridError = gridContainer.querySelector(".grid-load-error");
assert.ok(gridError, "grid load error renders");
gridError.querySelector(".list-error-retry").click();
assert.equal(gridRetries, 1);
grid.setLoadError(null);
assert.ok(gridContainer.querySelector(".grid-empty-message"));

// ---------------------------------------------------------------------------
// TR-20: bookmark failure is visible and leaves the star unchanged
// ---------------------------------------------------------------------------
const bookmarkEvent = makeEvent("evt-4", "Front door motion");
timeline.setEvents([bookmarkEvent]);
const bookmarkActions = new EventActions({
  timeline,
  toastCenter,
  confirmFn: async () => true,
  fetchImpl: async () => jsonResponse(500, { detail: "Bookmark failed for evt-4" }),
});
const bookmarkControl = documentShim.createElement("button");
const bookmarkFailure = await bookmarkActions.toggleBookmark(bookmarkEvent, {
  control: bookmarkControl,
});
assert.equal(bookmarkFailure.ok, false);
assert.ok(!bookmarkEvent.bookmarked, "failed bookmark leaves the star unchanged");
assert.ok(
  timelineContainer.querySelector(".event-card").innerHTML.includes("☆"),
  "rendered star is still hollow"
);
assert.ok(
  stack.querySelector(".capture-toast-error").textContent.includes(
    "Bookmark failed for evt-4"
  )
);
assert.equal(bookmarkControl.disabled, false);
clearToasts();

const bookmarkEvent2 = makeEvent("evt-5", "Backyard motion");
timeline.setEvents([bookmarkEvent2]);
const successBookmarkActions = new EventActions({
  timeline,
  toastCenter,
  confirmFn: async () => true,
  fetchImpl: async () => jsonResponse(200, { bookmarked: true }),
});
const errorCountBefore = toastCenter.toasts.filter((entry) =>
  entry.element.classList.contains("capture-toast-error")
).length;
const bookmarkSuccess = await successBookmarkActions.toggleBookmark(bookmarkEvent2, {
  control: null,
});
assert.equal(bookmarkSuccess.ok, true);
assert.equal(bookmarkEvent2.bookmarked, true);
assert.ok(timelineContainer.querySelector(".event-card").innerHTML.includes("★"));
assert.equal(
  toastCenter.toasts.filter((entry) =>
    entry.element.classList.contains("capture-toast-error")
  ).length,
  errorCountBefore,
  "a successful bookmark adds no error toast"
);
clearToasts();

// Timeline click handlers forward the event object, not just the id.
const forwarded = [];
const handlerTimeline = new TimelineList({
  container: documentShim.createElement("div"),
  onSelectEvent: () => {},
  onDeleteEvent: (evt, meta) => forwarded.push(["delete", evt, meta]),
  onToggleBookmark: (evt, meta) => forwarded.push(["bookmark", evt, meta]),
});
const handlerEvent = makeEvent("evt-6");
const fakeControl = { disabled: false };
await handlerTimeline._handleDeleteClick(handlerEvent, fakeControl);
await handlerTimeline._handleBookmarkClick(handlerEvent, fakeControl);
assert.equal(forwarded.length, 2);
assert.equal(forwarded[0][0], "delete");
assert.equal(forwarded[0][1], handlerEvent, "delete forwards the event object");
assert.equal(forwarded[0][2].control, fakeControl);
assert.equal(forwarded[1][0], "bookmark");
assert.equal(forwarded[1][1], handlerEvent, "bookmark forwards the event object");

console.log("PASS: mutation feedback DOM harness");
