// Headless pure-helper harness for per-camera audio capability UI (#346).
// Invoked as:
//   node tests/js/audio_capability_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node audio_capability_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { buildCameraSettingsPayload } = await import(
  pathToFileURL(`${jsDir}/utils/camera-settings.js`).href
);
const { formatAudioCapability, audioCapabilitySummary } = await import(
  pathToFileURL(`${jsDir}/utils/audio-capability.js`).href
);

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

// Tri-state select strings map to null/true/false for both audio toggles.
for (const [input, expected] of [
  ["", null],
  ["inherit", null],
  ["true", true],
  ["false", false],
  [null, null],
  [true, true],
  [false, false],
]) {
  const payload = buildCameraSettingsPayload({
    recordAudio: input,
    audioClassificationEnabled: input,
  });
  assert(
    payload.record_audio === expected,
    `record_audio ${String(input)} -> ${JSON.stringify(payload.record_audio)}`
  );
  assert(
    payload.audio_classification_enabled === expected,
    `audio_classification_enabled ${String(input)} -> ${JSON.stringify(
      payload.audio_classification_enabled
    )}`
  );
}

// Building a payload never mutates the caller's input object.
const source = Object.freeze({
  recordAudio: "false",
  audioClassificationEnabled: "true",
  name: "Front",
});
const built = buildCameraSettingsPayload(source);
assert(built.record_audio === false, "record_audio should be false");
assert(built.audio_classification_enabled === true, "classification should be true");
assert(source.recordAudio === "false", "source object must stay unchanged");

const noAudio = {
  available: true,
  has_audio: false,
  codec: null,
  sample_rate: null,
  last_checked: "2027-01-01T12:00:00+00:00",
  reason: "no_audio_track",
  source: "clip",
  explanation:
    "No audio track was found in the media (no_audio_track). Ring clips recorded without an audio stream cannot be classified.",
};
const noAudioText = formatAudioCapability(noAudio);
assert(noAudioText.includes("has_audio"), noAudioText);
assert(noAudioText.includes("codec"), noAudioText);
assert(noAudioText.includes("sample_rate"), noAudioText);
assert(noAudioText.includes("last_checked"), noAudioText);
assert(noAudioText.includes("2027-01-01T12:00:00+00:00"), noAudioText);
assert(noAudioText.includes("no_audio_track"), noAudioText);
assert(noAudioText.toLowerCase().includes("audio track"), noAudioText);
assert(audioCapabilitySummary(noAudio) === noAudioText, "summary must share formatter");

const withAudio = {
  available: true,
  has_audio: true,
  codec: "aac",
  sample_rate: 48000,
  last_checked: "2027-01-01T12:05:00+00:00",
  reason: null,
  source: "clip",
  explanation: null,
};
const withAudioText = formatAudioCapability(withAudio);
assert(withAudioText.includes("has_audio: true"), withAudioText);
assert(withAudioText.includes("aac"), withAudioText);
assert(withAudioText.includes("48000"), withAudioText);
assert(withAudioText.includes("last_checked"), withAudioText);

const unavailableText = formatAudioCapability(null);
assert(unavailableText.includes("unavailable"), unavailableText);

console.log(
  "PASS: audio capability formatter and tri-state camera audio payload mapping"
);
