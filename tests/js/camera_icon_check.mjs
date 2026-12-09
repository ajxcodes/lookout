// Headless checks for the shared emoji input and the camera settings payload
// builder used by the Camera Settings modal and the Admin camera cards.
//   node camera_icon_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node camera_icon_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();

const { normalizeEmoji, escapeAttr, createEmojiInput, emojiInputMarkup, EMOJI_MAX_LENGTH } =
  await import(pathToFileURL(`${jsDir}/utils/emoji.js`).href);
const { buildCameraSettingsPayload } = await import(
  pathToFileURL(`${jsDir}/utils/camera-settings.js`).href
);

const fail = (message) => {
  console.error(`FAIL: ${message}`);
  process.exit(1);
};

if (EMOJI_MAX_LENGTH !== 16) fail("EMOJI_MAX_LENGTH must be 16");
if (normalizeEmoji("  🦉  ") !== "🦉") fail("normalizeEmoji trims");
if (normalizeEmoji(null) !== "" || normalizeEmoji(undefined) !== "") fail("blank normalizes to ''");
if (escapeAttr(`a"b<c>d&e'f`) !== "a&quot;b&lt;c&gt;d&amp;e&#39;f") fail("escapeAttr escaping");

const input = createEmojiInput({
  documentRef: documentShim,
  value: "  🦉 ",
  placeholder: "📷",
  title: "Camera display emoji",
});
if (input.value !== "🦉") fail("createEmojiInput trims the value");
if (!input.classList.contains("input-control") || !input.classList.contains("emoji-input")) {
  fail("createEmojiInput uses the shared classes");
}
if (input.maxLength !== 16) fail("createEmojiInput caps the length");

const markup = emojiInputMarkup({
  value: "🦉",
  placeholder: "📷",
  className: "cam-notif-icon",
});
for (const expected of [
  'class="input-control emoji-input cam-notif-icon"',
  'type="text"',
  'maxlength="16"',
  'value="🦉"',
  'placeholder="📷"',
]) {
  if (!markup.includes(expected)) fail(`emojiInputMarkup missing ${expected}`);
}

const set = buildCameraSettingsPayload({
  name: "  Front Door ",
  icon: "  🦉 ",
  minThreat: "",
  eventTypes: ["motion"],
});
if (set.name !== "Front Door") fail("payload trims name");
if (set.icon !== "🦉") fail("payload normalizes icon");
if (set.notification_min_threat !== null) fail("payload maps blank threat to null");

const cleared = buildCameraSettingsPayload({ icon: "   " });
if (cleared.icon !== "") fail("blank icon must be sent as '' to clear the override");
if (Object.keys(cleared).length !== 1) fail("only the defined icon key is emitted");

const omitted = buildCameraSettingsPayload({ name: "Porch" });
if ("icon" in omitted) fail("omitted icon must stay omitted");

console.log("PASS: shared emoji input + camera settings payload builder");
