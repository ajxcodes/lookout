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
import { humanizeCategory } from "./categories.js";
import { resolveEmptyState } from "./empty-state.js";

function escapeStoryText(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export class TimelineList {
  constructor({ container, onSelectEvent, onDeleteEvent, onToggleBookmark, onPlayStory }) {
    this.container = container;
    this.onSelectEvent = onSelectEvent;
    this.onDeleteEvent = onDeleteEvent;
    this.onToggleBookmark = onToggleBookmark;
    this.onPlayStory = onPlayStory;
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
    this.camerasLoaded = false;
    this.cameraCount = 0;
    this.enabledCameraCount = 0;
    this.selectedCameraCount = null;
    this.loadError = null;
    this._onRetry = null;
    this.activeFilters = [];
    this.onResetFilters = null;
  }

  /**
   * Tell the timeline which chip is active and how the camera scope is shaped,
   * so the empty state explains the real blocker instead of a generic filter miss.
   */
  setFilterContext({
    label = null,
    cameraCount = 0,
    enabledCameraCount = 0,
    selectedCameraCount = null,
    activeFilters = [],
    onResetFilters = null,
  } = {}) {
    this.filterLabel = label;
    this.cameraCount = Number(cameraCount) || 0;
    this.enabledCameraCount = Number(enabledCameraCount) || 0;
    this.selectedCameraCount =
      selectedCameraCount === null || selectedCameraCount === undefined
        ? null
        : Number(selectedCameraCount) || 0;
    this.activeFilters = Array.isArray(activeFilters) ? [...activeFilters] : [];
    this.onResetFilters = typeof onResetFilters === "function" ? onResetFilters : null;
    this.render();
  }

  emptyMessage() {
    const resolved = resolveEmptyState({
      surface: "timeline",
      camerasLoaded: this.camerasLoaded,
      cameraCount: this.cameraCount,
      enabledCameraCount: this.enabledCameraCount,
      selectedCameraCount: this.selectedCameraCount,
      eventCount: this.events.length,
      filterLabel: this.filterLabel,
      hasActiveFilters: this.activeFilters.length > 0,
    });
    return resolved ? resolved.message : "";
  }

  setCameras(cameras) {
    this.cameras = cameras;
    this.camerasLoaded = true;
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

  /** Render a load failure instead of an empty/loading page. */
  setLoadError(message) {
    this.loadError = message || null;
    this.render();
  }

  setOnRetry(fn) {
    this._onRetry = typeof fn === "function" ? fn : null;
  }

  /**
   * Render the active advanced filters plus a one-click reset under the empty
   * message, so an advanced-filter miss explains itself.
   */
  _renderEmptyFilters() {
    if (!this.activeFilters.length) return;
    const wrap = document.createElement("div");
    wrap.className = "timeline-empty-filters";
    this.activeFilters.forEach((label) => {
      const chip = document.createElement("span");
      chip.className = "timeline-empty-filter-chip";
      chip.textContent = label;
      wrap.appendChild(chip);
    });
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "btn btn-sm timeline-empty-reset";
    reset.textContent = "Reset filters";
    reset.addEventListener("click", () => {
      if (this.onResetFilters) this.onResetFilters();
    });
    wrap.appendChild(reset);
    this.container.appendChild(wrap);
  }

  _renderLoadError() {
    const wrapper = document.createElement("div");
    wrapper.className = "timeline-load-error";
    wrapper.setAttribute("role", "alert");
    const text = document.createElement("span");
    text.className = "timeline-load-error-text";
    text.textContent = this.loadError || "Couldn't load events.";
    wrapper.appendChild(text);
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn btn-sm list-error-retry";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => {
      if (this._onRetry) this._onRetry();
    });
    wrapper.appendChild(retry);
    this.container.appendChild(wrapper);
  }

  /** Forward the event object and the clicked control to the app action. */
  async _handleBookmarkClick(evt, bookmarkBtn) {
    if (typeof this.onToggleBookmark === "function") {
      return this.onToggleBookmark(evt, { control: bookmarkBtn });
    }
    return null;
  }

  async _handleDeleteClick(evt, delBtn) {
    if (typeof this.onDeleteEvent === "function") {
      return this.onDeleteEvent(evt, { control: delBtn });
    }
    return null;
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

    const display = humanizeCategory(category);
    return `<span class="cat-pill ${pillClass}">${escapeStoryText(display)}</span>`;
  }

  /**
   * Pick the elimination pet from catalog-typed evidence. A vehicle listed
   * first in `matched_entities` is never presented as the pet.
   *
   * Mirrors the backend `pet_name_for_event()` guard: a pet-typed entity wins,
   * then stored `metadata.pet_name` unless its evidence is typed non-pet, then
   * a sole legacy matched entity only when it carries no type evidence at all.
   */
  getEliminationPet(evt) {
    const types = evt.matched_entity_types || {};
    const pet = Object.keys(types).find((name) => types[name] === "pet");
    if (pet) return pet;
    const metaName =
      evt.metadata && typeof evt.metadata.pet_name === "string"
        ? evt.metadata.pet_name
        : null;
    if (metaName) {
      const metaType = types[metaName];
      if (metaType === undefined || metaType === "pet") {
        return metaName;
      }
    }
    const entities = Array.isArray(evt.matched_entities) ? evt.matched_entities : [];
    if (entities.length === 1) {
      const sole = entities[0];
      if (types[sole] === "pet") return sole;
      if (!Object.prototype.hasOwnProperty.call(types, sole)) return sole;
    }
    return null;
  }

  getEntityBadge(entityName, entityType) {
    const name = escapeStoryText(entityName);
    if (entityType === "pet") {
      return `<span class="entity-badge pet">🐶 ${name}</span>`;
    }
    if (entityType === "vehicle") {
      return `<span class="entity-badge vehicle">🚗 ${name}</span>`;
    }
    if (entityType === "resident") {
      return `<span class="entity-badge resident">👤 ${name}</span>`;
    }
    if (entityType === "courier") {
      return `<span class="entity-badge courier">📦 ${name}</span>`;
    }
    return `<span class="entity-badge">🏷️ ${name}</span>`;
  }

  getEntityBadges(evt) {
    const badges = [];
    const types = evt.matched_entity_types || {};
    const isElimination = Boolean(evt.is_pet_elimination || evt.category === "pet_elimination");
    const eliminationPet = isElimination ? this.getEliminationPet(evt) : null;
    if (isElimination) {
      let label = "🐾 Pet elimination detected";
      if (eliminationPet) label += ` — ${escapeStoryText(eliminationPet)}`;
      badges.push(`<span class="entity-badge elimination">${label}</span>`);
    }

    if (Array.isArray(evt.matched_entities)) {
      evt.matched_entities.forEach((entity) => {
        if (!entity) return;
        badges.push(this.getEntityBadge(entity, types[entity]));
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

    if (this.loadError) {
      this._renderLoadError();
      if (this.events.length === 0) return;
    }

    if (this.events.length === 0) {
      const emptyCard = document.createElement("div");
      emptyCard.className = "text-muted timeline-empty-message";
      emptyCard.textContent = this.emptyMessage();
      this.container.appendChild(emptyCard);
      this._renderEmptyFilters();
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
      const clipSeconds = evt.duration || 10;
      const mediaTypeBadge = isSnapshotOnly
        ? '<span class="media-badge media-badge-snapshot"><span aria-hidden="true">📸</span> Snapshot</span>'
        : `<span class="media-badge media-badge-video"><span aria-hidden="true">▶</span> ${clipSeconds}s</span>`;
      const isManualCapture =
        evt.category === "manual_capture" ||
        (evt.metadata && evt.metadata.kind === "manual_capture");
      const manualKind =
        evt.metadata && evt.metadata.capture_type === "clip" ? "clip" : "snapshot";
      const manualBadge = isManualCapture
        ? `<span class="media-badge media-badge-manual"><span aria-hidden="true">✍</span> Manual ${manualKind}</span>`
        : "";

      let tierBadge = '<span class="tier-badge local">Local</span>';
      if (evt.metadata && evt.metadata.media_purged) {
        tierBadge = '<span class="tier-badge purged">Purged</span>';
      } else if (
        (evt.metadata && evt.metadata.storage_tier === "archive") ||
        evt.storage_tier === "archive" ||
        (evt.media_uri && evt.media_uri.includes("archive"))
      ) {
        tierBadge = '<span class="tier-badge archive">Archive</span>';
      }

      const cam = this.camerasMap ? this.camerasMap[evt.camera_id] : null;
      const camName = cam ? (cam.name || cam.id) : (evt.camera_name || evt.camera_id || "Camera");
      const camIcon = (cam && cam.icon) ? cam.icon : infer_camera_icon(camName);
      const escapedCamName = escapeStoryText(camName);
      const camBadge = `<span class="event-camera-tag" title="${escapedCamName}"><span aria-hidden="true">${camIcon}</span> <span class="event-camera-name">${escapedCamName}</span></span>`;

      // Primary timestamp uses the configured display zone; when one is set the
      // browser-local value is also available as a tooltip ("show both").
      const eventTime = eventTimeWithLocalHint(evt.timestamp);
      const timeTitleAttr = eventTime.localTitle
        ? ` title="${eventTime.localTitle.replaceAll('"', "&quot;")}"`
        : "";
      const relativeTime = this.formatRelativeTime(evt.timestamp);
      const altText = `${humanizeCategory(evt.category)} on ${camName} at ${relativeTime}`;

      const story = storyFromEvent(evt);
      const storyRows = storyTimelineRows(story);
      const storySection = story
        ? `<details class="event-story">
            <summary class="event-story-summary">${escapeStoryText(story.summary || "What happened")}</summary>
            <div class="event-story-body">
              <ul class="event-story-list">
                ${storyRows
                  .map(
                    (row) =>
                      `<li class="event-story-row ${
                        row.correction ? "event-story-row-corrected" : ""
                      }">${escapeStoryText(
                        [row.time, row.action, row.entity, row.zone ? `(${row.zone})` : ""]
                          .filter(Boolean)
                          .join(" · ")
                      )}${
                        row.correction
                          ? `<span class="event-story-badge">${
                              row.correction.kind === "missed" ? "Missed" : "Marked false"
                            }</span>`
                          : ""
                      }${
                        row.correction && row.correction.note
                          ? `<span class="event-story-note">${escapeStoryText(row.correction.note)}</span>`
                          : ""
                      }</li>`
                  )
                  .join("")}
              </ul>
            </div>
          </details>`
        : "";
      const storyPlayButton = story
        ? `<button class="btn btn-sm event-story-play" type="button" data-story-play="${escapeStoryText(evt.id)}" aria-label="${escapeStoryText(
            `Play story: ${story.summary || "What happened"}`
          )}">▶ Play story</button>`
        : "";

      card.innerHTML = `
        <div class="thumb-wrap">
          <img class="event-thumb" src="${thumbUrl}" alt="${escapeStoryText(altText)}" onerror="this.src='${placeholderUrl}'" />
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
          <div class="event-summary">${escapeStoryText(evt.summary || "Motion detected")}</div>
          ${storySection}
          ${storyPlayButton}
          ${entityBadges}
          <div class="telemetry-row">
            ${provBadge}
            ${latencyChips}
          </div>
        </div>
        <div class="event-card-actions">
          <button class="btn-icon-bookmark ${isBookmarked ? "bookmarked" : ""}" title="${isBookmarked ? "Unbookmark" : "Bookmark (Protect from eviction)"}" type="button">${isBookmarked ? "★" : "☆"}</button>
          <button class="btn-icon-delete" title="Delete event" type="button">✕</button>
        </div>
      `;

      card.addEventListener("click", (e) => {
        const playStoryBtn = e.target.closest(".event-story-play");
        if (playStoryBtn) {
          e.stopPropagation();
          this.selectedEventId = evt.id;
          this.render();
          if (this.onPlayStory) {
            this.onPlayStory(evt);
          }
          return;
        }
        if (e.target.closest(".btn-icon-delete") || e.target.closest(".btn-icon-bookmark")) return;
        this.selectedEventId = evt.id;
        this.render();
        if (this.onSelectEvent) {
          this.onSelectEvent(evt);
        }
      });

      const bookmarkBtn = card.querySelector(".btn-icon-bookmark");
      if (bookmarkBtn) {
        bookmarkBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          this._handleBookmarkClick(evt, bookmarkBtn);
        });
      }

      const delBtn = card.querySelector(".btn-icon-delete");
      if (delBtn) {
        delBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          this._handleDeleteClick(evt, delBtn);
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
