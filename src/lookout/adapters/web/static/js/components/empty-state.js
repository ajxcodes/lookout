/**
 * Shared empty-state precedence for the timeline and Live Grid.
 *
 * Both surfaces explain the same situation with the same words, in the same
 * order: loading -> no cameras configured -> all cameras disabled -> none
 * selected -> (timeline) no events yet / filter miss.
 */

export const EMPTY_STATE_MESSAGES = Object.freeze({
  loading: "Loading cameras…",
  no_cameras: "No cameras configured — add a camera in Settings to see events",
  all_disabled: "All cameras are disabled — enable one in Settings to see events",
  none_selected:
    "No cameras selected — choose a camera in the Cameras menu to see events",
  no_events: "No events yet — events will appear here after motion is detected",
});

function result(state, message) {
  return { state, message };
}

/**
 * Resolve the message a surface should show, or `null` when it has content.
 *
 * `selectedCameraCount` is `null` while selection is not a meaningful scope
 * (focus view); otherwise it counts selected cameras that are enabled.
 */
export function resolveEmptyState({
  surface = "timeline",
  camerasLoaded = false,
  cameraCount = 0,
  enabledCameraCount = 0,
  selectedCameraCount = null,
  eventCount = 0,
  filterLabel = null,
  hasActiveFilters = false,
} = {}) {
  if (!camerasLoaded) {
    return result("loading", EMPTY_STATE_MESSAGES.loading);
  }
  if (cameraCount <= 0) {
    return result("no_cameras", EMPTY_STATE_MESSAGES.no_cameras);
  }
  if (enabledCameraCount <= 0) {
    return result("all_disabled", EMPTY_STATE_MESSAGES.all_disabled);
  }
  if (selectedCameraCount !== null && selectedCameraCount !== undefined) {
    if (selectedCameraCount <= 0) {
      return result("none_selected", EMPTY_STATE_MESSAGES.none_selected);
    }
  }
  if (surface === "grid") return null;
  if (eventCount > 0) return null;

  // Advanced search/filter misses explain themselves separately from chip
  // misses; the default keeps every pre-search state's copy unchanged.
  if (hasActiveFilters) {
    return result("filter_miss", "No events match the active filters");
  }

  const label = String(filterLabel ?? "")
    .trim()
    .toLowerCase();
  if (!label || label === "all" || label === "all events") {
    return result("no_events", EMPTY_STATE_MESSAGES.no_events);
  }
  if (label === "ignored") {
    return result(
      "filter_miss",
      "No ignored events — nothing has been marked as a false positive"
    );
  }
  return result("filter_miss", `No ${label} events in the selected cameras`);
}
