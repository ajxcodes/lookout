/**
 * Pure playback-source builders shared by every recorded entry point.
 *
 * Event clips, Pass 2 stories, and continuous-recording segments all resolve
 * to the same `{ kind, cameraId, title, mediaItem, story }` descriptor, which
 * `LookoutApp._openRecordedPlayback` feeds into the one `PlayerController`.
 * No DOM access: every helper is node-testable.
 */

/** "0:05", "1:05", "1:05:09" - the seek label's only formatter. */
export function formatClock(totalSeconds) {
  const total = Number.isFinite(Number(totalSeconds))
    ? Math.max(0, Math.floor(Number(totalSeconds)))
    : 0;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (value) => String(value).padStart(2, "0");
  if (hours > 0) return `${hours}:${pad(minutes)}:${pad(secs)}`;
  return `${minutes}:${pad(secs)}`;
}

export function sourceKindFor({ openStory = false } = {}) {
  return openStory ? "story" : "event";
}

export function buildEventSource(eventItem, { kind = "event" } = {}) {
  return {
    kind: kind === "story" ? "story" : "event",
    cameraId: eventItem.camera_id || "",
    title: eventItem.summary || eventItem.camera_id || "Event",
    mediaItem: eventItem,
    story: eventItem.story || (eventItem.metadata && eventItem.metadata.story) || null,
  };
}

export function buildSegmentSource(segment, cameras = []) {
  const cameraId = segment.camera_id || (cameras[0] && cameras[0].id) || "";
  const camera = cameras.find((cam) => cam && cam.id === cameraId);
  const start = segment.start || "";
  const mediaItem = {
    id: `continuous-${cameraId}-${String(start).replaceAll(":", "-")}`,
    camera_id: cameraId,
    timestamp: start,
    media_uri: segment.media_uri,
    media_type: "video",
    summary: `Continuous recording · ${(camera && camera.name) || cameraId}`,
    metadata: {},
    playback_kind: "segment",
    playback_label: `${(camera && camera.name) || cameraId} · ${formatClock(segment.duration)}`,
    duration_seconds: segment.duration,
    segment_path: segment.path || segment.media_uri,
    day: typeof start === "string" ? start.slice(0, 10) : "",
  };
  return { kind: "segment", cameraId, title: mediaItem.summary, mediaItem, story: null };
}

export function downloadFilename(item) {
  const camera = (item && (item.camera_id || item.cameraId)) || "camera";
  if (item && item.playback_kind === "segment") {
    const stamp = String(item.timestamp || item.segment_path || "segment")
      .replace(/[^0-9T-]/g, "-")
      .replace(/-+/g, "-");
    return `${camera}_${stamp}.mp4`;
  }
  return `${camera}_${(item && item.id) || "clip"}.mp4`;
}
