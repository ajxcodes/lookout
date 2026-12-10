// Headless DOM check for the Pass 2 story renderer.
//   node tests/js/pass2_story_dom_check.mjs <path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node pass2_story_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const { renderStoryInto, storyFromEvent, storyTimelineRows } = await import(
  pathToFileURL(`${jsDir}/components/story.js`).href
);

const fail = (message) => {
  console.error(`FAIL: ${message}`);
  process.exit(1);
};

const story = {
  summary: "A person entered and approached.",
  timeline: [
    { at: "2026-01-01T12:00:00+00:00", action: "enters", entity: "person", zone_id: "porch" },
    { at: "2026-01-01T12:00:05+00:00", action: "approaches", entity: "person", zone_id: null },
  ],
};

if (storyFromEvent({ story }) !== story) fail("storyFromEvent must read eventItem.story");
if (storyFromEvent({ metadata: { story } }) !== story) {
  fail("storyFromEvent must fall back to metadata.story");
}
if (storyFromEvent({}) !== null) fail("storyFromEvent must be null without a story");

const rows = storyTimelineRows(story);
if (rows.length !== 2) fail("storyTimelineRows must map timeline entries");
if (rows[0].action !== "enters" || rows[0].entity !== "person" || rows[0].zone !== "porch") {
  fail("storyTimelineRows must expose time/action/entity/zone");
}

const container = documentShim.createElement("div");
renderStoryInto(container, story);
if (container.hidden) fail("a story must clear the hidden attribute");
if (!container.classList.contains("ai-story-block")) fail("container needs ai-story-block");
const summary = container.children.find((child) => child.classList.contains("ai-story-summary"));
if (!summary || summary.textContent !== story.summary) fail("summary must render");
const list = container.children.find((child) => child.classList.contains("ai-story-timeline"));
if (!list || list.children.length !== 2) fail("timeline rows must render");
if (!list.children[0].classList.contains("ai-story-row")) {
  fail("timeline rows need the ai-story-row class");
}

renderStoryInto(container, null);
if (!container.hidden) fail("no story must hide the block");
if (container.children.length !== 0) fail("no story must clear rendered rows");

console.log("PASS: story renderer shows a timeline and hides itself with no story");
