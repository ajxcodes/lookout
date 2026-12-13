// Headless harness for the match-explanation renderer (#294).
// Invoked as:
//   node match_explanation_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node match_explanation_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const { matchExplanationState, renderMatchExplanation } = await import(
  pathToFileURL(`${jsDir}/utils/match-explanation.js`).href
);

const resolveUrlFn = (value) => value;

const matched = {
  match_explanation: {
    version: 1,
    status: "matched",
    min_confidence: 0.6,
    ambiguity_margin: 0.1,
    photo_threshold: 0.85,
    boxes: [
      {
        box_index: 0,
        label: "dog",
        entity_type: "pet",
        status: "matched",
        reason: null,
        reason_label: null,
        entity_id: "pet-mochi",
        entity_name: "Mochi",
        score: 0.9123,
        source: "reference_photo",
        source_label: "pet photo",
        threshold: 0.85,
        threshold_met: true,
        margin_met: true,
        reference: "/media/entities/pet-mochi/ref.png",
        catalog_url: "api/entities/pet-mochi",
        candidates: [
          {
            entity_id: "pet-mochi",
            name: "Mochi",
            score: 0.9123,
            source: "reference_photo",
            source_label: "pet photo",
            threshold: 0.85,
            gate_met: true,
            accepted: true,
          },
          {
            entity_id: "pet-rex",
            name: "Rex",
            score: 0.8012,
            source: "reference_photo",
            source_label: "pet photo",
            threshold: 0.85,
            gate_met: false,
            accepted: false,
          },
        ],
      },
    ],
  },
};

assert.equal(matchExplanationState(matched), "matched");
const corrected = [];
const opened = [];
const container = documentShim.createElement("div");
assert.equal(
  renderMatchExplanation(container, matched, {
    resolveUrlFn,
    correctionIndexFor: (entityName) => (entityName === "Mochi" ? 2 : null),
    onCorrectMatch: (index) => corrected.push(index),
    onOpenCatalog: (entityId) => opened.push(entityId),
  }),
  "matched"
);

const images = container.querySelectorAll("img");
assert.equal(images.length, 1, "a confident match renders exactly one thumbnail");
assert.equal(images[0].className, "match-explanation-photo");
assert.equal(images[0].src, "/media/entities/pet-mochi/ref.png");
assert.ok(images[0].alt.includes("Mochi"), "the thumbnail has a descriptive alt");

const text = container.textContent;
assert.ok(text.includes("0.912"), "the score is rendered");
assert.ok(text.includes("pet photo"), "the source label is rendered");
assert.ok(text.includes("0.850"), "the threshold is rendered");
assert.ok(text.includes("0.100"), "the ambiguity margin is rendered");
assert.ok(text.includes("Runner-up: Rex"), "the runner-up is rendered");

const anchor = container.querySelector("a");
assert.ok(anchor, "the catalog link is rendered");
assert.equal(anchor.getAttribute("aria-label"), "Open Mochi in the entity catalog");
assert.equal(anchor.href, "?open=settings&section=entity-catalog&entity=pet-mochi");
anchor.click();
assert.deepEqual(opened, ["pet-mochi"], "the catalog callback receives the entity id");

const button = container.querySelector("button");
assert.ok(button, "the correct-this-match button is rendered");
assert.equal(button.type, "button");
assert.equal(button.textContent, "Correct this match");
assert.ok(button.getAttribute("aria-label").includes("Mochi"));
button.click();
assert.deepEqual(corrected, [2], "the correction callback receives the action index");

// --- An unknown detection names the reason and never renders an image -------
const unknown = {
  match_explanation: {
    version: 1,
    status: "unknown",
    min_confidence: 0.6,
    ambiguity_margin: 0.1,
    photo_threshold: 0.85,
    boxes: [
      {
        box_index: 0,
        label: "dog",
        entity_type: "pet",
        status: "unknown",
        reason: "below_threshold",
        reason_label: "Below the confidence threshold",
        entity_id: null,
        entity_name: null,
        score: 0.4,
        source: "reference_photo",
        source_label: "pet photo",
        threshold: 0.85,
        threshold_met: false,
        margin_met: true,
        reference: null,
        candidates: [
          {
            entity_id: "pet-mochi",
            name: "Mochi",
            score: 0.4,
            source: "reference_photo",
            source_label: "pet photo",
            threshold: 0.85,
            gate_met: false,
            accepted: false,
          },
        ],
      },
    ],
  },
};
assert.equal(matchExplanationState(unknown), "unknown");
const unknownContainer = documentShim.createElement("div");
assert.equal(renderMatchExplanation(unknownContainer, unknown, { resolveUrlFn }), "unknown");
assert.equal(unknownContainer.querySelectorAll("img").length, 0, "unknown must never render an img");
assert.equal(unknownContainer.querySelector("img"), null);
assert.ok(
  unknownContainer.textContent.includes("Below the confidence threshold"),
  "the named rejection reason is rendered"
);
assert.ok(unknownContainer.textContent.includes("Mochi"), "the candidate name is rendered");
assert.ok(unknownContainer.textContent.includes("0.400"), "the candidate score is rendered");
assert.ok(unknownContainer.querySelector(".match-explanation-rejected"), "the box is marked rejected");

// --- A legacy/absent payload hides the region ------------------------------
const absent = documentShim.createElement("div");
assert.equal(renderMatchExplanation(absent, { id: "evt-1" }, { resolveUrlFn }), "absent");
assert.equal(absent.hidden, true, "an absent explanation is hidden");
assert.equal(absent.children.length, 0, "an absent explanation renders nothing");

const notApplicable = documentShim.createElement("div");
assert.equal(
  renderMatchExplanation(
    notApplicable,
    { match_explanation: { version: 1, status: "not_applicable", boxes: [] } },
    { resolveUrlFn }
  ),
  "not_applicable"
);
assert.equal(notApplicable.hidden, true);

console.log("PASS: match explanation DOM harness");
