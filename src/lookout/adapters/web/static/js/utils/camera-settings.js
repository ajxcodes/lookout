/**
 * Shared builder for the camera settings PATCH payload.
 *
 * Both the focus-view Camera Settings modal (app.js) and the Admin camera
 * notification cards (settings-modal.js) build their payload here so the key
 * set and the icon normalization cannot drift.
 */
import { normalizeEmoji } from "./emoji.js";

/** Normalize a tri-state select/boolean into null, true, or false. */
export function normalizeTriState(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") {
    const text = value.trim().toLowerCase();
    if (text === "" || text === "inherit" || text === "null") return null;
    if (text === "true" || text === "on" || text === "enabled" || text === "1") return true;
    if (text === "false" || text === "off" || text === "disabled" || text === "0") return false;
  }
  return Boolean(value);
}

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
  recordAudio,
  audioClassificationEnabled,
  notificationCategories,
  ignoredCategories,
  ignoreStationaryVehicles,
  quietHours,
  quietHoursTimezone,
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
  if (recordAudio !== undefined) {
    // Explicit null clears the override and inherits the global switch.
    payload.record_audio = normalizeTriState(recordAudio);
  }
  if (audioClassificationEnabled !== undefined) {
    // Explicit null clears the override and inherits the global switch.
    payload.audio_classification_enabled = normalizeTriState(audioClassificationEnabled);
  }
  if (notificationCategories !== undefined) {
    payload.notification_categories =
      notificationCategories === null ? null : Array.from(notificationCategories || []);
  }
  if (ignoredCategories !== undefined) {
    payload.ignored_categories = Array.from(ignoredCategories || []);
  }
  if (ignoreStationaryVehicles !== undefined) {
    payload.ignore_stationary_vehicles = Boolean(ignoreStationaryVehicles);
  }
  if (quietHours !== undefined) {
    payload.quiet_hours = quietHours === null ? null : Array.from(quietHours || []);
  }
  if (quietHoursTimezone !== undefined) {
    payload.quiet_hours_timezone =
      quietHoursTimezone === null || quietHoursTimezone === ""
        ? null
        : String(quietHoursTimezone).trim();
  }
  return payload;
}
