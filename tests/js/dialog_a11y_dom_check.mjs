// Headless DOM harness for the shared dialog controller, filter chip
// selection state, and the keyboard-operable scrubber.
// Invoked as:
//   node dialog_a11y_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node dialog_a11y_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim, body } = createDom();
globalThis.document = documentShim;
globalThis.window = globalThis.window || {
  location: { protocol: "http:", host: "localhost" },
  addEventListener() {},
  removeEventListener() {},
};

// The stock shim's document listeners are no-ops; install a registry so the
// dialog controller's document-level keydown lifecycle is observable.
const documentListeners = new Map();
documentShim.addEventListener = (type, fn) => {
  const handlers = documentListeners.get(type) || [];
  handlers.push(fn);
  documentListeners.set(type, handlers);
};
documentShim.removeEventListener = (type, fn) => {
  const handlers = documentListeners.get(type) || [];
  const index = handlers.indexOf(fn);
  if (index >= 0) handlers.splice(index, 1);
  documentListeners.set(type, handlers);
};
const dispatchDocument = (init) => {
  const event = {
    type: "keydown",
    key: "",
    shiftKey: false,
    target: documentShim,
    preventDefault() {},
    stopPropagation() {},
    ...init,
  };
  (documentListeners.get("keydown") || []).slice().forEach((fn) => fn(event));
  return event;
};

// The shim paints nothing, so give real test elements a client rect and let the
// shared focusable filter accept them exactly as it would in a browser.
const patchRects = (el) => {
  el.getClientRects = () => [{}];
  return el;
};

const makeButton = (label) => {
  const el = patchRects(documentShim.createElement("button"));
  el.textContent = label;
  return el;
};

// ---------------------------------------------------------------------------
// TR-1: dialog controller owns visibility, focus, Tab, Escape and restoration
// ---------------------------------------------------------------------------
const { DialogController } = await import(
  pathToFileURL(`${jsDir}/utils/dialog-controller.js`).href
);

const dialog = documentShim.createElement("div");
dialog.className = "modal-backdrop";
dialog.hidden = true;
dialog.setAttribute("inert", "");
dialog.inert = true;
body.appendChild(dialog);

const firstButton = makeButton("First");
const secondButton = makeButton("Second");
const outsideButton = makeButton("Outside trigger");
dialog.appendChild(firstButton);
dialog.appendChild(secondButton);
body.appendChild(outsideButton);

const closeCalls = [];
const controller = new DialogController({
  dialog,
  initialFocus: secondButton,
  onClose: () => closeCalls.push("closed"),
  documentRef: documentShim,
});

assert.equal(dialog.hidden, true, "the fixture dialog must start hidden");
assert.equal(dialog.inert, true, "the fixture dialog must start inert");
assert.equal(documentListeners.get("keydown")?.length || 0, 0);

outsideButton.focus();
controller.open();
assert.equal(controller.isOpen, true, "open() must report an open controller");
assert.equal(dialog.hidden, false, "open() must clear hidden");
assert.equal(dialog.inert, false, "open() must clear inert");
assert.ok(dialog.classList.contains("open"), "open() must add the open class");
assert.equal(documentShim.activeElement, secondButton, "open() must focus initialFocus");
assert.equal(
  documentListeners.get("keydown").length,
  1,
  "open() must attach exactly one keydown listener"
);

secondButton.focus();
dispatchDocument({ key: "Tab", shiftKey: false });
assert.equal(
  documentShim.activeElement,
  firstButton,
  "Tab at the last focusable must wrap to the first"
);

firstButton.focus();
dispatchDocument({ key: "Tab", shiftKey: true });
assert.equal(
  documentShim.activeElement,
  secondButton,
  "Shift+Tab at the first focusable must wrap to the last"
);

const escapedButton = makeButton("Escaped focus");
body.appendChild(escapedButton);
escapedButton.focus();
dispatchDocument({ key: "Tab", shiftKey: false });
assert.ok(
  dialog.contains(documentShim.activeElement),
  "Tab with focus outside the dialog must pull focus back inside"
);

dispatchDocument({ key: "Escape" });
assert.equal(closeCalls.length, 1, "Escape must close the dialog exactly once");
assert.equal(dialog.hidden, true, "close() must set hidden");
assert.equal(dialog.inert, true, "close() must set inert");
assert.equal(dialog.classList.contains("open"), false, "close() must drop the open class");
assert.equal(
  documentShim.activeElement,
  outsideButton,
  "close() must restore focus to the stored trigger"
);
assert.equal(
  documentListeners.get("keydown")?.length || 0,
  0,
  "close() must remove the keydown listener"
);
dispatchDocument({ key: "Escape" });
assert.equal(closeCalls.length, 1, "a second Escape must not close again");

// ---------------------------------------------------------------------------
// TR-2: filter chips expose exactly one pressed state
// ---------------------------------------------------------------------------
const { CategoryFilter } = await import(
  pathToFileURL(`${jsDir}/components/filters.js`).href
);

const filterBar = documentShim.createElement("div");
const filterChanges = [];
const filters = new CategoryFilter({
  container: filterBar,
  onFilterChange: (id) => filterChanges.push(id),
});

const allChip = () =>
  filterBar.querySelectorAll(".filter-chip").find((chip) => chip.dataset.cat === "all");
const chipById = (id) =>
  filterBar.querySelectorAll(".filter-chip").find((chip) => chip.dataset.cat === id);

const chips = filterBar.querySelectorAll(".filter-chip");
assert.equal(chips.length, 17, "the filter bar must render 17 chips");
assert.equal(allChip().getAttribute("aria-pressed"), "true", "All starts pressed");
assert.equal(
  chips.filter((chip) => chip.getAttribute("aria-pressed") === "true").length,
  1,
  "exactly one chip may start pressed"
);
assert.ok(
  chips.every((chip) => chip.getAttribute("aria-pressed") === "false" || chip === allChip()),
  "every non-active chip must report aria-pressed=false"
);

chipById("wildlife").click();
assert.equal(chipById("wildlife").getAttribute("aria-pressed"), "true");
assert.equal(allChip().getAttribute("aria-pressed"), "false");
assert.ok(chipById("wildlife").classList.contains("active"));
assert.deepEqual(filterChanges, ["wildlife"]);

// ---------------------------------------------------------------------------
// TR-3: scrubber is a keyboard slider with the same selection callback
// ---------------------------------------------------------------------------
const { TimelineScrubber } = await import(
  pathToFileURL(`${jsDir}/components/scrubber.js`).href
);

const scrubberEl = documentShim.createElement("div");
const selectedTimes = [];
const scrubber = new TimelineScrubber({
  container: scrubberEl,
  onTimeSelect: (target) => selectedTimes.push(target),
});
scrubber.setEvents([], {});

const track = scrubberEl.querySelector(".scrubber-track-container");
assert.ok(track, "the scrubber must render its track");
assert.equal(track.getAttribute("role"), "slider", "the track must be a slider");
assert.equal(track.tabIndex, 0, "the track must be keyboard focusable");
assert.equal(track.getAttribute("aria-valuemin"), "0");
assert.equal(track.getAttribute("aria-valuemax"), "100");
assert.ok(
  Number.isFinite(Number(track.getAttribute("aria-valuenow"))),
  "aria-valuenow must be numeric"
);
assert.ok(track.getAttribute("aria-valuetext"), "aria-valuetext must be present");

const valueNow = () => Number(track.getAttribute("aria-valuenow"));

track.dispatch("keydown", { key: "ArrowRight" });
const afterRight = valueNow();
assert.ok(afterRight > 0, "ArrowRight must increase aria-valuenow");

track.dispatch("keydown", { key: "ArrowLeft" });
assert.ok(valueNow() < afterRight, "ArrowLeft must decrease aria-valuenow");

track.dispatch("keydown", { key: "Home" });
assert.equal(track.getAttribute("aria-valuenow"), "0", "Home must jump to the start");

track.dispatch("keydown", { key: "End" });
assert.equal(track.getAttribute("aria-valuenow"), "100", "End must jump to the end");

track.dispatch("keydown", { key: "PageUp" });
track.dispatch("keydown", { key: "PageDown" });
assert.equal(selectedTimes.length, 6, "every handled key must select a time");
assert.ok(
  selectedTimes.every((target) => target instanceof Date),
  "onTimeSelect must receive a Date for every handled key"
);
assert.ok(track.getAttribute("aria-valuetext"), "aria-valuetext must stay populated");

// The mouse path shares the same selection code: a midpoint click lands at 50%.
track.getBoundingClientRect = () => ({ left: 0, width: 100, top: 0, height: 24 });
track.dispatch("click", { clientX: 50 });
assert.equal(track.getAttribute("aria-valuenow"), "50", "a midpoint click must select 50%");
assert.equal(selectedTimes.length, 7, "the click path must use the same selection callback");
assert.ok(selectedTimes[6] instanceof Date);

console.log("PASS: dialog accessibility DOM harness");
