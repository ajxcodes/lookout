/**
 * Advanced event search bar: text search, date presets, and threat/zone/entity
 * filters for the timeline.
 *
 * The component owns its DOM inside `#event-search-bar`. Every pure helper is
 * exported so the same literals (date maths, option tables, active-filter
 * labels) are asserted by the headless harness instead of being re-implemented
 * by it.
 */

const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;
const QUERY_DEBOUNCE_MS = 300;

/** Date presets in display order. `key` is the stable filter token. */
export const DATE_PRESET_OPTIONS = Object.freeze([
  { key: "any", label: "Any time" },
  { key: "hour", label: "Last hour" },
  { key: "day", label: "Today" },
  { key: "24h", label: "Last 24h" },
  { key: "custom", label: "Custom" },
]);

/** Minimum-threat options. An empty value means "no minimum". */
export const THREAT_OPTIONS = Object.freeze([
  { value: "", label: "Any threat" },
  { value: "1", label: "Low+" },
  { value: "2", label: "Medium+" },
  { value: "3", label: "High+" },
  { value: "4", label: "Critical" },
]);

const DATE_PRESET_LABELS = Object.freeze(
  Object.fromEntries(DATE_PRESET_OPTIONS.map((option) => [option.key, option.label])),
);

const THREAT_LABELS = Object.freeze(
  Object.fromEntries(
    THREAT_OPTIONS.filter((option) => option.value !== "").map((option) => [
      option.value,
      option.label,
    ]),
  ),
);

function toDate(value) {
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value;
  }
  if (typeof value === "string" && value.trim()) {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }
  return null;
}

/** Format a Date for a `datetime-local` input in the browser's local zone. */
function toLocalInputValue(value) {
  const date = toDate(value);
  if (!date) return "";
  const pad = (part) => String(part).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}`
  );
}

/** Normalize an arbitrary custom range, returning `null` when it is invalid. */
export function normalizeCustomRange(custom) {
  if (!custom || typeof custom !== "object") return null;
  const start = toDate(custom.start);
  const end = toDate(custom.end);
  if (!start || !end || start.getTime() >= end.getTime()) return null;
  return { start, end };
}

/**
 * Return the inclusive `{start, end}` window for a date preset.
 *
 * "Today" spans the browser-local calendar day (midnight to midnight), so its
 * width is exactly 86,400,000 ms; the window only ever excludes events older
 * than local midnight. "Custom" returns `null` until the range is valid.
 */
export function dateRangeForPreset(preset, now = new Date(), custom = null) {
  const current = toDate(now) || new Date();
  const endMs = current.getTime();
  switch (preset) {
    case "hour":
      return { start: new Date(endMs - HOUR_MS), end: new Date(endMs) };
    case "day": {
      const midnight = new Date(
        current.getFullYear(),
        current.getMonth(),
        current.getDate(),
      );
      return { start: midnight, end: new Date(midnight.getTime() + DAY_MS) };
    }
    case "24h":
      return { start: new Date(endMs - DAY_MS), end: new Date(endMs) };
    case "custom":
      return normalizeCustomRange(custom);
    default:
      return null;
  }
}

/** Human-readable labels for every active non-default filter. */
export function describeActiveFilters(filters = {}, zones = []) {
  const labels = [];
  const query = String(filters.query ?? "").trim();
  if (query) labels.push(`Search: ${query}`);

  const preset = filters.preset || "any";
  if (preset !== "any") {
    labels.push(`Date: ${DATE_PRESET_LABELS[preset] || preset}`);
  }

  const minThreat = filters.minThreat;
  if (minThreat !== null && minThreat !== undefined && minThreat !== "") {
    labels.push(`Threat: ${THREAT_LABELS[String(minThreat)] || String(minThreat)}`);
  }

  const zoneId = filters.zoneId;
  if (zoneId) {
    const zone = (Array.isArray(zones) ? zones : []).find((item) => item.id === zoneId);
    labels.push(`Zone: ${(zone && zone.name) || filters.zoneName || zoneId}`);
  }

  const entity = String(filters.entity ?? "").trim();
  if (entity) labels.push(`Entity: ${entity}`);

  return labels;
}

export class EventSearchBar {
  constructor({ container, onChange = null } = {}) {
    this.container = container || null;
    this.onChange = typeof onChange === "function" ? onChange : null;
    this.zones = [];
    this.entities = [];
    this.preset = "any";
    this._presetRange = null;
    this._debounceTimer = null;
    this.presetButtons = [];
    this.queryInput = null;
    this.threatSelect = null;
    this.zoneSelect = null;
    this.entitySelect = null;
    this.custom = null;
    this.customStart = null;
    this.customEnd = null;
    this.summary = null;
    this.error = null;
    this._buildDom();
  }

  _element(tag) {
    return document.createElement(tag);
  }

  _select(options, ariaLabel) {
    const select = this._element("select");
    select.className = "event-filter-select";
    select.setAttribute("aria-label", ariaLabel);
    this._replaceOptions(select, options);
    select.addEventListener("change", () => this._emitChange());
    return select;
  }

  _replaceOptions(select, options) {
    if (!select) return;
    select.innerHTML = "";
    options.forEach((option) => {
      const item = document.createElement("option");
      item.value = option.value;
      item.textContent = option.label;
      select.appendChild(item);
    });
  }

  /**
   * Keep a historical zone/entity filter selectable after the catalog changed.
   * The value still matches stored events even when it has no live vocabulary
   * entry, so it is preserved as an explicit unavailable option.
   */
  _ensureOption(select, value, label) {
    if (!select || !value) return;
    const options = select.options || select.children || [];
    if (Array.from(options).some((option) => option.value === value)) return;
    const item = document.createElement("option");
    item.value = value;
    item.textContent = label ? `${label} (unavailable)` : `${value} (unavailable)`;
    select.appendChild(item);
  }

  _buildDom() {
    if (!this.container) return;
    this.container.innerHTML = "";

    const row = this._element("div");
    row.className = "event-search-row";

    this.queryInput = this._element("input");
    this.queryInput.className = "event-search-input";
    this.queryInput.type = "search";
    this.queryInput.placeholder = "Search summaries, tags, zones, entities…";
    this.queryInput.setAttribute("aria-label", "Search events");
    this.queryInput.addEventListener("input", () => this._scheduleQueryEmit());
    row.appendChild(this.queryInput);

    const dates = this._element("div");
    dates.className = "event-search-dates";
    this.dates = dates;
    this.presetButtons = DATE_PRESET_OPTIONS.map((option) => {
      const button = this._element("button");
      button.className = "event-date-btn";
      button.textContent = option.label;
      button.type = "button";
      button.dataset.preset = option.key;
      button.setAttribute("aria-pressed", option.key === this.preset ? "true" : "false");
      if (option.key === this.preset) button.classList.add("active");
      button.addEventListener("click", () => this._selectPreset(option.key));
      dates.appendChild(button);
      return button;
    });
    row.appendChild(dates);

    const selects = this._element("div");
    selects.className = "event-search-selects";
    this.selects = selects;
    this.threatSelect = this._select(THREAT_OPTIONS, "Minimum threat");
    this.zoneSelect = this._select([{ value: "", label: "All zones" }], "Filter by zone");
    this.entitySelect = this._select(
      [{ value: "", label: "All entities" }],
      "Filter by entity",
    );
    selects.appendChild(this.threatSelect);
    selects.appendChild(this.zoneSelect);
    selects.appendChild(this.entitySelect);
    row.appendChild(selects);

    this.container.appendChild(row);

    this.custom = this._element("div");
    this.custom.className = "event-search-custom";
    this.custom.hidden = true;
    const startField = this._buildCustomField("From");
    const endField = this._buildCustomField("To");
    this.customStart = startField.input;
    this.customEnd = endField.input;
    this.custom.appendChild(startField.field);
    this.custom.appendChild(endField.field);
    this.container.appendChild(this.custom);

    this.summary = this._element("div");
    this.summary.className = "event-filter-summary";
    this.summary.hidden = true;
    this.container.appendChild(this.summary);

    this.error = this._element("div");
    this.error.className = "event-filter-error";
    this.error.setAttribute("role", "alert");
    this.error.hidden = true;
    this.container.appendChild(this.error);
  }

  _buildCustomField(labelText) {
    const field = this._element("div");
    field.className = "event-search-field";
    const label = this._element("label");
    label.textContent = labelText;
    const input = this._element("input");
    input.className = "input-control";
    input.type = "datetime-local";
    input.setAttribute("aria-label", `${labelText} date and time`);
    input.addEventListener("change", () => this._handleCustomChange());
    field.appendChild(label);
    field.appendChild(input);
    return { field, input };
  }

  _scheduleQueryEmit() {
    if (this._debounceTimer) clearTimeout(this._debounceTimer);
    this._debounceTimer = setTimeout(() => {
      this._debounceTimer = null;
      this._emitChange();
    }, QUERY_DEBOUNCE_MS);
  }

  _customValues() {
    return {
      start: this.customStart ? this.customStart.value : "",
      end: this.customEnd ? this.customEnd.value : "",
    };
  }

  _setError(message) {
    if (!this.error) return;
    this.error.textContent = message || "";
    this.error.hidden = !message;
  }

  _selectPreset(key) {
    this.preset = key;
    if (this.custom) this.custom.hidden = key !== "custom";
    this._syncPresetButtons();
    if (key === "custom") {
      const range = normalizeCustomRange(this._customValues());
      if (!range) {
        this._presetRange = null;
        this._setError("Choose a start and end time for the custom range.");
        this._renderSummary();
        return;
      }
      this._presetRange = range;
      this._setError("");
      this._emitChange();
      return;
    }
    this._setError("");
    this._presetRange = dateRangeForPreset(key, new Date());
    this._emitChange();
  }

  _handleCustomChange() {
    if (this.preset !== "custom") return;
    const range = normalizeCustomRange(this._customValues());
    if (!range) {
      this._presetRange = null;
      this._setError("Enter a valid range: the end must be after the start.");
      this._renderSummary();
      return;
    }
    this._presetRange = range;
    this._setError("");
    this._emitChange();
  }

  _syncPresetButtons() {
    this.presetButtons.forEach((button) => {
      const active = button.dataset.preset === this.preset;
      button.setAttribute("aria-pressed", active ? "true" : "false");
      button.classList.toggle("active", active);
    });
  }

  _emitChange() {
    // Presets are evaluated when the predicate is emitted, so the window is
    // current for the request rather than frozen at component construction.
    if (this.preset !== "custom") {
      this._presetRange = dateRangeForPreset(this.preset, new Date());
    }
    this._renderSummary();
    if (this.onChange) this.onChange(this.getFilters());
  }

  _renderSummary() {
    if (!this.summary) return;
    this.summary.innerHTML = "";
    const labels = this.activeFilterLabels();
    if (labels.length === 0) {
      this.summary.hidden = true;
      return;
    }
    this.summary.hidden = false;
    labels.forEach((label) => {
      const chip = this._element("span");
      chip.className = "event-filter-summary-chip";
      chip.textContent = label;
      this.summary.appendChild(chip);
    });
    const reset = this._element("button");
    reset.className = "btn btn-sm event-filter-reset";
    reset.textContent = "Reset filters";
    reset.type = "button";
    reset.addEventListener("click", () => this.reset());
    this.summary.appendChild(reset);
  }

  getFilters() {
    const zoneId = this.zoneSelect ? this.zoneSelect.value : "";
    const zone = this.zones.find((item) => item.id === zoneId);
    const threatValue = this.threatSelect ? this.threatSelect.value : "";
    return {
      query: this.queryInput ? String(this.queryInput.value || "").trim() : "",
      preset: this.preset,
      startTime: this._presetRange ? this._presetRange.start : null,
      endTime: this._presetRange ? this._presetRange.end : null,
      minThreat:
        threatValue === null || threatValue === undefined || threatValue === ""
          ? null
          : Number(threatValue),
      zoneId: zoneId || "",
      zoneName: zone ? zone.name : "",
      entity: this.entitySelect ? this.entitySelect.value : "",
    };
  }

  activeFilterLabels() {
    return describeActiveFilters(this.getFilters(), this.zones);
  }

  /** The at-most-24h window the density scrubber should describe. */
  histogramWindow() {
    const now = new Date();
    const nowMs = now.getTime();
    if (this.preset === "hour") {
      return { start: new Date(nowMs - HOUR_MS), end: now };
    }
    if (this.preset === "day") {
      const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const startMs = Math.max(midnight.getTime(), nowMs - DAY_MS);
      return { start: new Date(startMs), end: now };
    }
    if (this.preset === "custom" && this._presetRange) {
      const end = this._presetRange.end;
      const startMs = Math.max(this._presetRange.start.getTime(), end.getTime() - DAY_MS);
      return { start: new Date(startMs), end: end };
    }
    return { start: new Date(nowMs - DAY_MS), end: now };
  }

  setZones(zones) {
    this.zones = Array.isArray(zones) ? zones : [];
    if (!this.zoneSelect) return;
    const previous = this.zoneSelect.value;
    this._replaceOptions(this.zoneSelect, [
      { value: "", label: "All zones" },
      ...this.zones.map((zone) => ({ value: zone.id, label: zone.name })),
    ]);
    if (previous) {
      this._ensureOption(this.zoneSelect, previous, this._unavailableZoneName || "");
      this.zoneSelect.value = previous;
    }
    this._renderSummary();
  }

  setEntities(entities) {
    this.entities = Array.isArray(entities) ? entities : [];
    if (!this.entitySelect) return;
    const previous = this.entitySelect.value;
    this._replaceOptions(this.entitySelect, [
      { value: "", label: "All entities" },
      ...this.entities.map((entity) => ({
        value: entity.name,
        label: entity.emoji ? `${entity.emoji} ${entity.name}` : entity.name,
      })),
    ]);
    if (previous) {
      this._ensureOption(this.entitySelect, previous, this._unavailableEntityName || "");
      this.entitySelect.value = previous;
    }
    this._renderSummary();
  }

  /**
   * Apply a saved-search filter set to the live controls.
   *
   * Defaults to no emit so a saved search can be restored atomically before the
   * next request is built. Relative presets resolve a fresh window; a custom
   * range keeps its absolute instants and is shown in local `datetime-local`
   * values. Historical zone/entity values get an "unavailable" option so they
   * are preserved instead of silently dropped.
   */
  applyFilters(filters, { emit = false } = {}) {
    const value = filters && typeof filters === "object" ? filters : {};

    if (this.queryInput) this.queryInput.value = String(value.query ?? "");
    if (this.threatSelect) {
      this.threatSelect.value =
        value.minThreat === null || value.minThreat === undefined
          ? ""
          : String(value.minThreat);
    }

    const zoneId = String(value.zoneId || "");
    this._unavailableZoneName = String(value.zoneName || "");
    if (this.zoneSelect) {
      this._ensureOption(this.zoneSelect, zoneId, this._unavailableZoneName);
      this.zoneSelect.value = zoneId;
    }

    const entity = String(value.entity || "");
    this._unavailableEntityName = entity;
    if (this.entitySelect) {
      this._ensureOption(this.entitySelect, entity, "");
      this.entitySelect.value = entity;
    }

    const preset = DATE_PRESET_OPTIONS.some((option) => option.key === value.preset)
      ? value.preset
      : "any";
    this.preset = preset;
    if (preset === "custom") {
      const start = toDate(value.startTime);
      const end = toDate(value.endTime);
      if (start && end && start.getTime() < end.getTime()) {
        this._presetRange = { start, end };
      } else {
        this._presetRange = null;
      }
      if (this.customStart) this.customStart.value = toLocalInputValue(start);
      if (this.customEnd) this.customEnd.value = toLocalInputValue(end);
      if (this.custom) this.custom.hidden = false;
    } else {
      this._presetRange = dateRangeForPreset(preset, new Date());
      if (this.custom) this.custom.hidden = true;
    }

    this._setError("");
    this._syncPresetButtons();
    this._renderSummary();
    if (emit) this._emitChange();
  }

  reset() {
    this.preset = "any";
    this._presetRange = null;
    if (this.queryInput) this.queryInput.value = "";
    if (this.threatSelect) this.threatSelect.value = "";
    if (this.zoneSelect) this.zoneSelect.value = "";
    if (this.entitySelect) this.entitySelect.value = "";
    if (this.customStart) this.customStart.value = "";
    if (this.customEnd) this.customEnd.value = "";
    if (this.custom) this.custom.hidden = true;
    this._setError("");
    this._syncPresetButtons();
    this._renderSummary();
    this._emitChange();
  }
}
