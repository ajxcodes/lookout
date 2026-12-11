// Headless DOM check for the player story overlay's playback model.
// Exercises the real story.js module against the shared DOM shim:
// origin precedence, offset mapping, index resolution, rendered rows,
// a single aria-current row, and the de-duplicated live status.
//   node tests/js/event_player_story_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node event_player_story_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const {
  renderStoryPlaybackInto,
  storyActionIndexAt,
  storyPlaybackModel,
  syncStoryPlayback,
} = await import(pathToFileURL(`${jsDir}/components/story.js`).href);

const story = {
  summary: "A pet entered, paused 2 times, left.",
  timeline: [
    { at: "2026-01-01T12:00:02+00:00", action: "enters", entity: "Biscuit", zone_id: "porch" },
    { at: "2026-01-01T12:00:06+00:00", action: "pauses", entity: "Biscuit" },
    { at: "2026-01-01T12:00:09+00:00", action: "leaves", entity: "Biscuit" },
  ],
  window: {
    start: "2026-01-01T11:59:50+00:00",
    end: "2026-01-01T12:00:10+00:00",
    duration_seconds: 20,
  },
};

// The real media origin wins over the (broader) story window start.
const withClipStart = storyPlaybackModel(story, {
  timestamp: "2026-01-01T12:00:00+00:00",
  metadata: { clip_started_at: "2026-01-01T12:00:00+00:00" },
});
assert.equal(withClipStart.summary, story.summary);
assert.equal(withClipStart.actions.length, 3);
assert.deepEqual(
  withClipStart.actions.map((action) => action.offsetSeconds),
  [2, 6, 9],
  "clip_started_at must be the media origin and take precedence over window.start"
);
assert.equal(withClipStart.originSeconds, Date.parse("2026-01-01T12:00:00+00:00") / 1000);
assert.equal(withClipStart.durationSeconds, 20);

// Without clip_started_at the story window start anchors the offsets.
const windowStartModel = storyPlaybackModel(story, {});
assert.deepEqual(
  windowStartModel.actions.map((action) => action.offsetSeconds),
  [12, 16, 19],
  "window.start must be the fallback media origin"
);

// Without a window the event timestamp anchors the offsets.
const eventTimeModel = storyPlaybackModel(
  { ...story, window: undefined },
  { timestamp: "2026-01-01T12:00:00+00:00" }
);
assert.deepEqual(
  eventTimeModel.actions.map((action) => action.offsetSeconds),
  [2, 6, 9],
  "eventItem.timestamp must be the next fallback origin"
);

// With no origin at all, rows render but are never highlightable.
const noOriginModel = storyPlaybackModel(
  { summary: "No clock", timeline: [{ action: "enters", entity: "person" }] },
  {}
);
assert.equal(noOriginModel.originSeconds, null);
assert.equal(noOriginModel.actions[0].offsetSeconds, null, "no origin means no offset");

// A row with a missing timestamp is stable at offset 0 when an origin exists.
const missingTimestampModel = storyPlaybackModel(
  {
    summary: "Missing clock",
    timeline: [{ at: "2026-01-01T12:00:04+00:00", action: "enters" }, { action: "pauses" }],
  },
  { metadata: { clip_started_at: "2026-01-01T12:00:00+00:00" } }
);
assert.deepEqual(
  missingTimestampModel.actions.map((action) => action.offsetSeconds),
  [4, 0]
);

// Index resolution: before, at, between, after, and backwards seeks.
assert.equal(storyActionIndexAt(withClipStart, 1), -1, "before the first action is -1");
assert.equal(storyActionIndexAt(withClipStart, 2), 0, "the first action turns on at its offset");
assert.equal(storyActionIndexAt(withClipStart, 4), 0, "between actions keeps the previous one");
assert.equal(storyActionIndexAt(withClipStart, 6), 1, "the second action turns on at its offset");
assert.equal(storyActionIndexAt(withClipStart, 10), 2, "after the final action the final row stays active");
assert.equal(storyActionIndexAt(withClipStart, 7), 1, "seeking backwards recalculates the index");
assert.equal(storyActionIndexAt(withClipStart, Number.NaN), -1, "a non-finite time is never active");
assert.equal(storyActionIndexAt(noOriginModel, 5), -1, "rows without an offset never match");

// Rendering: one row per action, indexed, with time/action/entity/zone text.
const list = documentShim.createElement("ol");
const count = renderStoryPlaybackInto(list, withClipStart);
assert.equal(count, 3);
const rows = list.querySelectorAll(".player-story-row");
assert.equal(rows.length, 3);
rows.forEach((row, index) => {
  assert.equal(row.dataset.storyIndex, String(index), "each row must carry its story index");
});
assert.ok(rows[0].textContent.includes("enters"), "the row must include the action");
assert.ok(rows[0].textContent.includes("Biscuit"), "the row must include the entity");
assert.ok(rows[0].textContent.includes("(porch)"), "the row must include the zone");

// Highlighting: exactly one aria-current step, and the live status de-dupes.
const status = documentShim.createElement("p");
assert.equal(syncStoryPlayback(list, status, withClipStart, 6), 1);
assert.ok(
  rows.filter((row) => row.getAttribute("aria-current") === "step").length === 1,
  "exactly one row carries aria-current=step"
);
assert.equal(rows[1].getAttribute("aria-current"), "step");
assert.ok(rows[1].classList.contains("player-story-row-active"));
assert.equal(rows[0].getAttribute("aria-current"), null);
assert.equal(rows[2].getAttribute("aria-current"), null);
assert.ok(status.textContent.includes("Step 2 of 3"), "the live status names the active step");

// Same index: no repeated announcement. Different index: announce once more.
status.textContent = "sentinel";
assert.equal(syncStoryPlayback(list, status, withClipStart, 6.5), 1);
assert.equal(status.textContent, "sentinel", "the live status must not repeat on every timeupdate");
syncStoryPlayback(list, status, withClipStart, 9);
assert.notEqual(status.textContent, "sentinel", "a changed index must update the live status");

// Backwards seek moves the highlight off the later row.
assert.equal(syncStoryPlayback(list, status, withClipStart, 2), 0);
assert.ok(rows[0].classList.contains("player-story-row-active"));
assert.equal(list.querySelectorAll(".player-story-row-active").length, 1);

// Missing/empty story: no rows, no active row, no status.
const emptyList = documentShim.createElement("ol");
const emptyStatus = documentShim.createElement("p");
const emptyModel = storyPlaybackModel(null, {});
assert.equal(renderStoryPlaybackInto(emptyList, emptyModel), 0);
assert.equal(emptyList.querySelectorAll(".player-story-row").length, 0);
assert.equal(syncStoryPlayback(emptyList, emptyStatus, emptyModel, 5), -1);
assert.equal(emptyList.querySelectorAll(".player-story-row-active").length, 0);
assert.equal(emptyStatus.textContent, "");

console.log("PASS: player story overlay model, rows, highlight, and live status");
