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
