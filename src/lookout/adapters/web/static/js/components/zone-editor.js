/**
 * Interactive polygon zone editor overlay for a camera snapshot.
 *
 * Vanilla DOM/SVG only: draws the camera snapshot, overlays a normalized
 * 0..100 viewBox, lets the user add/close polygon vertices, edits include/
 * exclude mode and ignored categories, and persists zones through the CRUD
 * API using an injectable fetch implementation.
 */
import { apiFetch } from "../utils/api.js";
import { resolveUrl } from "../utils/url.js";

function clamp01(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.min(1, Math.max(0, number));
}

export function normalizePolygonPoint(point) {
  const rawX = Array.isArray(point) ? point[0] : point && point.x;
  const rawY = Array.isArray(point) ? point[1] : point && point.y;
  return [clamp01(rawX), clamp01(rawY)];
}

export function pointInPolygon(x, y, polygon) {
  const points = (polygon || []).map(normalizePolygonPoint);
  const n = points.length;
  if (n < 3) return false;
  let inside = false;
  let p1x = points[0][0];
  let p1y = points[0][1];
  for (let i = 1; i <= n; i += 1) {
    const p2 = points[i % n];
    const p2x = p2[0];
    const p2y = p2[1];
    if (Math.min(p1y, p2y) < y && y <= Math.max(p1y, p2y) && x <= Math.max(p1x, p2x)) {
      if (p1y !== p2y) {
        const xinters = ((y - p1y) * (p2x - p1x)) / (p2y - p1y) + p1x;
        if (p1x === p2x || x <= xinters) inside = !inside;
      }
    }
    p1x = p2x;
    p1y = p2y;
  }
  return inside;
}

export function polygonPointsAttr(polygon) {
  return (polygon || [])
    .map(normalizePolygonPoint)
    .map(([x, y]) => `${(x * 100).toFixed(2)},${(y * 100).toFixed(2)}`)
    .join(" ");
}

function slugify(value) {
  return String(value || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

export class ZoneEditor {
  constructor(container, options = {}) {
    this.container = container || null;
    this.cameraId = options.cameraId || "";
    this.cameraName = options.cameraName || "";
    this.fetchImpl = options.fetchImpl || apiFetch;
    const initialZones = Array.isArray(options.zones) ? options.zones : [];
    this.zones = initialZones.filter((zone) => this._zoneBelongsToCamera(zone));
    this.selectedId = null;
    this.draft = [];
    this.finished = false;
    this.dynamicNodes = [];
    this._build();
    this._syncOverlayGeometry();
    this.renderZoneList();
    this.renderPolygon();
  }

  _zoneBelongsToCamera(zone) {
    if (!zone) return false;
    if (!this.cameraId) return true;
    return zone.camera_id === this.cameraId;
  }

  destroy() {
    if (this.container) this.container.textContent = "";
    this.dynamicNodes = [];
  }

  _build() {
    if (!this.container) return;
    this.container.textContent = "";
    const wrapper = document.createElement("div");
    wrapper.className = "zone-editor";

    const stage = document.createElement("div");
    stage.className = "zone-editor-stage";

    const snapshot = document.createElement("img");
    snapshot.className = "zone-editor-snapshot";
    snapshot.setAttribute(
      "src",
      resolveUrl(`api/cameras/${encodeURIComponent(this.cameraId)}/snapshot`)
    );
    snapshot.setAttribute("alt", `${this.cameraName || this.cameraId} snapshot`);
    snapshot.addEventListener("load", () => this._syncOverlayGeometry());

    const svg = document.createElement("svg");
    svg.setAttribute("viewBox", "0 0 100 100");
    svg.setAttribute("class", "zone-editor-svg");
    svg.classList.add("zone-editor-svg");
    svg.addEventListener("click", (event) => {
      const point = this._normalizedPointFromEvent(event);
      if (point) this.addPoint(point[0], point[1]);
    });
    const shapes = document.createElement("g");
    shapes.setAttribute("class", "zone-editor-shapes");
    svg.appendChild(shapes);
    stage.appendChild(snapshot);
    stage.appendChild(svg);

    const toolbar = document.createElement("div");
    toolbar.className = "zone-editor-toolbar";

    const nameInput = document.createElement("input");
    nameInput.className = "zone-editor-name";
    nameInput.type = "text";
    nameInput.placeholder = "Zone name";
    nameInput.setAttribute("aria-label", "Zone name");

    const idInput = document.createElement("input");
    idInput.className = "zone-editor-id";
    idInput.type = "text";
    idInput.placeholder = "Zone id (auto)";
    idInput.setAttribute("aria-label", "Zone id");

    const modeSelect = document.createElement("select");
    modeSelect.className = "zone-editor-mode";
    modeSelect.setAttribute("aria-label", "Zone mode");
    for (const mode of ["include", "exclude"]) {
      const option = document.createElement("option");
      option.value = mode;
      option.textContent = mode;
      modeSelect.appendChild(option);
    }

    const categoriesInput = document.createElement("input");
    categoriesInput.className = "zone-editor-categories";
    categoriesInput.type = "text";
    categoriesInput.placeholder = "Ignore categories (vehicle, pet)";
    categoriesInput.setAttribute("aria-label", "Zone ignored categories");

    const finishButton = document.createElement("button");
    finishButton.className = "zone-editor-finish";
    finishButton.type = "button";
    finishButton.textContent = "Finish polygon";
    finishButton.addEventListener("click", () => this.finishPolygon());

    const clearButton = document.createElement("button");
    clearButton.className = "zone-editor-clear";
    clearButton.type = "button";
    clearButton.textContent = "Clear";
    clearButton.addEventListener("click", () => this.clearPolygon());

    const saveButton = document.createElement("button");
    saveButton.className = "zone-editor-save";
    saveButton.type = "button";
    saveButton.textContent = "Save zone";
    saveButton.addEventListener("click", () => {
      void this.save();
    });

    const deleteButton = document.createElement("button");
    deleteButton.className = "zone-editor-delete";
    deleteButton.type = "button";
    deleteButton.textContent = "Delete zone";
    deleteButton.addEventListener("click", () => {
      void this.deleteSelected();
    });

    const list = document.createElement("div");
    list.className = "zone-editor-list";

    const status = document.createElement("div");
    status.className = "zone-editor-status";
    status.setAttribute("role", "status");

    toolbar.appendChild(nameInput);
    toolbar.appendChild(idInput);
    toolbar.appendChild(modeSelect);
    toolbar.appendChild(categoriesInput);
    toolbar.appendChild(finishButton);
    toolbar.appendChild(clearButton);
    toolbar.appendChild(saveButton);
    toolbar.appendChild(deleteButton);

    wrapper.appendChild(stage);
    wrapper.appendChild(toolbar);
    wrapper.appendChild(list);
    wrapper.appendChild(status);
    this.container.appendChild(wrapper);

    this.stage = stage;
    this.snapshot = snapshot;
    this.svg = svg;
    this.shapes = shapes;
    this.nameInput = nameInput;
    this.idInput = idInput;
    this.modeSelect = modeSelect;
    this.categoriesInput = categoriesInput;
    this.listEl = list;
    this.statusEl = status;
  }

  setStatus(text, ok = true) {
    if (!this.statusEl) return;
    this.statusEl.textContent = text;
    this.statusEl.classList.toggle("is-error", !ok);
  }

  _syncOverlayGeometry() {
    if (!this.svg) return;
    let aspect = 0;
    if (this.snapshot && this.snapshot.naturalWidth > 0 && this.snapshot.naturalHeight > 0) {
      aspect = this.snapshot.naturalWidth / this.snapshot.naturalHeight;
    } else if (typeof this.stage?.getBoundingClientRect === "function") {
      const rect = this.stage.getBoundingClientRect();
      if (rect && rect.width > 0 && rect.height > 0) aspect = rect.width / rect.height;
    }
    if (!Number.isFinite(aspect) || aspect <= 0) aspect = 16 / 9;
    this.overlayAspect = aspect;
    this.svg.setAttribute("viewBox", `0 0 ${(100 * aspect).toFixed(4)} 100`);
    if (this.shapes) {
      this.shapes.setAttribute("transform", `scale(${aspect.toFixed(6)} 1)`);
    }
  }

  _normalizedPointFromEvent(event) {
    const candidates = [this.svg, this.snapshot, this.stage];
    for (const el of candidates) {
      if (!el || typeof el.getBoundingClientRect !== "function") continue;
      const rect = el.getBoundingClientRect();
      if (!rect || !rect.width || !rect.height) continue;
      return [
        clamp01((event.clientX - rect.left) / rect.width),
        clamp01((event.clientY - rect.top) / rect.height),
      ];
    }
    return null;
  }

  _clearDynamicNodes() {
    for (const node of this.dynamicNodes) {
      if (node && typeof node.remove === "function") node.remove();
      else if (node && node.parentNode) node.parentNode.removeChild(node);
    }
    this.dynamicNodes = [];
  }

  renderPolygon() {
    if (!this.svg || !this.shapes) return;
    this._clearDynamicNodes();
    for (const zone of this.zones) {
      const polygon = document.createElement("polygon");
      polygon.setAttribute("class", "zone-editor-polygon");
      polygon.classList.add("zone-editor-polygon");
      polygon.setAttribute("points", polygonPointsAttr(zone.polygon || []));
      this.shapes.appendChild(polygon);
      this.dynamicNodes.push(polygon);
    }
    if (this.draft.length > 0) {
      const draft = document.createElement("polygon");
      draft.setAttribute("class", "zone-editor-draft");
      draft.classList.add("zone-editor-draft");
      draft.setAttribute("points", polygonPointsAttr(this.draft));
      this.shapes.appendChild(draft);
      this.dynamicNodes.push(draft);
      this.draft.forEach((point) => {
        const vertex = document.createElement("circle");
        vertex.setAttribute("class", "zone-editor-vertex");
        vertex.classList.add("zone-editor-vertex");
        vertex.setAttribute("cx", String(point[0] * 100));
        vertex.setAttribute("cy", String(point[1] * 100));
        vertex.setAttribute("r", "1.5");
        this.shapes.appendChild(vertex);
        this.dynamicNodes.push(vertex);
      });
    }
  }

  renderZoneList() {
    if (!this.listEl) return;
    this.listEl.textContent = "";
    for (const zone of this.zones) {
      const button = document.createElement("button");
      button.className = "zone-editor-list-item";
      button.type = "button";
      const mode = zone.mode || "include";
      button.textContent = `${zone.name || zone.id} (${mode})`;
      button.setAttribute("data-zone-id", zone.id);
      button.addEventListener("click", () => this.selectZone(zone));
      if (zone.id === this.selectedId) button.classList.add("is-selected");
      this.listEl.appendChild(button);
    }
  }

  setDraftPolygon(points) {
    this.draft = (points || []).map(normalizePolygonPoint);
    this.finished = false;
    this.renderPolygon();
  }

  addPoint(x, y) {
    if (this.finished) return;
    this.draft.push(normalizePolygonPoint([x, y]));
    this.renderPolygon();
  }

  finishPolygon() {
    if (this.draft.length < 3) {
      this.setStatus("Add at least 3 points to close the polygon.", false);
      return false;
    }
    this.finished = true;
    this.setStatus("Polygon closed.", true);
    return true;
  }

  clearPolygon() {
    this.draft = [];
    this.finished = false;
    this.renderPolygon();
  }

  startNewZone() {
    this.selectedId = null;
    if (this.nameInput) this.nameInput.value = "";
    if (this.idInput) this.idInput.value = "";
    if (this.modeSelect) this.modeSelect.value = "include";
    if (this.categoriesInput) this.categoriesInput.value = "";
    this.clearPolygon();
    this.renderZoneList();
  }

  selectZone(zone) {
    if (!zone) return;
    if (!this._zoneBelongsToCamera(zone)) {
      this.setStatus("This zone belongs to another camera.", false);
      return;
    }
    this.selectedId = zone.id || null;
    if (this.nameInput) this.nameInput.value = zone.name || "";
    if (this.idInput) this.idInput.value = zone.id || "";
    if (this.modeSelect) this.modeSelect.value = zone.mode === "exclude" ? "exclude" : "include";
    if (this.categoriesInput) {
      this.categoriesInput.value = (zone.ignore_categories || []).join(", ");
    }
    this.draft = (zone.polygon || []).map(normalizePolygonPoint);
    this.finished = this.draft.length >= 3;
    this.renderPolygon();
    this.renderZoneList();
  }

  buildPayload() {
    const name = (this.nameInput?.value || "").trim();
    const id = (this.idInput?.value || "").trim() || slugify(name);
    const mode = this.modeSelect?.value === "exclude" ? "exclude" : "include";
    const rawCategories = (this.categoriesInput?.value || "").trim();
    const ignoreCategories = rawCategories
      ? Array.from(
          new Set(
            rawCategories
              .split(",")
              .map((item) => item.trim().toLowerCase())
              .filter(Boolean)
          )
        )
      : [];
    return {
      id,
      name,
      camera_id: this.cameraId,
      polygon: this.draft.map(normalizePolygonPoint),
      mode,
      ignore_categories: ignoreCategories,
    };
  }

  async loadZones() {
    try {
      const response = await this.fetchImpl("api/zones?detail=1", { method: "GET" });
      if (!response || !response.ok) throw new Error("Failed to load zones");
      const data = await response.json();
      const allZones = Array.isArray(data.zones) ? data.zones : [];
      this.zones = allZones.filter((zone) => this._zoneBelongsToCamera(zone));
      if (this.selectedId && !this.zones.some((zone) => zone.id === this.selectedId)) {
        this.selectedId = null;
      }
      this.renderZoneList();
      this.renderPolygon();
    } catch (error) {
      this.setStatus(`Couldn't load zones: ${error?.message || "failed"}`, false);
    }
    return this.zones;
  }

  async save() {
    const payload = this.buildPayload();
    if (!payload.name) {
      this.setStatus("Zone name is required.", false);
      return false;
    }
    if (payload.polygon.length < 3) {
      this.setStatus("A zone polygon needs at least 3 points.", false);
      return false;
    }
    if (
      this.selectedId &&
      !this.zones.some((zone) => zone.id === this.selectedId && this._zoneBelongsToCamera(zone))
    ) {
      this.setStatus("Select a zone belonging to this camera.", false);
      return false;
    }
    const url = this.selectedId
      ? `api/zones/${encodeURIComponent(this.selectedId)}`
      : "api/zones";
    const method = this.selectedId ? "PUT" : "POST";
    try {
      const response = await this.fetchImpl(url, {
        method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response || !response.ok) {
        throw new Error(`HTTP ${response ? response.status : 0}`);
      }
      const data = await response.json().catch(() => ({}));
      this.selectedId = data?.zone?.id || payload.id;
      if (this.idInput) this.idInput.value = this.selectedId;
      this.setStatus("Zone saved.", true);
      await this.loadZones();
      return true;
    } catch (error) {
      this.setStatus(`Couldn't save zone: ${error?.message || "failed"}`, false);
      return false;
    }
  }

  async deleteSelected() {
    if (
      !this.selectedId ||
      !this.zones.some((zone) => zone.id === this.selectedId && this._zoneBelongsToCamera(zone))
    ) {
      this.setStatus("Select a zone to delete.", false);
      return false;
    }
    const zoneId = this.selectedId;
    try {
      const response = await this.fetchImpl(`api/zones/${encodeURIComponent(zoneId)}`, {
        method: "DELETE",
      });
      if (!response || !response.ok) {
        throw new Error(`HTTP ${response ? response.status : 0}`);
      }
      this.selectedId = null;
      this.draft = [];
      this.finished = false;
      if (this.nameInput) this.nameInput.value = "";
      if (this.idInput) this.idInput.value = "";
      if (this.categoriesInput) this.categoriesInput.value = "";
      this.setStatus("Zone deleted.", true);
      await this.loadZones();
      return true;
    } catch (error) {
      this.setStatus(`Couldn't delete zone: ${error?.message || "failed"}`, false);
      return false;
    }
  }
}
