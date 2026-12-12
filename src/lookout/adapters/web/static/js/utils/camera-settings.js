/**
 * Shared builder for the camera settings PATCH payload.
 *
 * Both the focus-view Camera Settings modal (app.js) and the Admin camera
 * notification cards (settings-modal.js) build their payload here so the key
 * set and the icon normalization cannot drift.
 */
import { normalizeEmoji } from "./emoji.js";

export function buildCameraSettingsPayload({
  name,
  location,
  enabled,
  minThreat,
  eventTypes,
  notifyPass1,
  notifyPass2,
  notificationsEnabled,
  continuousRecording,
  icon,
  detectionMode,
  detectionIntervalSeconds,
  detectionCooldownSeconds,
  detectionClipSeconds,
  detectionAiEnabled,
  audioClassificationEnabled,
} = {}) {
  const payload = {};
  if (name !== undefined) payload.name = String(name).trim();
  if (location !== undefined) payload.location = String(location).trim();
  if (enabled !== undefined) payload.enabled = Boolean(enabled);
  if (minThreat !== undefined) payload.notification_min_threat = minThreat || null;
  if (eventTypes !== undefined) payload.notification_event_types = Array.from(eventTypes || []);
  if (notifyPass1 !== undefined) payload.notify_pass1 = Boolean(notifyPass1);
  if (notifyPass2 !== undefined) payload.notify_pass2 = Boolean(notifyPass2);
  if (notificationsEnabled !== undefined) {
    payload.notifications_enabled = Boolean(notificationsEnabled);
  }
  if (continuousRecording !== undefined) {
    payload.continuous_recording = Boolean(continuousRecording);
  }
  if (icon !== undefined) payload.icon = normalizeEmoji(icon);
  if (detectionMode !== undefined) payload.detection_mode = detectionMode || null;
  if (detectionIntervalSeconds !== undefined) {
    payload.detection_interval_seconds = Number(detectionIntervalSeconds);
  }
  if (detectionCooldownSeconds !== undefined) {
    payload.detection_cooldown_seconds =
      detectionCooldownSeconds === null || detectionCooldownSeconds === ""
        ? null
        : Number(detectionCooldownSeconds);
  }
  if (detectionClipSeconds !== undefined) {
    payload.detection_clip_seconds =
      detectionClipSeconds === null || detectionClipSeconds === "" ? null : Number(detectionClipSeconds);
  }
  if (detectionAiEnabled !== undefined) {
    payload.detection_ai_enabled = Boolean(detectionAiEnabled);
  }
  if (audioClassificationEnabled !== undefined) {
    // Explicit null clears the override and inherits the global switch.
    payload.audio_classification_enabled =
      audioClassificationEnabled === null ? null : Boolean(audioClassificationEnabled);
  }
  return payload;
}
