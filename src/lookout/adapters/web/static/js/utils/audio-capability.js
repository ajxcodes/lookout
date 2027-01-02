/**
 * Formatting helpers for per-camera audio capability diagnostics.
 *
 * Capability data is rendered honestly: a missing/failed probe is never shown
 * as healthy audio, and the reason/explanation from the probe is preserved.
 */

export function formatAudioCapability(capability) {
  if (!capability || typeof capability !== "object") {
    return "Audio capability unavailable";
  }
  const parts = [];
  if (capability.available === false) parts.push("Audio capability unavailable");
  if (capability.has_audio === true) {
    parts.push("Audio detected (has_audio: true)");
  } else if (capability.has_audio === false) {
    parts.push("No audio track (has_audio: false)");
  } else {
    parts.push("Audio not probed yet (has_audio: unknown)");
  }
  parts.push(`codec: ${capability.codec || "none"}`);
  parts.push(
    `sample_rate: ${
      capability.sample_rate === null || capability.sample_rate === undefined
        ? "n/a"
        : `${capability.sample_rate} Hz`
    }`
  );
  parts.push(`last_checked: ${capability.last_checked || "never"}`);
  if (capability.source) parts.push(`source: ${capability.source}`);
  if (capability.reason) parts.push(`reason: ${capability.reason}`);
  if (capability.explanation) parts.push(String(capability.explanation));
  return parts.join(" · ");
}

export function audioCapabilitySummary(capability) {
  return formatAudioCapability(capability);
}
