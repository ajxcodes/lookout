/**
 * 24-Hour continuous visual scrubber timeline bar with heatmap density.
 */
import { resolveUrl } from "../utils/url.js";
import {
  coverageBuckets,
  coverageSeconds,
  formatCoverageDuration,
} from "../utils/coverage.js";

export class TimelineScrubber {
  constructor({ container, onTimeSelect }) {
    this.container = container;
    this.onTimeSelect = onTimeSelect;
    this.events = [];
    this.total = 0; // server total when known; falls back to the loaded count
    this.histogram = null; // server-side density for the whole filtered window
    this.bucketCount = 48; // 30-minute buckets across 24h
    this.playheadPosition = 0; // 0 to 1
    this.coverage = null; // read-only SD coverage snapshot for the focused camera
    this.loading = false; // first-page request is in flight
    this.hasLoaded = false; // at least one settled data response has been applied
    this.loadError = null; // first-page failure; takes priority over an empty label
    this.emptyLabel = ""; // explicit empty reason (e.g. no camera selected)
  }

  // One-argument callers (e.g. the SSE path) keep working via opts = {}.
  setEvents(events, opts = {}) {
    this.events = events || [];
    this.total = Number.isFinite(opts.total) ? opts.total : this.events.length;
    const histogram = opts.histogram;
    this.histogram =
      histogram && Array.isArray(histogram.buckets) && histogram.buckets.length > 0
        ? histogram
        : null;
    this.hasLoaded = true;
    this.loadError = null;
    this.emptyLabel = "";
    if (opts.loading === false) {
      this.loading = false;
    }
    this.render();
  }

  setCoverage(coverage) {
    const next = coverage && coverage.supported ? coverage : null;
    if (next === this.coverage) return;
    this.coverage = next;
    this.render();
  }

  /** State-only loading exit: the caller renders through setEvents next. */
  clearLoading() {
    this.loading = false;
    this.loadError = null;
    this.emptyLabel = "";
  }

  setLoading(value) {
    const next = Boolean(value);
    if (next) {
      this.loadError = null;
      this.emptyLabel = "";
    }
    this.loading = next;
    this.render();
  }

  setError(message) {
    this.loading = false;
    this.hasLoaded = true;
    this.loadError = message || "Events unavailable";
    this.emptyLabel = "";
    this.render();
  }

  setEmpty(message) {
    this.loading = false;
    this.hasLoaded = true;
    this.loadError = null;
    this.emptyLabel = message || "No events";
    this.events = [];
    this.total = 0;
    this.histogram = null;
    this.render();
  }

  render() {
    if (!this.container) return;
    const hadFocus =
      typeof document !== "undefined" &&
      Boolean(document.activeElement) &&
      this.container.contains(document.activeElement);
    this.container.innerHTML = "";

    const scrubberWrap = document.createElement("div");
    scrubberWrap.className = "timeline-scrubber";

    const isLoading = this.loading || !this.hasLoaded;
    const loaded = this.events.length;
    const total = Number.isFinite(this.total) ? this.total : loaded;
    let countLabel;
    if (isLoading) {
      countLabel = "Loading events…";
    } else if (this.loadError) {
      countLabel = this.loadError;
    } else if (this.emptyLabel) {
      countLabel = this.emptyLabel;
    } else {
      countLabel = total > loaded
        ? `${loaded} of ${total.toLocaleString()} events`
        : `${loaded} events`;
    }

    // Density window: the server histogram owns its own start/end, so the
    // density and the hover-time mapping describe the filtered range rather
    // than the last 24h of whatever rows happen to be loaded.
    const histogram = this.histogram;
    const now = new Date();
    const windowStart = histogram
      ? new Date(histogram.start)
      : new Date(now.getTime() - 24 * 60 * 60 * 1000);
    const windowEnd = histogram ? new Date(histogram.end) : now;
    const windowMs = Math.max(1, windowEnd.getTime() - windowStart.getTime());
    const windowHours = windowMs / (60 * 60 * 1000);
    const windowLabel =
      windowHours >= 23.5 ? "24-Hour Continuous Scrubber" : "Event Density Scrubber";

    const header = document.createElement("div");
    header.className = "scrubber-header";
    header.innerHTML = `
      <span>${windowLabel}</span>
      <span>${countLabel}</span>
    `;
    scrubberWrap.appendChild(header);

    // Pending and error states render a non-interactive skeleton track. It is
    // an indeterminate progressbar, not a slider: without a settled data range
    // there is no valid aria-valuenow/min/max, so the slider role, tooltip and
    // key handlers are only installed once a real response has settled.
    if (isLoading || this.loadError) {
      const pendingTrack = document.createElement("div");
      pendingTrack.className = "scrubber-track-container";
      pendingTrack.setAttribute("role", "progressbar");
      pendingTrack.setAttribute("aria-disabled", "true");
      pendingTrack.tabIndex = 0;
      if (isLoading) {
        pendingTrack.setAttribute("aria-busy", "true");
        pendingTrack.setAttribute("aria-label", "Loading event timeline");
      } else {
        pendingTrack.setAttribute("aria-label", "Event timeline unavailable");
      }
      for (let i = 0; i < this.bucketCount; i++) {
        const segment = document.createElement("div");
        segment.className = "heat-segment";
        pendingTrack.appendChild(segment);
      }
      scrubberWrap.appendChild(pendingTrack);
      this.container.appendChild(scrubberWrap);
      if (hadFocus && typeof pendingTrack.focus === "function") {
        pendingTrack.focus();
      }
      return;
    }

    const trackContainer = document.createElement("div");
    trackContainer.className = "scrubber-track-container";
    trackContainer.setAttribute("role", "slider");
    trackContainer.tabIndex = 0;
    trackContainer.setAttribute("aria-label", "Event timeline scrubber");
    trackContainer.setAttribute("aria-valuemin", "0");
    trackContainer.setAttribute("aria-valuemax", "100");

    let buckets;
    if (histogram) {
      buckets = histogram.buckets.map((bucket) => Number(bucket.count) || 0);
    } else {
      buckets = new Array(this.bucketCount).fill(0);
      this.events.forEach((evt) => {
        const frac = (new Date(evt.timestamp).getTime() - windowStart.getTime()) / windowMs;
        if (frac >= 0 && frac <= 1) {
          const idx = Math.min(this.bucketCount - 1, Math.floor(frac * this.bucketCount));
          buckets[idx]++;
        }
      });
    }

    const maxCount = Math.max(1, ...buckets);

    buckets.forEach((count, i) => {
      const seg = document.createElement("div");
      seg.className = "heat-segment";
      const density = count / maxCount;
      if (count > 0) {
        const alpha = Math.max(0.25, density);
        seg.style.backgroundColor = `rgba(59, 130, 246, ${alpha})`;
      } else {
        seg.style.backgroundColor = "transparent";
      }
      seg.title = `${count} event(s)`;
      trackContainer.appendChild(seg);
    });

    // Playhead line
    const playhead = document.createElement("div");
    playhead.className = "scrubber-playhead";
    playhead.style.left = `${this.playheadPosition * 100}%`;
    trackContainer.appendChild(playhead);

    // Hover tooltip
    const tooltip = document.createElement("div");
    tooltip.className = "scrubber-preview-tooltip";
    scrubberWrap.appendChild(tooltip);

    // Track interactions. Mouse and keyboard share one selection path so the
    // playhead, ARIA value and onTimeSelect callback can never disagree.
    const timeAtFraction = (fraction) =>
      new Date(windowStart.getTime() + fraction * windowMs);
    const timeLabel = (targetTime) => {
      const label = targetTime.toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      });
      return label || targetTime.toISOString();
    };
    const syncValue = (fraction) => {
      const targetTime = timeAtFraction(fraction);
      trackContainer.setAttribute("aria-valuenow", String(Math.round(fraction * 100)));
      trackContainer.setAttribute("aria-valuetext", timeLabel(targetTime));
      return targetTime;
    };
    const selectFraction = (fraction, { focus = false } = {}) => {
      const numeric = Number.isFinite(fraction) ? fraction : 0;
      const clamped = Math.max(0, Math.min(1, numeric));
      this.playheadPosition = clamped;
      playhead.style.left = `${clamped * 100}%`;
      const targetTime = syncValue(clamped);
      if (focus && typeof trackContainer.focus === "function") {
        trackContainer.focus();
      }
      if (this.onTimeSelect) {
        this.onTimeSelect(targetTime);
      }
    };

    syncValue(this.playheadPosition);

    trackContainer.addEventListener("mousemove", (e) => {
      const rect = trackContainer.getBoundingClientRect();
      const x = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
      const frac = x / rect.width;

      tooltip.style.display = "flex";
      tooltip.style.left = `${x + rect.left - scrubberWrap.getBoundingClientRect().left}px`;

      const targetTime = new Date(windowStart.getTime() + frac * windowMs);
      const timeStr = targetTime.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

      // Find closest event
      let closest = null;
      let minDiff = Infinity;
      this.events.forEach((evt) => {
        const d = Math.abs(new Date(evt.timestamp).getTime() - targetTime.getTime());
        if (d < minDiff) {
          minDiff = d;
          closest = evt;
        }
      });

      if (closest) {
        const rawThumb = closest.snapshot_uri || `/media/${closest.camera_id}/${closest.id}.jpg`;
        const thumbUrl = resolveUrl(rawThumb);
        tooltip.innerHTML = `
          <img src="${thumbUrl}" alt="Preview" />
          <span>${closest.summary || "Event"} at ${timeStr}</span>
        `;
      } else {
        tooltip.innerHTML = `<span>${timeStr} (No events)</span>`;
      }
    });

    trackContainer.addEventListener("mouseleave", () => {
      tooltip.style.display = "none";
    });

    trackContainer.addEventListener("click", (e) => {
      const rect = trackContainer.getBoundingClientRect();
      const width = rect.width || 1;
      const x = Math.max(0, Math.min(width, e.clientX - rect.left));
      selectFraction(x / width);
    });

    trackContainer.addEventListener("keydown", (e) => {
      const step = 1 / this.bucketCount;
      let next = null;
      if (e.key === "ArrowRight" || e.key === "ArrowUp") {
        next = this.playheadPosition + step;
      } else if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
        next = this.playheadPosition - step;
      } else if (e.key === "PageUp") {
        next = this.playheadPosition + step * (this.bucketCount / 8);
      } else if (e.key === "PageDown") {
        next = this.playheadPosition - step * (this.bucketCount / 8);
      } else if (e.key === "Home") {
        next = 0;
      } else if (e.key === "End") {
        next = 1;
      } else {
        return;
      }
      e.preventDefault();
      selectFraction(next);
    });

    scrubberWrap.appendChild(trackContainer);

    // Read-only SD coverage lane. It is derived state: no click handler and
    // no media control lives here, so the scrubber's interactions are
    // untouched (segments are pointer-events: none in CSS).
    if (this.coverage && this.coverage.supported) {
      const lane = document.createElement("div");
      lane.className = "sd-coverage-lane";

      const laneStart = new Date(this.coverage.start).getTime();
      const laneEnd = new Date(this.coverage.end).getTime();
      const seconds = coverageSeconds(this.coverage.intervals);
      const summary = formatCoverageDuration(seconds);
      const cameraName = this.coverage.cameraName || "Camera";

      const laneHeader = document.createElement("div");
      laneHeader.className = "sd-coverage-header";
      laneHeader.innerHTML = `
        <span>SD coverage · ${cameraName}</span>
        <span>${summary}</span>
      `;
      lane.setAttribute("aria-label", `SD coverage for ${cameraName}: ${summary}`);
      lane.appendChild(laneHeader);

      const laneTrack = document.createElement("div");
      laneTrack.className = "sd-coverage-track";
      coverageBuckets(
        this.coverage.intervals,
        laneStart,
        laneEnd,
        this.bucketCount,
      ).forEach((fraction) => {
        const segment = document.createElement("div");
        segment.className = "sd-coverage-segment";
        segment.style.opacity = `${fraction > 0 ? Math.max(0.25, fraction) : 0}`;
        segment.title =
          fraction > 0
            ? `${Math.round(fraction * 100)}% recorded`
            : "No recording";
        laneTrack.appendChild(segment);
      });
      lane.appendChild(laneTrack);
      scrubberWrap.appendChild(lane);
    }

    this.container.appendChild(scrubberWrap);
    if (hadFocus && typeof trackContainer.focus === "function") {
      trackContainer.focus();
    }
  }
}
