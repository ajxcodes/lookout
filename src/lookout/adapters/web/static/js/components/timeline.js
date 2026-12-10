/**
 * Chronological timeline cards component.
 */
import { TelemetryRenderer } from "./telemetry.js";
import { infer_camera_icon } from "./switcher.js";
import { resolveUrl } from "../utils/url.js";
import {
  eventTimeWithLocalHint,
  formatInBrowserZone,
  formatInDisplayZone,
  getDisplayTimezone,
  zonedDayKey,
  zonedHour,
} from "../utils/timezone.js";
import { storyFromEvent, storyTimelineRows } from "./story.js";

function escapeStoryText(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export class TimelineList {
  constructor({ container, onSelectEvent, onDeleteEvent }) {
    this.container = container;
    this.onSelectEvent = onSelectEvent;
    this.onDeleteEvent = onDeleteEvent;
    this.events = [];
    this.selectedEventId = null;
    this.cameras = [];
    this.camerasMap = {};
    this.pageSize = 25;
    this.visibleCount = this.pageSize;
    this.hasMore = false;
    this.onRequestMore = null;
    this._observer = null;
    this.filterLabel = null;
    this.cameraSelectionEmpty = false;
  }

  /**
   * Tell the timeline which chip is active and whether the grid has no
   * selected cameras, so the empty state is specific instead of generic.
   */
  setFilterContext({ label = null, cameraSelectionEmpty = false } = {}) {
    this.filterLabel = label;
    this.cameraSelectionEmpty = Boolean(cameraSelectionEmpty);
    this.render();
  }

  emptyMessage() {
    if (this.cameraSelectionEmpty) {
      return "No cameras selected — choose a camera to see events";
    }
    if (!this.filterLabel) return "No events match current filter";
    const label = String(this.filterLabel).toLowerCase();
    if (label === "ignored") {
      return "No ignored events — nothing has been marked as a false positive";
    }
    if (label === "all" || label === "all events") {
      return "No events yet in the selected cameras";
    }
    return `No ${label} events in the selected cameras`;
  }

  setCameras(cameras) {
    this.cameras = cameras;
    this.camerasMap = {};
    if (cameras && Array.isArray(cameras)) {
      cameras.forEach((c) => {
        this.camerasMap[c.id] = c;
      });
    }
    this.render();
  }

  setEvents(events) {
    this.events = Array.isArray(events)
      ? [...events].sort((a, b) => new Date(b.timestamp) - new Date(a.timestamp))
      : [];
    this.visibleCount = this.pageSize;
    this.render();
  }

  /**
   * Merge another server page by id, so a retry or an SSE-overlapped row
   * cannot duplicate a card. Newest-first order is kept across pages.
   */
  appendEvents(events) {
    if (!Array.isArray(events) || events.length === 0) return;
    const merged = new Map(this.events.map((event) => [event.id, event]));
    events.forEach((event) => merged.set(event.id, event));
    this.events = [...merged.values()].sort(
      (a, b) => new Date(b.timestamp) - new Date(a.timestamp)
    );
    this.render();
  }

  setHasMore(hasMore) {
    this.hasMore = Boolean(hasMore);
    this.render();
  }

  setOnRequestMore(fn) {
    this.onRequestMore = typeof fn === "function" ? fn : null;
  }

  addEvent(eventItem) {
    const existingIndex = this.events.findIndex((e) => e.id === eventItem.id);
    if (existingIndex >= 0) {
      this.events[existingIndex] = eventItem;
    } else {
      this.events.unshift(eventItem);
    }
    this.events.sort((a, b) => new Date(b.timestamp) - new Date(a.timestamp));
    this.render();
  }

  removeEvent(eventId) {
    this.events = this.events.filter((e) => e.id !== eventId);
    this.render();
  }

  loadMore() {
    if (this.visibleCount < this.events.length) {
      this.visibleCount = Math.min(this.events.length, this.visibleCount + this.pageSize);
      this.render();
      return;
    }
    if (this.hasMore && this.onRequestMore) {
      this.onRequestMore();
    }
  }

  setSelectedEvent(eventId) {
    this.selectedEventId = eventId;
    this.render();
  }

  formatRelativeTime(isoString) {
    try {
      const date = new Date(isoString);
      const now = new Date();
      const diffSec = Math.floor((now - date) / 1000);

      if (diffSec < 60) return "just now";
      if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
      if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
      return formatInDisplayZone(date, { month: "short", day: "numeric" });
    } catch {
      return "";
    }
  }

  getCategoryPill(category) {
    const cat = (category || "").toLowerCase();
    let pillClass = "unknown";

    if (cat === "manual_capture") pillClass = "manual_capture";
    else if (cat.includes("resident")) pillClass = "resident";
    else if (cat.includes("courier")) pillClass = "courier";
    else if (cat.includes("food")) pillClass = "food";
    else if (cat.includes("pet_elimination")) pillClass = "pet_elimination";
    else if (cat.includes("pet")) pillClass = "pet";
    else if (cat.includes("intrusion") || cat.includes("threat")) pillClass = "threat";
    else if (cat.includes("acoustic") || cat.includes("audio")) pillClass = "audio";

    const display = cat.replace(/_/g, " ");
    return `<span class="cat-pill ${pillClass}">${display}</span>`;
  }

  getEntityBadges(evt) {
    const badges = [];
    const isElimination = Boolean(evt.is_pet_elimination || evt.category === "pet_elimination");
    const eliminationPet = isElimination
      ? (evt.matched_entities &&
          evt.matched_entities.find((e) => !e.toLowerCase().includes("civic")))
      : null;
    if (isElimination) {
      let label = "🐾 Pet elimination detected";
      if (eliminationPet) label += ` — ${eliminationPet}`;
      badges.push(`<span class="entity-badge elimination">${label}</span>`);
    }

    if (evt.matched_entities && Array.isArray(evt.matched_entities)) {
      evt.matched_entities.forEach((m) => {
        const lower = m.toLowerCase();
        if (isElimination && eliminationPet && m === eliminationPet) {
          return;
        }
        if (
          lower.includes("civic") ||
          lower.includes("honda") ||
          lower.includes("car") ||
          lower.includes("vehicle")
        ) {
          badges.push(`<span class="entity-badge vehicle">🚗 ${m}</span>`);
        } else if (lower.includes("dog") || lower.includes("cat") || lower.includes("pet")) {
          if (!isElimination) {
            badges.push(`<span class="entity-badge pet">🐶 ${m}</span>`);
          }
        } else {
          badges.push(`<span class="entity-badge resident">👤 ${m}</span>`);
        }
      });
    }

    if (badges.length === 0) return "";
    return `<div class="entity-badges-wrap">${badges.join("")}</div>`;
  }

  getGroupBucket(isoString) {
    try {
      const date = new Date(isoString);
      const now = new Date();
      // Day/hour bucketing follows the configured display zone (or the
      // browser-local zone when none is configured).
      const isToday = zonedDayKey(date) === zonedDayKey(now);
      const yesterday = new Date(now.getTime() - 24 * 60 * 60 * 1000);
      const isYesterday = zonedDayKey(date) === zonedDayKey(yesterday);

      const hour = zonedHour(date);
      let partOfDay = "Morning";
      if (hour >= 12 && hour < 17) partOfDay = "Afternoon";
      else if (hour >= 17 && hour < 21) partOfDay = "Evening";
      else if (hour >= 21 || hour < 5) partOfDay = "Night";

      if (isToday) return `Today - ${partOfDay}`;
      if (isYesterday) return `Yesterday - ${partOfDay}`;
      return `${formatInDisplayZone(date, { month: "short", day: "numeric" })} - ${partOfDay}`;
    } catch {
      return "Earlier";
    }
  }

  render() {
    if (!this.container) return;
    this.container.innerHTML = "";

    if (this.events.length === 0) {
      const emptyCard = document.createElement("div");
      emptyCard.className = "text-muted timeline-empty-message";
      emptyCard.textContent = this.emptyMessage();
      this.container.appendChild(emptyCard);
      return;
    }

    let currentGroup = null;

    // Fixed-height scroll container support for infinite scroll.
    if (this.container && !this._scrollBound) {
      this.container.style.maxHeight = this.container.style.maxHeight || "60vh";
      this.container.style.overflowY = "auto";
      this.container.addEventListener("scroll", () => {
        if (this.container.scrollTop + this.container.clientHeight >= this.container.scrollHeight - 20) {
          this.loadMore();
        }
      });
      this._scrollBound = true;
    }

    this.events.slice(0, this.visibleCount).forEach((evt) => {
      const groupName = this.getGroupBucket(evt.timestamp);
      if (groupName !== currentGroup) {
        currentGroup = groupName;
        const groupHeader = document.createElement("div");
        groupHeader.className = "timeline-group-header";
        groupHeader.textContent = currentGroup;
        if (getDisplayTimezone()) {
          groupHeader.title = `Browser local time: ${formatInBrowserZone(new Date(evt.timestamp), {
            month: "short",
            day: "numeric",
            hour: "numeric",
            minute: "2-digit",
          })}`;
        }
        this.container.appendChild(groupHeader);
      }

      const card = document.createElement("div");
      card.className = `event-card ${evt.id === this.selectedEventId ? "selected" : ""}`;
      card.dataset.eventId = evt.id;

      const rawThumb = evt.snapshot_uri || `/media/${evt.camera_id}/${evt.id}.jpg`;
      const thumbUrl = resolveUrl(rawThumb);
      const placeholderUrl = resolveUrl("/static/placeholder.jpg");
      const provBadge = TelemetryRenderer.getProvenanceBadge(evt.provenance);
      const latencyChips = TelemetryRenderer.getLatencyChips(evt);
      const entityBadges = this.getEntityBadges(evt);

      const isBookmarked = Boolean(evt.bookmarked || (evt.metadata && evt.metadata.bookmarked));
      const isSnapshotOnly = !evt.media_uri || (evt.metadata && evt.metadata.media_purged);
      const mediaTypeBadge = isSnapshotOnly
        ? '<span class="media-badge media-badge-snapshot">📸 Snapshot</span>'
        : `<span class="media-badge media-badge-video">▶ ${evt.duration || 10}s</span>`;
      const isManualCapture =
        evt.category === "manual_capture" ||
        (evt.metadata && evt.metadata.kind === "manual_capture");
      const manualKind =
        evt.metadata && evt.metadata.capture_type === "clip" ? "clip" : "snapshot";
      const manualBadge = isManualCapture
        ? `<span class="media-badge media-badge-manual">✍ Manual ${manualKind}</span>`
        : "";

      let tierBadge = '<span class="tier-badge local">Local</span>';
      if (evt.metadata && evt.metadata.media_purged) {
        tierBadge = '<span class="tier-badge purged">Purged</span>';
      } else if (
        (evt.metadata && evt.metadata.storage_tier === "archive") ||
        evt.storage_tier === "archive" ||
        (evt.media_uri && evt.media_uri.includes("archive"))
      ) {
        tierBadge = '<span class="tier-badge archive">Archive (ms)</span>';
      }

      const cam = this.camerasMap ? this.camerasMap[evt.camera_id] : null;
      const camName = cam ? (cam.name || cam.id) : (evt.camera_name || evt.camera_id || "Camera");
      const camIcon = (cam && cam.icon) ? cam.icon : infer_camera_icon(camName);
      const camBadge = `<span class="event-camera-tag">${camIcon} ${camName}</span>`;

      // Primary timestamp uses the configured display zone; when one is set the
      // browser-local value is also available as a tooltip ("show both").
      const eventTime = eventTimeWithLocalHint(evt.timestamp);
      const timeTitleAttr = eventTime.localTitle
        ? ` title="${eventTime.localTitle.replaceAll('"', "&quot;")}"`
        : "";

      const story = storyFromEvent(evt);
      const storyRows = storyTimelineRows(story);
      const storySection = story
        ? `<details class="event-story">
            <summary class="event-story-summary">${escapeStoryText(story.summary || "What happened")}</summary>
            <ul class="event-story-list">
              ${storyRows
                .map(
                  (row) =>
                    `<li class="event-story-row">${escapeStoryText(
                      [row.time, row.action, row.entity, row.zone ? `(${row.zone})` : ""]
                        .filter(Boolean)
                        .join(" · ")
                    )}</li>`
                )
                .join("")}
            </ul>
          </details>`
        : "";

      card.innerHTML = `
        <div class="thumb-wrap">
          <img class="event-thumb" src="${thumbUrl}" alt="Event poster" onerror="this.src='${placeholderUrl}'" />
          ${mediaTypeBadge}
          ${manualBadge}
        </div>
        <div class="event-info">
          <div class="event-header-row">
            ${this.getCategoryPill(evt.category)}
            ${camBadge}
            ${tierBadge}
            <span class="event-time"${timeTitleAttr}>${this.formatRelativeTime(evt.timestamp)}</span>
          </div>
          <div class="event-summary" title="${evt.summary || ""}">${evt.summary || "Motion detected"}</div>
          ${storySection}
          ${entityBadges}
          <div class="telemetry-row">
            ${provBadge}
            ${latencyChips}
          </div>
        </div>
        <div style="display:flex;flex-direction:column;gap:4px;align-self:center;">
          <button class="btn-icon-bookmark ${isBookmarked ? "bookmarked" : ""}" title="${isBookmarked ? "Unbookmark" : "Bookmark (Protect from eviction)"}" type="button">${isBookmarked ? "★" : "☆"}</button>
          <button class="btn-icon-delete" title="Delete event" type="button">✕</button>
        </div>
      `;

      card.addEventListener("click", (e) => {
        if (e.target.closest(".btn-icon-delete") || e.target.closest(".btn-icon-bookmark")) return;
        this.selectedEventId = evt.id;
        this.render();
        if (this.onSelectEvent) {
          this.onSelectEvent(evt);
        }
      });

      const bookmarkBtn = card.querySelector(".btn-icon-bookmark");
      if (bookmarkBtn) {
        bookmarkBtn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const targetBm = !isBookmarked;
          try {
            const res = await fetch(resolveUrl(`/api/events/${evt.id}/bookmark`), {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ bookmarked: targetBm }),
            });
            if (res.ok) {
              evt.bookmarked = targetBm;
              if (evt.metadata) evt.metadata.bookmarked = targetBm;
              this.render();
            }
          } catch (err) {
            console.error("Failed to toggle bookmark:", err);
          }
        });
      }

      const delBtn = card.querySelector(".btn-icon-delete");
      if (delBtn) {
        delBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          if (this.onDeleteEvent) {
            this.onDeleteEvent(evt.id);
          }
        });
      }

      this.container.appendChild(card);
    });

    // Infinite scroll sentinel
    if (this.visibleCount < this.events.length || this.hasMore) {
      const sentinel = document.createElement("div");
      sentinel.className = "timeline-load-more-sentinel";
      sentinel.textContent = "Loading more...";
      this.container.appendChild(sentinel);
      if ("IntersectionObserver" in window && !this._observer) {
        this._observer = new IntersectionObserver((entries) => {
          entries.forEach((entry) => {
            if (entry.isIntersecting) this.loadMore();
          });
        });
      }
      if (this._observer) {
        this._observer.observe(sentinel);
      }
    }
  }
}
