/**
 * Searchable Cameras menu: one header-anchored popover with checkbox rows in
 * Grid mode, radio rows in Focus mode, and select-all / select-none actions.
 *
 * The switcher owns selection and focus state; this component only renders it
 * and forwards activation back through the callbacks it was given.
 */

import {
  cameraHealthState,
  cameraHealthTitle,
  formatCameraAge,
} from "./camera-health.js";

function providerSlug(cam) {
  const raw =
    cam.provider_badge ||
    (cam.camera_type === "ring" ? "ring" : cam.camera_type === "wyze" ? "wyze" : "generic");
  return String(raw).toLowerCase();
}

function streamModeSlug(cam) {
  return cam.stream_mode || (providerSlug(cam) === "ring" ? "on_demand" : "live_rtc");
}

export function providerLabel(cam) {
  const provider = providerSlug(cam);
  return provider.charAt(0).toUpperCase() + provider.slice(1);
}

export function streamLabel(cam) {
  return streamModeSlug(cam) === "live_rtc" ? "Live RTC" : "On-Demand";
}

/**
 * Shared chip/menu detail string. Provider, stream mode, server-side count,
 * paused state, and health age all stay reachable without widening the chip.
 */
export function cameraDetailTitle(cam, count) {
  const events = Number(count) || 0;
  const parts = [providerLabel(cam), streamLabel(cam), `${events} events`];
  if (cam.enabled === false) parts.push("paused");
  if (cam.health && typeof cam.health === "object") {
    parts.push(formatCameraAge(cam.health.last_event_age_seconds));
  }
  return parts.join(" · ");
}

/** Case-insensitive match over the camera name, id, and location. */
export function filterCameras(cameras, query) {
  const needle = String(query || "")
    .trim()
    .toLowerCase();
  if (!needle) return cameras.slice();
  return cameras.filter((cam) =>
    [cam.name, cam.id, cam.location]
      .filter((value) => value !== undefined && value !== null && value !== "")
      .some((value) => String(value).toLowerCase().includes(needle))
  );
}

export class CamerasMenu {
  constructor({
    trigger,
    panel,
    countEl,
    searchInput,
    list,
    empty,
    summary,
    modeLabel,
    actions,
    selectAllBtn,
    selectNoneBtn,
    onToggleSelection,
    onFocusCamera,
    onSelectAll,
    onSelectNone,
  }) {
    this.trigger = trigger || null;
    this.panel = panel || null;
    this.countEl = countEl || null;
    this.searchInput = searchInput || null;
    this.list = list || null;
    this.empty = empty || null;
    this.summary = summary || null;
    this.modeLabel = modeLabel || null;
    this.actions = actions || (selectAllBtn ? selectAllBtn.parentNode : null);
    this.selectAllBtn = selectAllBtn || null;
    this.selectNoneBtn = selectNoneBtn || null;
    this.onToggleSelection = onToggleSelection || null;
    this.onFocusCamera = onFocusCamera || null;
    this.onSelectAll = onSelectAll || null;
    this.onSelectNone = onSelectNone || null;

    this.cameras = [];
    this.mode = "grid";
    this.selectedIds = new Set();
    this.activeId = null;
    this.eventCounts = {};
    this._query = "";
    this._open = false;

    this.enabled = [
      this.trigger,
      this.panel,
      this.countEl,
      this.searchInput,
      this.list,
      this.empty,
      this.summary,
      this.modeLabel,
    ].every(Boolean);
    if (!this.enabled) return;

    this.trigger.addEventListener("click", () => this.toggle());
    this.searchInput.addEventListener("input", (event) => {
      const target = event && event.target ? event.target : this.searchInput;
      this._query = target.value || "";
      this._render();
    });
    this.searchInput.addEventListener("keydown", (event) => this._onKeydown(event));
    this.list.addEventListener("keydown", (event) => this._onKeydown(event));
    this.panel.addEventListener("keydown", (event) => this._onKeydown(event));
    if (this.selectAllBtn) {
      this.selectAllBtn.addEventListener("click", () => this._selectAll());
    }
    if (this.selectNoneBtn) {
      this.selectNoneBtn.addEventListener("click", () => this._selectNone());
    }
    document.addEventListener("pointerdown", (event) => {
      if (!this._open) return;
      const target = event && event.target ? event.target : null;
      if (this.panel.contains(target) || this.trigger.contains(target)) return;
      this.close();
    });
  }

  get isOpen() {
    return this._open;
  }

  setState({ cameras, mode, selectedIds, activeId, eventCounts } = {}) {
    this.cameras = Array.isArray(cameras) ? cameras : [];
    this.mode = mode === "focus" ? "focus" : "grid";
    this.selectedIds = selectedIds instanceof Set ? selectedIds : new Set(selectedIds || []);
    this.activeId = activeId || null;
    this.eventCounts = eventCounts && typeof eventCounts === "object" ? eventCounts : {};
    this._render();
  }

  open() {
    if (!this.enabled) return;
    this._open = true;
    this.panel.hidden = false;
    this.trigger.setAttribute("aria-expanded", "true");
    this._render();
    this.searchInput.focus();
  }

  close({ returnFocus = false } = {}) {
    if (!this.enabled || !this._open) return;
    this._open = false;
    this.panel.hidden = true;
    this.trigger.setAttribute("aria-expanded", "false");
    this._query = "";
    this.searchInput.value = "";
    this._render();
    if (returnFocus) this.trigger.focus();
  }

  toggle() {
    if (this._open) this.close();
    else this.open();
  }

  _render() {
    if (!this.enabled) return;
    const visible = filterCameras(this.cameras, this._query);
    const isFocus = this.mode === "focus";
    this.countEl.textContent = String(this.cameras.length);
    this.modeLabel.textContent = isFocus
      ? "Focus · choose one camera"
      : "Grid · choose any camera";
    this.list.setAttribute("role", isFocus ? "radiogroup" : "group");
    this.list.setAttribute(
      "aria-label",
      isFocus ? "Cameras, single select" : "Cameras, multi select"
    );
    if (this.actions) this.actions.hidden = isFocus;
    this.list.innerHTML = "";
    visible.forEach((cam) => this.list.appendChild(this._row(cam)));
    this.empty.hidden = visible.length > 0;
    this._renderSummary(visible.length);
  }

  _renderSummary(visibleCount) {
    const total = this.cameras.length;
    if (this.mode === "focus") {
      const active = this.cameras.find((cam) => cam.id === this.activeId);
      this.summary.textContent = `${visibleCount} of ${total} cameras · Focus: ${
        active ? active.name || active.id : "none"
      }`;
      return;
    }
    const selected = this.cameras.filter((cam) => this.selectedIds.has(cam.id)).length;
    this.summary.textContent = `${visibleCount} of ${total} cameras · ${selected} selected`;
  }

  _row(cam) {
    const isFocus = this.mode === "focus";
    const count = this.eventCounts[cam.id] || 0;
    const checked = isFocus ? cam.id === this.activeId : this.selectedIds.has(cam.id);

    const row = document.createElement("button");
    row.type = "button";
    row.className = "cameras-menu-item";
    row.dataset.cameraId = cam.id;
    // The finite ARIA contract for a row: Grid rows are role="checkbox" inside
    // a group; Focus rows are role="radio" inside a radiogroup.
    row.setAttribute("role", isFocus ? "radio" : "checkbox");
    row.setAttribute("aria-checked", checked ? "true" : "false");
    row.setAttribute("aria-label", this._rowLabel(cam, count, checked, isFocus));

    const check = document.createElement("span");
    check.className = "cameras-menu-check";
    check.setAttribute("aria-hidden", "true");
    check.textContent = checked ? "✓" : "";
    row.appendChild(check);

    const icon = document.createElement("span");
    icon.className = "cam-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = cam.icon || "📹";
    row.appendChild(icon);

    const name = document.createElement("span");
    name.className = "cameras-menu-name";
    name.textContent = cam.name || cam.id;
    row.appendChild(name);

    const meta = document.createElement("span");
    meta.className = "cameras-menu-meta";

    const provider = providerSlug(cam);
    const providerBadge = document.createElement("span");
    providerBadge.className = `badge-provider ${provider}`;
    providerBadge.textContent = providerLabel(cam);
    meta.appendChild(providerBadge);

    const streamMode = streamModeSlug(cam);
    const streamBadge = document.createElement("span");
    streamBadge.className = `badge-stream ${streamMode}`;
    streamBadge.textContent = streamLabel(cam);
    meta.appendChild(streamBadge);

    if (cam.health && typeof cam.health === "object") {
      const health = document.createElement("span");
      health.className = "cam-health";
      health.dataset.health = cameraHealthState(cam);
      health.textContent = formatCameraAge(cam.health.last_event_age_seconds);
      health.title = cameraHealthTitle(cam.health);
      meta.appendChild(health);
    }

    const countBadge = document.createElement("span");
    countBadge.className = "badge-count";
    countBadge.textContent = count;
    meta.appendChild(countBadge);

    if (!cam.enabled) {
      const paused = document.createElement("span");
      paused.className = "badge-paused";
      paused.textContent = "paused";
      meta.appendChild(paused);
    }

    row.appendChild(meta);
    row.addEventListener("click", () => this._activate(cam));
    return row;
  }

  _rowLabel(cam, count, checked, isFocus) {
    const parts = [
      cam.name || cam.id,
      providerLabel(cam),
      streamLabel(cam),
      `${count} events`,
    ];
    if (cam.health && typeof cam.health === "object") {
      parts.push(formatCameraAge(cam.health.last_event_age_seconds));
    }
    if (!cam.enabled) parts.push("paused");
    if (isFocus) parts.push(checked ? "focused" : "not focused");
    else parts.push(checked ? "selected" : "not selected");
    return parts.join(" · ");
  }

  _activate(cam) {
    if (this.mode === "focus") {
      if (this.onFocusCamera) this.onFocusCamera(cam);
      this.close({ returnFocus: true });
      return;
    }
    if (this.onToggleSelection) this.onToggleSelection(cam.id);
    const rows = this._rows();
    const row = rows.find((el) => el.dataset.cameraId === cam.id);
    if (row && this._open) row.focus();
  }

  _selectAll() {
    if (this.onSelectAll) this.onSelectAll();
  }

  _selectNone() {
    if (this.onSelectNone) this.onSelectNone();
  }

  _rows() {
    return Array.from(this.list.querySelectorAll(".cameras-menu-item"));
  }

  _focusRow(index) {
    const rows = this._rows();
    if (rows.length === 0) return;
    const clamped = Math.max(0, Math.min(rows.length - 1, index));
    rows[clamped].focus();
  }

  _moveFocus(delta) {
    const rows = this._rows();
    if (rows.length === 0) return;
    const index = rows.indexOf(document.activeElement);
    if (index === -1) {
      this._focusRow(delta > 0 ? 0 : rows.length - 1);
      return;
    }
    this._focusRow(index + delta);
  }

  _onKeydown(event) {
    if (!this.enabled || !this._open) return;
    const isEscape = event.key === "Escape";
    const isArrow = event.key === "ArrowDown" || event.key === "ArrowUp";
    if (!isEscape && !isArrow) return;
    // The handler is bound to the search field, the list, and the panel, so a
    // real bubbling event must be consumed once instead of moved twice.
    if (event.preventDefault) event.preventDefault();
    if (event.stopPropagation) event.stopPropagation();
    if (isEscape) {
      this.close({ returnFocus: true });
      return;
    }
    const rows = this._rows();
    if (rows.length === 0) return;
    if (!rows.includes(event.target)) {
      this._focusRow(event.key === "ArrowDown" ? 0 : rows.length - 1);
      return;
    }
    this._moveFocus(event.key === "ArrowDown" ? 1 : -1);
  }
}
