// Headless DOM check for the story-correction overlay helpers.
//   node tests/js/story_correction_dom_check.mjs <path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node story_correction_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const {
  CORRECTION_ACTIONS,
  buildFalseCorrectionPayload,
  buildMissedCorrectionPayload,
  correctionForEntry,
  offsetToIso,
  renderCorrectionList,
  renderCorrectionSummary,
} = await import(pathToFileURL(`${jsDir}/utils/story-corrections.js`).href);
const { renderStoryPlaybackInto, storyPlaybackModel } = await import(
  pathToFileURL(`${jsDir}/components/story.js`).href
);

const fail = (message) => {
  console.error(`FAIL: ${message}`);
  process.exit(1);
};

const expectedActions = [
  "enters",
  "exits_vehicle",
  "vehicle_stops",
  "package_placed",
  "pet_squats",
  "approaches",
  "pauses",
  "leaves",
];
if (JSON.stringify(CORRECTION_ACTIONS) !== JSON.stringify(expectedActions)) {
  fail("the JS action vocabulary must match STORY_ACTION_KEYS");
}

const falsePayload = buildFalseCorrectionPayload(
  {
    action: "enters",
    at: "2026-01-01T12:00:01+00:00",
    trackId: "trk-1",
    entity: "person",
    actionIndex: 0,
  },
  { note: "invented", reviewer: "operator" }
);
if (falsePayload.kind !== "false" || falsePayload.action !== "enters") {
  fail("buildFalseCorrectionPayload must carry kind/action");
}
if (
  falsePayload.note !== "invented" ||
  falsePayload.reviewer !== "operator" ||
  falsePayload.action_index !== 0 ||
  falsePayload.track_id !== "trk-1"
) {
  fail("buildFalseCorrectionPayload must carry note/reviewer/index/track");
}

const storedIndexPayload = buildFalseCorrectionPayload({
  action: "leaves",
  at: "2026-01-01T12:00:04+00:00",
  trackId: "trk-1",
  entity: "person",
  actionIndex: 2,
  storedIndex: 1,
});
if (storedIndexPayload.action_index !== 1) {
  fail("buildFalseCorrectionPayload must send the stored index, not the projected one");
}

const playback = storyPlaybackModel(
  {
    timeline: [
      {
        at: "2026-01-01T12:00:04+00:00",
        action: "leaves",
        entity: "person",
        track_id: "trk-1",
        stored_index: 4,
      },
    ],
  },
  { timestamp: "2026-01-01T12:00:00+00:00" }
);
if (playback.actions[0].storedIndex !== 4) {
  fail("the playback model must carry the stored index through projection");
}
if ("synthetic" in playback.actions[0]) {
  fail("the playback model must not expose an unused synthetic flag");
}

const missedPayload = buildMissedCorrectionPayload({
  expectedAction: "approaches",
  at: "2026-01-01T12:00:07+00:00",
  note: "walked up",
  reviewer: "operator",
});
if (missedPayload.kind !== "missed" || missedPayload.expected_action !== "approaches") {
  fail("buildMissedCorrectionPayload must carry the expected action");
}
if (missedPayload.note !== "walked up" || missedPayload.reviewer !== "operator") {
  fail("buildMissedCorrectionPayload must carry note/reviewer");
}

const iso = offsetToIso("2026-01-01T12:00:00+00:00", 7);
if (iso !== "2026-01-01T12:00:07.000Z") fail(`offsetToIso produced ${iso}`);

if (correctionForEntry({ action: "enters" }) !== null) {
  fail("correctionForEntry must be null without an overlay");
}
const overlay = { kind: "false", id: "corr-1", note: "<b>x</b>" };
if (correctionForEntry({ correction: overlay }) !== overlay) {
  fail("correctionForEntry must return the overlay object");
}

const list = documentShim.createElement("ul");
let undone = null;
renderCorrectionList(
  list,
  [
    {
      id: "corr-1",
      event_id: "evt-1",
      camera_id: "cam-1",
      action: "enters",
      kind: "false",
      at: "2026-01-01T12:00:01+00:00",
      note: "<script>alert(1)</script>",
      reviewer: "operator",
    },
  ],
  { onUndo: (id) => (undone = id) }
);
if (list.children.length !== 1) fail("renderCorrectionList must render one item");
const item = list.children[0];
const note = item.children.find((child) => child.classList.contains("story-correction-note"));
if (!note || note.textContent !== "<script>alert(1)</script>") {
  fail("note text must be escaped as text, never injected as HTML");
}
if (note.innerHTML.includes("<script>")) fail("note must not be rendered as markup");
const undo = item.children.find((child) => child.classList.contains("story-correction-undo"));
if (!undo) fail("renderCorrectionList must offer Undo");
undo.dispatch("click");
if (undone !== "corr-1") fail("Undo must report the correction ID");

const summary = documentShim.createElement("div");
renderCorrectionSummary(summary, [
  { camera_id: "cam-1", action: "enters", false_count: 2, missed_count: 1, total: 3 },
]);
const table = summary.children.find((child) =>
  child.classList.contains("story-corrections-summary-table")
);
if (!table) fail("renderCorrectionSummary must render a table");
if (table.children[1].children.length !== 1) fail("summary must render one aggregate row");

const timeline = documentShim.createElement("ol");
const model = {
  actions: [
    {
      time: "12:00:01",
      action: "enters",
      entity: "person",
      zone: "",
      at: "2026-01-01T12:00:01+00:00",
      trackId: "trk-1",
      actionIndex: 0,
      correction: null,
    },
    {
      time: "12:00:07",
      action: "approaches",
      entity: "person",
      zone: "",
      at: "2026-01-01T12:00:07+00:00",
      trackId: "",
      actionIndex: 1,
      correction: { id: "corr-2", kind: "missed", note: "walked up" },
    },
  ],
};
let marked = null;
let undoneStory = null;
renderStoryPlaybackInto(timeline, model, {
  eventId: "evt-1",
  onFalse: (index) => (marked = index),
  onUndo: (id) => (undoneStory = id),
});
if (timeline.children.length !== 2) fail("the playback renderer must keep both rows");
const falseButtons = timeline.querySelectorAll(".player-story-false");
if (falseButtons.length !== 1) fail("only the unmarked row may offer False");
falseButtons[0].dispatch("click");
if (marked !== 0) fail("False must report the row index");
const undoButtons = timeline.querySelectorAll(".player-story-undo");
if (undoButtons.length !== 1) fail("the corrected row must offer Undo");
undoButtons[0].dispatch("click");
if (undoneStory !== "corr-2") fail("Undo must report the correction ID");
const badges = timeline.querySelectorAll(".player-story-correction-badge");
if (badges.length !== 1 || badges[0].textContent !== "Missed") {
  fail("the missed synthetic row needs a Missed badge");
}
if (timeline.children[1].querySelectorAll(".player-story-false").length !== 0) {
  fail("a missed synthetic row must not offer False");
}

console.log("PASS: story corrections build payloads, escape text, and render row controls");
