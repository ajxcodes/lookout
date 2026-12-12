/**
 * Compact Camera Switcher chips with a searchable Cameras menu.
 */

import {
  cameraHealthState,
  cameraHealthTitle,
  formatCameraAge,
} from "./camera-health.js";
import { CamerasMenu, cameraDetailTitle } from "./cameras-menu.js";

export function infer_camera_icon(nameOrLocation) {
  if (!nameOrLocation) return "📹";
  const s = nameOrLocation.toLowerCase();
  if (s.includes("door") || s.includes("front") || s.includes("entry")) return "🚪";
  if (s.includes("backyard") || s.includes("yard") || s.includes("garden")) return "🌲";
  if (s.includes("crate") || s.includes("kennel")) return "🐾";
  if (s.includes("pan") || s.includes("dog") || s.includes("cat")) return "🐶";
  if (s.includes("office") || s.includes("desk") || s.includes("work")) return "💼";
  if (s.includes("driveway") || s.includes("garage") || s.includes("car")) return "🚗";
  if (s.includes("living") || s.includes("couch") || s.includes("lounge")) return "🛋️";
  if (s.includes("porch") || s.includes("patio") || s.includes("deck")) return "🏡";
  return "📹";
}

export class CameraSwitcher {
  constructor({
    container,
    onSelectCamera,
    onSelectionChange,
    menuTrigger,
    menuPanel,
    scrollButton = null,
  }) {
    this.container = container;
    this.onSelectCamera = onSelectCamera;
    this.onSelectionChange = onSelectionChange;
    // The header markup owns the `#switcher-scroll-btn` chevron and passes it
    // in as `scrollButton`; headless callers may omit it (null).
    this.scrollButton = scrollButton || null;
    this.cameras = [];
    this.activeCameraId = null;
    this.selectedCameraIds = new Set();
    this.mode = "grid";
    this.eventCounts = {};
    this._resizeTimer = null;
    this._selectionInitialized = false;
    this._renderedActiveId = null;
    this.menu = this._createMenu(menuTrigger, menuPanel);
    if (this.scrollButton) {
      this.scrollButton.addEventListener("click", () => this._scrollChips());
    }
    if (this.container) {
      this.container.addEventListener("scroll", () => this._updateScrollable());
    }
    window.addEventListener("resize", () => {
      if (this._resizeTimer) clearTimeout(this._resizeTimer);
      this._resizeTimer = setTimeout(() => this._updateScrollable(), 100);
    });
  }

  _createMenu(menuTrigger, menuPanel) {
    const doc = document;
    const byId = (id) => doc.getElementById(id);
    return new CamerasMenu({
      trigger: menuTrigger || byId("cameras-menu-btn"),
      panel: menuPanel || byId("cameras-menu"),
      countEl: byId("cameras-menu-count"),
      searchInput: byId("cameras-menu-search"),
      list: byId("cameras-menu-list"),
      empty: byId("cameras-menu-empty"),
      summary: byId("cameras-menu-summary"),
      modeLabel: byId("cameras-menu-mode"),
      selectAllBtn: byId("cameras-menu-select-all"),
      selectNoneBtn: byId("cameras-menu-select-none"),
      onToggleSelection: (cameraId) => this._toggleSelection(cameraId),
      onFocusCamera: (camera) => this._focusCamera(camera),
      onSelectAll: () => this.selectAllCameras(),
      onSelectNone: () => this.selectNoCameras(),
    });
  }

  _updateScrollable() {
    if (!this.container) return;
    // Drives the CSS fade affordance only when chips actually overflow.
    const scrollable =
      this.container.scrollWidth > this.container.clientWidth + 2;
    this.container.dataset.scrollable = scrollable ? "true" : "false";
    this._updateScrollButton(scrollable);
  }

  /** Chevron affordance: shown only when the strip overflows, flips at the end. */
  _updateScrollButton(scrollable = null) {
    const button = this.scrollButton;
    if (!button) return;
    const overflows =
      scrollable === null
        ? this.container.scrollWidth > this.container.clientWidth + 2
        : Boolean(scrollable);
    const phone =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(max-width: 640px)").matches;
    const atEnd =
      this.container.scrollLeft + this.container.clientWidth >=
      this.container.scrollWidth - 2;
    const direction = atEnd ? "back" : "forward";
    // Above the phone breakpoint the strip keeps its existing layout and no
    // chevron is rendered, even when the chips overflow.
    button.hidden = !overflows || !phone;
    button.dataset.direction = direction;
    const label = atEnd ? "Scroll cameras back" : "Scroll cameras forward";
    button.setAttribute("aria-label", label);
    button.title = atEnd ? "Scroll cameras back" : "Scroll cameras forward";
    const glyph =
      typeof button.querySelector === "function"
        ? button.querySelector("span")
        : null;
    if (glyph) glyph.textContent = atEnd ? "‹" : "›";
  }

  /** Scroll the strip by 80% of its visible width in the arrow's direction. */
  _scrollChips() {
    if (!this.container || typeof this.container.scrollBy !== "function") return;
    const direction =
      this.scrollButton && this.scrollButton.dataset.direction === "back"
        ? -1
        : 1;
    const delta = Math.max(1, Math.round(this.container.clientWidth * 0.8));
    this.container.scrollBy({ left: delta * direction, behavior: "smooth" });
  }

  /**
   * Keep the active chip fully visible, leaving room for the chevron so the
   * reveal cannot park the chip underneath the affordance.
   */
  _revealActiveChip() {
    if (!this.container || typeof this.container.querySelector !== "function") {
      return;
    }
    const chip = this.container.querySelector(".cam-tab.active");
    if (!chip) return;
    const offsetLeft = Number(chip.offsetLeft);
    const offsetWidth = Number(chip.offsetWidth);
    if (!Number.isFinite(offsetLeft) || !Number.isFinite(offsetWidth)) return;
    // Use the chevron's real box rather than duplicating its CSS width.
    const chevronWidth =
      this.scrollButton &&
      !this.scrollButton.hidden &&
      typeof this.scrollButton.getBoundingClientRect === "function"
        ? this.scrollButton.getBoundingClientRect().width || 0
        : 0;
    const viewport = Math.max(0, this.container.clientWidth - chevronWidth);
    const start = this.container.scrollLeft || 0;
    let next = start;
    if (offsetLeft < start) {
      next = offsetLeft;
    } else if (offsetLeft + offsetWidth > start + viewport) {
      next = offsetLeft + offsetWidth - viewport;
    }
    const maxScroll = Math.max(
      0,
      this.container.scrollWidth - this.container.clientWidth
    );
    this.container.scrollLeft = Math.max(0, Math.min(next, maxScroll));
    this._updateScrollButton();
  }

  setMode(mode) {
    this.mode = mode;
    this.render();
  }

  setCameras(cameras) {
    this.cameras = Array.isArray(cameras) ? cameras : [];
    if (this.cameras.length > 0 && !this.activeCameraId) {
      this.activeCameraId = this.cameras[0].id;
    }
    const known = new Set(this.cameras.map((cam) => cam.id));
    this.selectedCameraIds = new Set(
      Array.from(this.selectedCameraIds).filter((id) => known.has(id))
    );
    // Seed the full catalog once. An intentional empty selection must survive a
    // camera refresh, so a later setCameras never repopulates it.
    if (!this._selectionInitialized) {
      this.cameras.forEach((cam) => this.selectedCameraIds.add(cam.id));
      this._selectionInitialized = true;
    }
    this.render();
  }

  setSelectedCameraIds(ids) {
    this.selectedCameraIds = new Set(ids || []);
    this._selectionInitialized = true;
    this.render();
  }

  getSelectedCameraIds() {
    return Array.from(this.selectedCameraIds);
  }

  setEventCounts(counts) {
    this.eventCounts = counts || {};
    this.render();
  }

  setActiveCamera(cameraId) {
    this.activeCameraId = cameraId;
    this.render();
  }

  _toggleSelection(cameraId) {
    if (this.selectedCameraIds.has(cameraId)) {
      this.selectedCameraIds.delete(cameraId);
    } else {
      this.selectedCameraIds.add(cameraId);
    }
    this._selectionInitialized = true;
    this.render();
    if (this.onSelectionChange) {
      this.onSelectionChange(Array.from(this.selectedCameraIds));
    }
  }

  _focusCamera(cam) {
    this.activeCameraId = cam.id;
    this.render();
    if (this.onSelectCamera) {
      this.onSelectCamera(cam);
    }
  }

  selectAllCameras() {
    this.selectedCameraIds = new Set(this.cameras.map((cam) => cam.id));
    this._selectionInitialized = true;
    this.render();
    if (this.onSelectionChange) {
      this.onSelectionChange(Array.from(this.selectedCameraIds));
    }
  }

  selectNoCameras() {
    this.selectedCameraIds = new Set();
    this._selectionInitialized = true;
    this.render();
    if (this.onSelectionChange) {
      this.onSelectionChange([]);
    }
  }

  openMenu() {
    if (this.menu) this.menu.open();
  }

  closeMenu() {
    if (this.menu) this.menu.close({ returnFocus: false });
  }

  toggleMenu() {
    if (this.menu) this.menu.toggle();
  }

  _syncMenu() {
    if (!this.menu) return;
    this.menu.setState({
      cameras: this.cameras,
      mode: this.mode,
      selectedIds: this.selectedCameraIds,
      activeId: this.activeCameraId,
      eventCounts: this.eventCounts,
    });
  }

  render() {
    if (!this.container) return;
    const previousScroll = this.container.scrollLeft || 0;
    const previousActive = this._renderedActiveId;
    this.container.innerHTML = "";

    if (this.cameras.length === 0) {
      const emptySpan = document.createElement("span");
      emptySpan.className = "text-muted";
      emptySpan.style.fontSize = "0.75rem";
      emptySpan.textContent = "No cameras discovered";
      this.container.appendChild(emptySpan);
      this._renderedActiveId = this.activeCameraId;
      this._syncMenu();
      this._updateScrollable();
      return;
    }

    this.cameras.forEach((cam) => {
      const isGrid = this.mode === "grid";
      const isSelected = this.selectedCameraIds.has(cam.id);
      const isActive = cam.id === this.activeCameraId;

      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = isGrid
        ? `cam-tab camera-chip ${isSelected ? "is-selected" : ""}`
        : `cam-tab camera-chip ${isActive ? "active" : ""}`;
      tab.dataset.cameraId = cam.id;

      const icon = cam.icon || infer_camera_icon(cam.name || cam.location);
      const count = this.eventCounts[cam.id] || 0;
      const detail = cameraDetailTitle(cam, count);

      const iconSpan = document.createElement("span");
      iconSpan.className = "cam-icon";
      iconSpan.setAttribute("aria-hidden", "true");
      iconSpan.textContent = icon;
      tab.appendChild(iconSpan);

      const nameSpan = document.createElement("span");
      nameSpan.className = "cam-name";
      nameSpan.textContent = cam.name || cam.id;
      tab.appendChild(nameSpan);

      if (count > 0) {
        const countBadge = document.createElement("span");
        countBadge.className = "badge-count";
        countBadge.textContent = count;
        tab.appendChild(countBadge);
      }

      if (cam.health && typeof cam.health === "object") {
        const healthSpan = document.createElement("span");
        healthSpan.className = "cam-health";
        healthSpan.dataset.health = cameraHealthState(cam);
        healthSpan.textContent = "●";
        healthSpan.title = `${formatCameraAge(
          cam.health.last_event_age_seconds
        )} · ${cameraHealthTitle(cam.health)}`;
        tab.appendChild(healthSpan);
      }

      tab.title = detail;
      if (isGrid) {
        tab.setAttribute(
          "aria-label",
          `${detail} · ${isSelected ? "selected" : "not selected"}`
        );
        tab.setAttribute("aria-pressed", isSelected ? "true" : "false");
        tab.removeAttribute("aria-current");
      } else {
        tab.setAttribute("aria-label", `${detail} · ${isActive ? "focused" : "not focused"}`);
        tab.setAttribute("aria-current", isActive ? "true" : "false");
        tab.removeAttribute("aria-pressed");
      }

      tab.addEventListener("click", () => {
        if (this.mode === "grid") {
          this._toggleSelection(cam.id);
        } else {
          this._focusCamera(cam);
        }
      });

      this.container.appendChild(tab);
    });
    this._syncMenu();
    this._updateScrollable();
    if (this.activeCameraId !== previousActive) {
      this._revealActiveChip();
    } else if (Number.isFinite(previousScroll)) {
      this.container.scrollLeft = previousScroll;
      this._updateScrollButton();
    }
    this._renderedActiveId = this.activeCameraId;
  }
}
