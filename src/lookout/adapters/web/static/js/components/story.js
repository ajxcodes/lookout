/**
 * Structured Pass 2 story presentation: "What happened" summary plus timeline.
 */

export function storyFromEvent(eventItem) {
  if (!eventItem || typeof eventItem !== "object") return null;
  if (eventItem.story && typeof eventItem.story === "object") return eventItem.story;
  const metadata = eventItem.metadata;
  if (metadata && typeof metadata === "object" && metadata.story && typeof metadata.story === "object") {
    return metadata.story;
  }
  return null;
}

function storyTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function storyTimelineRows(story) {
  if (!story || !Array.isArray(story.timeline)) return [];
  return story.timeline
    .filter((entry) => entry && typeof entry === "object")
    .map((entry) => ({
      time: storyTime(entry.at),
      action: String(entry.action || ""),
      entity: String(entry.entity || ""),
      zone: entry.zone_id ? String(entry.zone_id) : "",
    }));
}

function storyTimestampMs(value) {
  if (!value) return NaN;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

function storyMetadata(eventItem) {
  if (!eventItem || typeof eventItem !== "object") return null;
  const metadata = eventItem.metadata;
  return metadata && typeof metadata === "object" ? metadata : null;
}

function firstActionMs(entries) {
  for (const entry of entries) {
    const ms = storyTimestampMs(entry.at);
    if (Number.isFinite(ms)) return ms;
  }
  return NaN;
}

/**
 * Map a persisted story onto the actual media timeline.
 *
 * The origin is the real MP4 start: the local buffer writer's
 * `metadata.clip_started_at`, then the story window start, then the event
 * timestamp, then the first parseable action time. Every action is expressed
 * as a non-negative offset from that origin so it can be compared with
 * `video.currentTime` without touching the media file.
 */
export function storyPlaybackModel(story, eventItem) {
  const entries =
    story && Array.isArray(story.timeline)
      ? story.timeline.filter((entry) => entry && typeof entry === "object")
      : [];

  let originMs = NaN;
  const metadata = storyMetadata(eventItem);
  if (metadata) originMs = storyTimestampMs(metadata.clip_started_at);
  if (!Number.isFinite(originMs) && story && story.window && typeof story.window === "object") {
    originMs = storyTimestampMs(story.window.start);
  }
  if (!Number.isFinite(originMs) && eventItem && typeof eventItem === "object") {
    originMs = storyTimestampMs(eventItem.timestamp);
  }
  if (!Number.isFinite(originMs)) originMs = firstActionMs(entries);
  const hasOrigin = Number.isFinite(originMs);

  const actions = entries.map((entry) => {
    const atMs = storyTimestampMs(entry.at);
    let offsetSeconds = null;
    if (hasOrigin) {
      offsetSeconds = Number.isFinite(atMs) ? Math.max(0, (atMs - originMs) / 1000) : 0;
    }
    return {
      time: storyTime(entry.at),
      action: String(entry.action || ""),
      entity: String(entry.entity || ""),
      zone: entry.zone_id ? String(entry.zone_id) : "",
      offsetSeconds,
    };
  });

  const windowDuration =
    story && story.window && typeof story.window === "object"
      ? Number(story.window.duration_seconds)
      : NaN;

  return {
    summary: story && story.summary ? String(story.summary) : "",
    actions,
    durationSeconds: Number.isFinite(windowDuration) ? windowDuration : null,
    originSeconds: hasOrigin ? originMs / 1000 : null,
  };
}

/** Index of the last action at or before `currentTime`, or -1. */
export function storyActionIndexAt(model, currentTime) {
  const time = Number(currentTime);
  if (!Number.isFinite(time)) return -1;
  const actions = model && Array.isArray(model.actions) ? model.actions : [];
  let index = -1;
  actions.forEach((action, position) => {
    const offset = action ? action.offsetSeconds : null;
    if (typeof offset === "number" && Number.isFinite(offset) && offset <= time) {
      index = position;
    }
  });
  return index;
}

/** Rebuild the player timeline list from a playback model. */
export function renderStoryPlaybackInto(listElement, model) {
  if (!listElement) return 0;
  listElement.innerHTML = "";
  delete listElement.dataset.storyActiveIndex;
  const actions = model && Array.isArray(model.actions) ? model.actions : [];
  actions.forEach((action, index) => {
    const item = document.createElement("li");
    item.className = "player-story-row";
    item.dataset.storyIndex = String(index);
    const parts = [action.time, action.action, action.entity];
    if (action.zone) parts.push(`(${action.zone})`);
    item.textContent = parts.filter(Boolean).join(" · ");
    listElement.appendChild(item);
  });
  return actions.length;
}

/**
 * Highlight exactly one timeline row for the current playback time. The live
 * status only changes when the active index changes, so `timeupdate` does not
 * repeat the announcement for every frame.
 */
export function syncStoryPlayback(listElement, statusElement, model, currentTime) {
  if (!listElement) return -1;
  const index = storyActionIndexAt(model, currentTime);
  const rows =
    typeof listElement.querySelectorAll === "function"
      ? [...listElement.querySelectorAll(".player-story-row")]
      : [];
  rows.forEach((row, position) => {
    const active = position === index;
    row.classList.toggle("player-story-row-active", active);
    if (active) {
      row.setAttribute("aria-current", "step");
    } else {
      row.removeAttribute("aria-current");
    }
  });

  const previous = listElement.dataset.storyActiveIndex;
  const next = String(index);
  if (previous !== next) {
    listElement.dataset.storyActiveIndex = next;
    if (statusElement) {
      statusElement.textContent =
        index >= 0 && rows[index]
          ? `Step ${index + 1} of ${rows.length}: ${rows[index].textContent}`
          : "";
    }
  }
  return index;
}

export function renderStoryInto(container, story) {
  if (!container) return;
  container.classList.add("ai-story-block");
  container.innerHTML = "";
  container.hidden = !story;
  if (!story) return;

  const summary = document.createElement("div");
  summary.className = "ai-story-summary";
  summary.textContent = story.summary || "What happened";
  container.appendChild(summary);

  const list = document.createElement("ol");
  list.className = "ai-story-timeline";
  const rows = storyTimelineRows(story);
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.className = "ai-story-empty";
    empty.textContent = "No structured timeline was recorded for this event.";
    list.appendChild(empty);
  } else {
    rows.forEach((row) => {
      const item = document.createElement("li");
      item.className = "ai-story-row";
      const parts = [row.time, row.action, row.entity];
      if (row.zone) parts.push(`(${row.zone})`);
      item.textContent = parts.filter(Boolean).join(" · ");
      list.appendChild(item);
    });
  }
  container.appendChild(list);
}
