// Headless harness for matched-reference rendering.
// Invoked as:
//   node matched_reference_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node matched_reference_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const {
  matchedReferenceState,
  normalizeMatchedReferences,
  renderMatchedReferences,
} = await import(pathToFileURL(`${jsDir}/utils/matched-reference.js`).href);

const resolveUrlFn = (value) => value;

// --- A confident match renders exactly one thumbnail -----------------------
const known = {
  matched_references: [
    {
      name: "Mochi",
      entity_type: "pet",
      entity_id: "pet-mochi",
      photo: "/media/entities/pet-mochi/ref.png",
    },
  ],
};
assert.equal(matchedReferenceState(known), "matched");
assert.deepEqual(normalizeMatchedReferences(known), [
  {
    name: "Mochi",
    entityType: "pet",
    entityId: "pet-mochi",
    photo: "/media/entities/pet-mochi/ref.png",
  },
]);

const knownContainer = documentShim.createElement("div");
assert.equal(renderMatchedReferences(knownContainer, known, { resolveUrlFn }), "matched");
const figures = knownContainer.querySelectorAll(".matched-reference");
assert.equal(figures.length, 1, "one matched reference renders one figure");
const images = knownContainer.querySelectorAll("img");
assert.equal(images.length, 1, "a confident match renders exactly one image");
assert.equal(images[0].className, "matched-reference-photo");
assert.equal(images[0].src, "/media/entities/pet-mochi/ref.png");
assert.ok(figures[0].textContent.includes("Mochi"), "the caption names the match");

// --- A matched entity without a reference photo renders text, never an img --
const noPhoto = {
  matched_references: [{ name: "Rex", entity_type: "pet", entity_id: "pet-rex", photo: null }],
};
const noPhotoContainer = documentShim.createElement("div");
assert.equal(renderMatchedReferences(noPhotoContainer, noPhoto, { resolveUrlFn }), "matched");
assert.equal(noPhotoContainer.querySelectorAll("img").length, 0, "no-photo must never render an img");
assert.ok(
  noPhotoContainer.textContent.includes("No reference photo"),
  "no-photo must render an explicit label"
);
assert.equal(
  noPhotoContainer.querySelector("img"),
  null,
  "no-photo must not create any img element"
);

// --- An absent key is the unknown state, with zero images ------------------
const unknownContainer = documentShim.createElement("div");
assert.equal(
  renderMatchedReferences(unknownContainer, { id: "evt-1", matched_entities: ["Stranger"] }, { resolveUrlFn }),
  "unknown"
);
assert.equal(unknownContainer.querySelectorAll("img").length, 0, "unknown must never render an img");
assert.equal(unknownContainer.querySelector("img"), null, "unknown must not create any img element");
assert.ok(
  unknownContainer.textContent.includes("Unknown / no reference"),
  "unknown must render the explicit unknown label"
);

// --- A computed empty list is also an explicit no-reference state ----------
const emptyContainer = documentShim.createElement("div");
assert.equal(
  renderMatchedReferences(emptyContainer, { matched_references: [] }, { resolveUrlFn }),
  "none"
);
assert.equal(emptyContainer.querySelector("img"), null, "an empty list must never create an img");
assert.ok(emptyContainer.textContent.includes("Unknown / no reference"));

console.log("PASS: matched reference DOM harness");
