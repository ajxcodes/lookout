/**
 * Per-camera health presentation helpers for the camera switcher.
 */

const UNAVAILABLE_REASONS = new Set([
  "model_not_found",
  "onnxruntime_unavailable",
  "inference_failed",
  "detector_disabled",
]);

export function formatCameraAge(seconds) {
  if (seconds === null || seconds === undefined || seconds === "") {
    return "no events yet";
  }
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "no events yet";
  if (value < 60) return "just now";
  if (value < 3600) return `${Math.floor(value / 60)}m ago`;
  if (value < 86400) return `${Math.floor(value / 3600)}h ago`;
  return `${Math.floor(value / 86400)}d ago`;
}

export function cameraHealthState(cam) {
  const health = cam && cam.health;
  if (!health || typeof health !== "object") return "ok";
  // Backoff wins over silence, and silence wins over a non-ok stream status.
  if (health.backoff_active) return "backoff";
  if (health.silent) return "silent";
  if (health.status && health.status !== "ok") return "degraded";
  return "ok";
}

export function cameraHealthTitle(health) {
  if (!health || typeof health !== "object") return "Healthy";
  const parts = [];
  if (health.backoff_active) {
    const retry = Number(health.retry_after_seconds || 0);
    parts.push(`Backoff active (${retry}s)`);
  }
  const failures = Number(health.consecutive_failures || 0);
  if (failures > 0) parts.push(`${failures} consecutive failure(s)`);
  if (health.silent) parts.push("No events ingested recently");
  if (health.status && health.status !== "ok") parts.push(`Status: ${health.status}`);
  return parts.join(" · ") || "Healthy";
}

export function abstainChipLabel(provider, reason) {
  if (!reason) return null;
  if (UNAVAILABLE_REASONS.has(reason)) return `Local (unavailable: ${reason})`;
  if (reason === "no_detections" || reason === "unmapped_detections") {
    return "Local (no detections)";
  }
  if (provider === "offline_fallback" || reason === "all_tiers_unavailable") {
    return "Offline heuristics";
  }
  return null;
}
