/**
 * Structured Pass 2 story presentation: "What happened" summary plus timeline.
 */

import { correctionKindLabel } from "../utils/story-corrections.js";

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
    .map((entry, index) => ({
      time: storyTime(entry.at),
      action: String(entry.action || ""),
      entity: String(entry.entity || ""),
      zone: entry.zone_id ? String(entry.zone_id) : "",
      at: entry.at || null,
      trackId: String(entry.track_id || ""),
      actionIndex: index,
      correction:
        entry.correction && typeof entry.correction === "object" ? entry.correction : null,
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

  const actions = entries.map((entry, index) => {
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
      at: entry.at || null,
      trackId: String(entry.track_id || ""),
      actionIndex: index,
      storedIndex: Number.isInteger(entry.stored_index) ? entry.stored_index : null,
      correction:
        entry.correction && typeof entry.correction === "object" ? entry.correction : null,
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
export function renderStoryPlaybackInto(
  listElement,
  model,
  { eventId = null, onFalse = null, onUndo = null } = {}
) {
  if (!listElement) return 0;
  listElement.innerHTML = "";
  delete listElement.dataset.storyActiveIndex;
  const actions = model && Array.isArray(model.actions) ? model.actions : [];
  actions.forEach((action, index) => {
    const item = document.createElement("li");
    item.className = "player-story-row";
    item.dataset.storyIndex = String(index);
    const correction = action.correction;
    if (correction) item.classList.add("player-story-row-corrected");
    if (correction && correction.kind === "missed") {
      item.classList.add("player-story-row-missed");
    }
    const parts = [action.time, action.action, action.entity];
    if (action.zone) parts.push(`(${action.zone})`);
    const text = document.createElement("span");
    text.className = "player-story-text";
    text.textContent = parts.filter(Boolean).join(" · ");
    item.appendChild(text);

    if (correction) {
      const badge = document.createElement("span");
      badge.className = "player-story-correction-badge";
      badge.textContent = correctionKindLabel(correction.kind);
      item.appendChild(badge);
      if (correction.note) {
        const note = document.createElement("span");
        note.className = "player-story-correction-note";
        note.textContent = correction.note;
        item.appendChild(note);
      }
    }

    const controls = document.createElement("span");
    controls.className = "player-story-row-actions";
    const label = [action.action, action.time].filter(Boolean).join(" at ");
    if (correction && typeof onUndo === "function") {
      const undo = document.createElement("button");
      undo.type = "button";
      undo.className = "btn btn-sm player-story-undo";
      undo.textContent = "Undo";
      if (correction.id) undo.dataset.correctionId = String(correction.id);
      undo.setAttribute("aria-label", `Undo correction for ${label}`);
      undo.addEventListener("click", (event) => {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        // A missed row disappears on undo, so only a restored stored row can
        // receive focus afterwards.
        onUndo(String(correction.id || ""), correction.kind === "missed" ? null : index);
      });
      controls.appendChild(undo);
    } else if (!correction && typeof onFalse === "function" && action.action) {
      const falseButton = document.createElement("button");
      falseButton.type = "button";
      falseButton.className = "btn btn-sm player-story-false";
      falseButton.textContent = "False";
      falseButton.dataset.storyIndex = String(index);
      if (eventId) falseButton.dataset.eventId = String(eventId);
      falseButton.setAttribute("aria-label", `Mark ${label} false`);
      falseButton.addEventListener("click", (event) => {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        onFalse(index);
      });
      controls.appendChild(falseButton);
    }
    if (controls.children.length) item.appendChild(controls);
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
      if (row.correction) item.classList.add("ai-story-row-corrected");
      const parts = [row.time, row.action, row.entity];
      if (row.zone) parts.push(`(${row.zone})`);
      const label = document.createElement("span");
      label.className = "ai-story-row-text";
      label.textContent = parts.filter(Boolean).join(" · ");
      item.appendChild(label);
      if (row.correction) {
        const badge = document.createElement("span");
        badge.className = "ai-story-correction-badge";
        badge.textContent = correctionKindLabel(row.correction.kind);
        item.appendChild(badge);
        if (row.correction.note) {
          const note = document.createElement("span");
          note.className = "ai-story-note";
          note.textContent = row.correction.note;
          item.appendChild(note);
        }
      }
      list.appendChild(item);
    });
  }
  container.appendChild(list);
}
