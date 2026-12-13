/**
 * Per-camera, per-day continuous-recordings browser with bounded range export.
 *
 * The component renders every returned segment in chronological order, shows
 * gaps, keeps every control keyboard operable, and delegates playback to the
 * existing event player through `onSelectSegment`.
 */
import { apiFetch, readErrorDetail } from "../utils/api.js";
import { resolveUrl } from "../utils/url.js";
import {
  formatBytes,
  formatDuration,
  gapsBetween,
  normalizeSegments,
  summarizeDeletePlan,
  timeToIso,
  validateExportRange,
} from "../utils/recordings.js";

function todayLocal(now) {
  const date = now instanceof Date ? now : new Date(now);
  if (Number.isNaN(date.getTime())) return "";
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function shiftDay(day, delta) {
  if (!day) return day;
  const date = new Date(`${day}T12:00:00`);
  if (Number.isNaN(date.getTime())) return day;
  date.setDate(date.getDate() + delta);
  return todayLocal(date);
}

function clockLabel(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function clockValue(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export class RecordingsBrowser {
  constructor({
    container,
    fetchImpl = apiFetch,
    onSelectSegment = null,
    onCoverageChange = null,
    onMultiCamera = null,
    now = () => new Date(),
  }) {
    this.container = container;
    this.fetchImpl = fetchImpl;
    this.onSelectSegment = onSelectSegment;
    this.onCoverageChange = onCoverageChange;
    this.onMultiCamera = onMultiCamera;
    this.now = now;
    this.cameras = [];
    this.cameraId = null;
    this.day = null;
    this.payload = null;
    this.loading = false;
    this.error = null;
    this.selectedSegmentId = null;
    this.exportJob = null;
    this.exportError = null;
    this.deletePlan = null;
    this.deleteJob = null;
    this.deleteError = null;
    this._cache = new Map();
    this._seq = 0;
    this._pollTimer = null;
    this._pollCount = 0;
    this._deletePollTimer = null;
    this._deletePollCount = 0;
    this._submitDisabled = false;
  }

  _cacheKey(cameraId, day) {
    return `${cameraId || ""}|${day || ""}`;
  }

  setCameras(cameras) {
    this.cameras = Array.isArray(cameras) ? cameras.filter(Boolean) : [];
    if (!this.cameraId || !this.cameras.some((cam) => cam.id === this.cameraId)) {
      this.cameraId = this.cameras.length > 0 ? this.cameras[0].id : null;
    }
    this.render();
  }

  setCamera(cameraId) {
    const next = cameraId || null;
    if (next === this.cameraId) return;
    this.cameraId = next;
    this.selectedSegmentId = null;
    this.payload = null;
    this.exportJob = null;
    this.exportError = null;
    this._stopPolling();
    this._clearDeleteState();
    // Clear the lane synchronously so the previous camera's footage never lingers.
    if (this.onCoverageChange) this.onCoverageChange(null);
    this.reload();
  }

  setDay(day) {
    if (typeof day !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return;
    if (day === this.day) return;
    this.day = day;
    this.selectedSegmentId = null;
    this.exportJob = null;
    this.exportError = null;
    this._stopPolling();
    this._clearDeleteState();
    this.reload();
  }

  getCached(cameraId, day) {
    return this._cache.get(this._cacheKey(cameraId, day)) || null;
  }

  refreshCoverage(cameraId) {
    if (!cameraId || cameraId === this.cameraId) {
      this.reload();
      return;
    }
    this.setCamera(cameraId);
  }

  setSelectedSegment(segmentId) {
    this.selectedSegmentId = segmentId || null;
    this.render();
  }

  /** Deep links: select a camera/day and wait for exactly one reload. */
  async openDay(cameraId, day) {
    if (cameraId) this.cameraId = cameraId;
    if (typeof day === "string" && /^\d{4}-\d{2}-\d{2}$/.test(day)) this.day = day;
    this.selectedSegmentId = null;
    this.exportJob = null;
    this.exportError = null;
    this._stopPolling();
    this._clearDeleteState();
    await this.reload();
  }

  /** Find a rendered segment by its path (or media URI) and select it. */
  selectSegmentByPath(path) {
    if (!path) return null;
    const segments = normalizeSegments(this.payload);
    const found = segments.find(
      (segment) => segment.path === path || segment.media_uri === path,
    ) || null;
    if (found) this.setSelectedSegment(found.path);
    return found;
  }

  applyExportStatus(job) {
    if (!job) return;
    this.exportJob = job;
    this.exportError = null;
    this.render();
  }

  applyDeletePreview(plan) {
    this.deletePlan = plan || null;
    this.deleteJob = null;
    this.deleteError = null;
    this.render();
  }

  applyDeleteStatus(job) {
    this.deleteJob = job || null;
    this.render();
  }

  _stopPolling() {
    if (this._pollTimer !== null && typeof globalThis.clearTimeout === "function") {
      globalThis.clearTimeout(this._pollTimer);
    }
    this._pollTimer = null;
    this._pollCount = 0;
  }

  _stopDeletePolling() {
    if (
      this._deletePollTimer !== null &&
      typeof globalThis.clearTimeout === "function"
    ) {
      globalThis.clearTimeout(this._deletePollTimer);
    }
    this._deletePollTimer = null;
    this._deletePollCount = 0;
  }

  _clearDeleteState() {
    this._stopDeletePolling();
    this.deletePlan = null;
    this.deleteJob = null;
    this.deleteError = null;
  }

  async reload() {
    if (!this.cameraId) {
      this.payload = null;
      this.loading = false;
      this.error = null;
      this.render();
      if (this.onCoverageChange) this.onCoverageChange(null);
      return;
    }
    if (!this.day) this.day = todayLocal(this.now());
    const cameraId = this.cameraId;
    const day = this.day;
    const seq = this._seq + 1;
    this._seq = seq;
    this.loading = true;
    this.error = null;
    this.render();
    const params = new URLSearchParams({ camera_id: cameraId, date: day });
    try {
      const response = await this.fetchImpl(
        `/api/recordings/segments?${params.toString()}`,
      );
      if (seq !== this._seq) return;
      if (!response || !response.ok) {
        this.error = response ? await readErrorDetail(response) : "";
        this.payload = null;
        this.loading = false;
        this.render();
        if (this.onCoverageChange) this.onCoverageChange(null);
        return;
      }
      const payload = await response.json();
      if (seq !== this._seq) return;
      this.payload = payload;
      this.loading = false;
      this.error = null;
      this._cache.set(this._cacheKey(cameraId, day), payload);
      this.render();
      if (this.onCoverageChange) {
        const segments = normalizeSegments(payload);
        this.onCoverageChange(segments.length > 0 ? payload : null);
      }
    } catch (_error) {
      if (seq !== this._seq) return;
      this.error = "Couldn't load continuous recordings";
      this.payload = null;
      this.loading = false;
      this.render();
      if (this.onCoverageChange) this.onCoverageChange(null);
    }
  }

  _cameraName(cameraId) {
    const cam = this.cameras.find((item) => item.id === cameraId);
    return (cam && (cam.name || cam.id)) || cameraId || "Camera";
  }

  _newElement(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  _renderToolbar() {
    const toolbar = this._newElement("div");
    toolbar.classList.add("recordings-toolbar");
    const select = document.createElement("select");
    select.id = "recordings-camera";
    select.className = "input-control";
    select.setAttribute("aria-label", "Continuous recordings camera");
    this.cameras.forEach((cam) => {
      const option = document.createElement("option");
      option.value = cam.id;
      option.textContent = cam.name || cam.id;
      select.appendChild(option);
    });
    select.value = this.cameraId || "";
    select.addEventListener("change", () => this.setCamera(select.value));

    const dayRow = this._newElement("div");
    dayRow.classList.add("recordings-day-row");
    const previous = this._newElement("button", "btn btn-sm", "‹");
    previous.type = "button";
    previous.dataset.icon = "‹";
    previous.setAttribute("aria-label", "Previous day");
    previous.addEventListener("click", () => this.setDay(shiftDay(this.day, -1)));
    const dayInput = document.createElement("input");
    dayInput.type = "date";
    dayInput.id = "recordings-day";
    dayInput.className = "input-control";
    dayInput.setAttribute("aria-label", "Continuous recordings day");
    dayInput.value = this.day || todayLocal(this.now());
    dayInput.addEventListener("change", () => this.setDay(dayInput.value));
    const next = this._newElement("button", "btn btn-sm", "›");
    next.type = "button";
    next.dataset.icon = "›";
    next.setAttribute("aria-label", "Next day");
    next.addEventListener("click", () => this.setDay(shiftDay(this.day, 1)));
    dayRow.appendChild(previous);
    dayRow.appendChild(dayInput);
    dayRow.appendChild(next);

    toolbar.appendChild(select);
    toolbar.appendChild(dayRow);

    const multiCamera = this._newElement("button", "btn btn-sm", "Sync review");
    multiCamera.type = "button";
    // Stable entry-point hook for the review dialog: id="recordings-multicam-btn".
    multiCamera.id = "recordings-multicam-btn";
    multiCamera.setAttribute("aria-label", "Open synchronized multi-camera review");
    multiCamera.addEventListener("click", () => {
      if (this.onMultiCamera) this.onMultiCamera();
    });
    toolbar.appendChild(multiCamera);
    return toolbar;
  }

  _renderStatus(recording) {
    let message = "";
    if (this.loading) message = "Loading continuous recordings…";
    else if (this.error) message = "Couldn't load continuous recordings";
    else if (recording && recording.state === "recording") message = "Recording in progress";
    else if (this.payload) message = `${this._cameraName(this.cameraId)} · ${this.day || ""}`;
    const status = this._newElement("p");
    status.classList.add("recordings-status");
    status.textContent = message;
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    return status;
  }

  _renderEmpty(recording) {
    if (!this.payload) return null;
    let message = "";
    if (recording && recording.supported === false) {
      message = "Continuous recording isn't supported for this camera";
    } else if (normalizeSegments(this.payload).length > 0) {
      return null;
    } else if (recording && recording.enabled === false) {
      message = "Continuous recording is off for this camera";
    } else {
      message = `No continuous recordings for ${this.day || "this day"}`;
    }
    const empty = this._newElement("div");
    empty.classList.add("recordings-empty");
    const primary = this._newElement("p", "", message);
    empty.appendChild(primary);
    if (recording && recording.supported === false && recording.reason) {
      empty.appendChild(this._newElement("p", "", recording.reason));
    }
    return empty;
  }

  _renderList(segments) {
    const list = document.createElement("ul");
    list.classList.add("recordings-list");
    const gaps = gapsBetween(segments);
    const all = segments.map((segment) => ({ kind: "segment", segment }));
    gaps.forEach((gap) => all.push({ kind: "gap", gap }));
    all.sort((a, b) => {
      const aStart = a.kind === "segment" ? a.segment.startMs : a.gap.startMs;
      const bStart = b.kind === "segment" ? b.segment.startMs : b.gap.startMs;
      return aStart - bStart;
    });

    all.forEach((row) => {
      const item = document.createElement("li");
      if (row.kind === "gap") {
        item.classList.add("recording-gap");
        item.textContent = `No recording · ${clockLabel(row.gap.start)} – ${clockLabel(row.gap.end)}`;
        list.appendChild(item);
        return;
      }
      const segment = row.segment;
      const button = document.createElement("button");
      button.type = "button";
      button.classList.add("recording-segment");
      button.dataset.segmentId = segment.path;
      button.classList.toggle("is-selected", segment.path === this.selectedSegmentId);
      button.setAttribute("aria-pressed", String(segment.path === this.selectedSegmentId));
      const time = this._newElement("span");
      time.classList.add("recording-segment-time");
      time.textContent = `${clockLabel(segment.start)} – ${clockLabel(segment.end)}`;
      const meta = this._newElement("span");
      meta.classList.add("recording-segment-meta");
      meta.textContent = `${formatDuration(segment.duration)} · ${formatBytes(segment.size)}`;
      button.appendChild(time);
      button.appendChild(meta);
      button.addEventListener("click", () => {
        if (this.onSelectSegment) this.onSelectSegment(segment);
      });
      item.appendChild(button);
      list.appendChild(item);
    });
    return list;
  }

  _renderExport(segments) {
    if (!segments.length) return null;
    const form = this._newElement("div");
    form.classList.add("recordings-export");
    const heading = this._newElement("p", "", "Export a range");
    form.appendChild(heading);

    const fields = this._newElement("div");
    fields.classList.add("recordings-export-fields");
    const startInput = document.createElement("input");
    startInput.type = "time";
    startInput.step = "1";
    startInput.id = "recordings-export-start";
    startInput.className = "input-control";
    startInput.setAttribute("aria-label", "Export start time");
    startInput.value = clockValue(segments[0].start);
    const endInput = document.createElement("input");
    endInput.type = "time";
    endInput.step = "1";
    endInput.id = "recordings-export-end";
    endInput.className = "input-control";
    endInput.setAttribute("aria-label", "Export end time");
    endInput.value = clockValue(segments[segments.length - 1].end);
    const button = this._newElement("button", "btn btn-sm", "Export");
    button.type = "button";
    button.id = "recordings-export-btn";
    button.disabled = Boolean(
      this._submitDisabled || (this.exportJob && this.exportJob.state === "running"),
    );
    button.addEventListener("click", () =>
      this._submitExport(startInput.value, endInput.value),
    );
    fields.appendChild(startInput);
    fields.appendChild(endInput);
    fields.appendChild(button);
    form.appendChild(fields);

    const status = this._newElement("p");
    status.classList.add("recordings-export-status");
    status.id = "recordings-export-status";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    let message = "";
    if (this.exportError) {
      message = this.exportError;
      status.classList.add("is-error");
    } else if (this.exportJob) {
      if (this.exportJob.state === "running") message = "Preparing export…";
      else if (this.exportJob.state === "ready") message = "Export ready";
      else if (this.exportJob.state === "failed") {
        message = this.exportJob.detail || this.exportJob.error || "Export failed";
        status.classList.add("is-error");
      } else if (this.exportJob.state === "expired") {
        message = "This export expired and was removed by retention";
      }
    }
    status.textContent = message;
    form.appendChild(status);

    if (
      this.exportJob &&
      this.exportJob.state === "ready" &&
      (this.exportJob.download_url || this.exportJob.media_uri)
    ) {
      const link = document.createElement("a");
      link.classList.add("recordings-export-download");
      link.href = resolveUrl(this.exportJob.download_url || this.exportJob.media_uri);
      link.download = this.exportJob.filename || "export.mp4";
      link.textContent = "Download export";
      form.appendChild(link);
    }
    return form;
  }

  _renderDelete(segments) {
    if (!this.payload || !this.cameraId) return null;
    const block = this._newElement("div");
    block.classList.add("recordings-delete");
    const heading = this._newElement("p", "", "Manage media");
    block.appendChild(heading);

    const fields = this._newElement("div");
    fields.classList.add("recordings-delete-fields");
    const startInput = document.createElement("input");
    startInput.type = "time";
    startInput.step = "1";
    startInput.id = "recordings-delete-start";
    startInput.className = "input-control";
    startInput.setAttribute("aria-label", "Delete range start time");
    startInput.value = segments.length ? clockValue(segments[0].start) : "00:00:00";
    const endInput = document.createElement("input");
    endInput.type = "time";
    endInput.step = "1";
    endInput.id = "recordings-delete-end";
    endInput.className = "input-control";
    endInput.setAttribute("aria-label", "Delete range end time");
    endInput.value = segments.length
      ? clockValue(segments[segments.length - 1].end)
      : "23:59:59";

    const include = document.createElement("input");
    include.type = "checkbox";
    include.id = "recordings-delete-include-exports";
    include.checked = true;
    const includeLabel = this._newElement("label", "", "Include finished exports");
    includeLabel.appendChild(include);

    const mode = document.createElement("select");
    mode.id = "recordings-delete-mode";
    mode.className = "input-control";
    mode.setAttribute("aria-label", "Delete or archive mode");
    const deleteOption = document.createElement("option");
    deleteOption.value = "delete";
    deleteOption.textContent = "Delete permanently";
    const archiveOption = document.createElement("option");
    archiveOption.value = "archive";
    archiveOption.textContent = "Move to trash";
    mode.appendChild(deleteOption);
    mode.appendChild(archiveOption);

    const preview = this._newElement("button", "btn btn-sm", "Preview");
    preview.type = "button";
    preview.id = "recordings-delete-preview-btn";
    preview.addEventListener("click", () =>
      this._previewDelete(startInput.value, endInput.value, include.checked),
    );
    const confirm = this._newElement("button", "btn btn-sm", "Confirm");
    confirm.type = "button";
    confirm.id = "recordings-delete-confirm-btn";
    confirm.disabled = !this.deletePlan || Boolean(
      this.deleteJob && this.deleteJob.state === "running",
    );
    confirm.addEventListener("click", () =>
      this._confirmDelete(mode.value),
    );

    fields.appendChild(startInput);
    fields.appendChild(endInput);
    fields.appendChild(includeLabel);
    fields.appendChild(mode);
    fields.appendChild(preview);
    fields.appendChild(confirm);
    block.appendChild(fields);

    const summary = this._newElement("p");
    summary.classList.add("recordings-delete-summary");
    summary.textContent = this.deletePlan
      ? `${this._cameraName(this.cameraId)} · ${this.day || ""} ` +
        `${clockLabel(this.deletePlan.start)} – ${clockLabel(this.deletePlan.end)} — ` +
        summarizeDeletePlan(this.deletePlan).text
      : "Preview a range to see exactly what will be removed.";
    block.appendChild(summary);

    const status = this._newElement("p");
    status.classList.add("recordings-delete-status");
    // The status region is exposed with id="recordings-delete-status" and aria-live="polite".
    status.id = "recordings-delete-status";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    let message = "";
    const job = this.deleteJob;
    if (this.deleteError) {
      message = this.deleteError;
      status.classList.add("is-error");
    } else if (job) {
      if (job.state === "running") {
        const verb = job.mode === "archive" ? "Moving to trash" : "Deleting";
        message = `${verb} ${job.processed || 0} of ${job.total || 0}…`;
      } else if (job.state === "completed") {
        const result = job.result || {};
        const deleted = result.deleted || {};
        const archived = result.archived || {};
        const skipped = (result.skipped || []).length;
        const segmentsDone = Number(deleted.segments || archived.segments || 0);
        const exportsDone = Number(deleted.exports || archived.exports || 0);
        const bytes = Number(deleted.bytes || archived.bytes || 0);
        const verb = job.mode === "archive" ? "Moved to trash" : "Deleted";
        message =
          `${verb} ${segmentsDone} segment(s) and ${exportsDone} export(s) ` +
          `(${formatBytes(bytes)}), skipped ${skipped}. ` +
          "Event clips were not touched.";
      } else if (job.state === "failed") {
        message = job.error || "Delete failed";
        status.classList.add("is-error");
      }
    } else if (this.deletePlan) {
      message = "Ready to confirm; press Confirm to start.";
    }
    status.textContent = message;
    block.appendChild(status);
    return block;
  }

  _deleteRangeIso(startValue, endValue) {
    const dayStart = (this.payload && this.payload.day_start) || `${this.day}T00:00:00`;
    const startIso = timeToIso(dayStart, startValue);
    const endIso = timeToIso(dayStart, endValue);
    return { startIso, endIso };
  }

  async _previewDelete(startValue, endValue, includeExports) {
    if (!this.cameraId) return;
    const { startIso, endIso } = this._deleteRangeIso(startValue, endValue);
    if (!startIso || !endIso || new Date(endIso) <= new Date(startIso)) {
      this.deleteError = "Choose a valid start and end time";
      this.deletePlan = null;
      this.render();
      return;
    }
    this.deleteError = null;
    this.deleteJob = null;
    const params = new URLSearchParams({
      camera_id: this.cameraId,
      start: startIso,
      end: endIso,
      include_exports: includeExports ? "true" : "false",
    });
    try {
      const response = await this.fetchImpl(
        `/api/recordings/delete/preview?${params.toString()}`,
      );
      if (!response || !response.ok) {
        this.deleteError =
          (response ? await readErrorDetail(response) : "") ||
          "Couldn't preview delete";
        this.deletePlan = null;
        this.render();
        return;
      }
      this.applyDeletePreview(await response.json());
    } catch (_error) {
      this.deleteError = "Couldn't preview delete";
      this.deletePlan = null;
      this.render();
    }
  }

  async _confirmDelete(mode) {
    if (!this.deletePlan || !this.cameraId) return;
    this.deleteError = null;
    this.deleteJob = { state: "running", mode, processed: 0, total: this.deletePlan.totals ? this.deletePlan.totals.files : 0 };
    this.render();
    try {
      const response = await this.fetchImpl("/api/recordings/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          camera_id: this.cameraId,
          start: this.deletePlan.start,
          end: this.deletePlan.end,
          mode,
          include_exports: Boolean(this.deletePlan.include_exports),
          confirm: true,
          expected_digest: this.deletePlan.digest,
        }),
      });
      if (!response || !response.ok) {
        this.deleteError =
          (response ? await readErrorDetail(response) : "") ||
          "Delete failed";
        this.deleteJob = null;
        this.render();
        return;
      }
      const job = await response.json();
      this.deleteJob = { ...job, mode };
      this._deletePollCount = 0;
      this.render();
      if (job.status_url) this._scheduleDeletePoll(job.status_url);
    } catch (_error) {
      this.deleteError = "Delete failed";
      this.deleteJob = null;
      this.render();
    }
  }

  _scheduleDeletePoll(statusUrl) {
    if (this._deletePollCount >= 600) return;
    if (typeof globalThis.setTimeout !== "function") return;
    this._deletePollTimer = globalThis.setTimeout(async () => {
      this._deletePollCount += 1;
      try {
        const response = await this.fetchImpl(statusUrl);
        if (response && response.ok) {
          const job = await response.json();
          const mode = this.deleteJob ? this.deleteJob.mode : "delete";
          this.deleteJob = { ...job, mode };
          if (job && job.state === "running") {
            this.render();
            this._scheduleDeletePoll(statusUrl);
            return;
          }
          this.render();
          if (job && job.state === "completed") {
            if (this.onCoverageChange) this.onCoverageChange(null);
            await this.reload();
          }
          return;
        }
      } catch (_error) {
        this.deleteError = "Delete failed";
      }
      this.render();
    }, 1000);
  }

  render() {
    if (!this.container) return;
    this.container.innerHTML = "";
    const wrap = this._newElement("div");
    wrap.classList.add("recordings-browser");
    wrap.appendChild(this._renderToolbar());

    const recording = this.payload ? this.payload.recording : null;
    wrap.appendChild(this._renderStatus(recording));

    const segments = this.payload ? normalizeSegments(this.payload) : [];
    const empty = this._renderEmpty(recording);
    if (empty) wrap.appendChild(empty);
    if (segments.length > 0) wrap.appendChild(this._renderList(segments));
    const exportForm = this._renderExport(segments);
    if (exportForm) wrap.appendChild(exportForm);
    const deleteBlock = this._renderDelete(segments);
    if (deleteBlock) wrap.appendChild(deleteBlock);

    this.container.appendChild(wrap);
  }

  async _submitExport(startValue, endValue) {
    if (!this.payload || !this.cameraId) return;
    const dayStart = this.payload.day_start || `${this.day}T00:00:00`;
    const startIso = timeToIso(dayStart, startValue);
    const endIso = timeToIso(dayStart, endValue);
    const startMs = startIso ? new Date(startIso).getTime() : NaN;
    const endMs = endIso ? new Date(endIso).getTime() : NaN;
    const maxRangeSeconds = this.payload.export
      ? this.payload.export.max_range_seconds
      : null;
    const validation = validateExportRange({ startMs, endMs, maxRangeSeconds });
    if (!validation.ok) {
      this.exportError = validation.reason;
      this.render();
      return;
    }

    this.exportError = null;
    this.exportJob = { state: "running" };
    this.render();
    try {
      const response = await this.fetchImpl("/api/recordings/exports", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          camera_id: this.cameraId,
          start: startIso,
          end: endIso,
        }),
      });
      if (!response || !response.ok) {
        this.exportError =
          (response ? await readErrorDetail(response) : "") || "Export failed";
        this.exportJob = null;
        this.render();
        return;
      }
      const job = await response.json();
      this.applyExportStatus(job);
      if (job && job.state === "running" && job.status_url) {
        this._pollCount = 0;
        this._schedulePoll(job.status_url);
      }
    } catch (_error) {
      this.exportError = "Export failed";
      this.exportJob = null;
      this.render();
    }
  }

  _schedulePoll(statusUrl) {
    if (this._pollCount >= 600) return;
    if (typeof globalThis.setTimeout !== "function") return;
    this._pollTimer = globalThis.setTimeout(async () => {
      this._pollCount += 1;
      try {
        const response = await this.fetchImpl(statusUrl);
        if (response && response.ok) {
          const job = await response.json();
          this.exportJob = job;
          this.exportError = null;
          if (job && job.state === "running") {
            this.render();
            this._schedulePoll(statusUrl);
            return;
          }
          this.render();
          return;
        }
      } catch (_error) {
        this.exportError = "Export failed";
        this.exportJob = null;
      }
      this.render();
    }, 1000);
  }
}
