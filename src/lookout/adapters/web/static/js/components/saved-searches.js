/**
 * Saved-searches toolbar and management dialog.
 *
 * The component owns only the toolbar/dialog DOM. It never applies filters
 * itself: the app owns camera scope and view mode, so selecting, saving or
 * duplicating emits `onSelect`/`onChanged` and the app decides what to apply.
 * The toolbar and dialog are built once; list refreshes only replace options so
 * the dialog always has a connected trigger to restore focus to.
 */

import { DialogController } from "../utils/dialog-controller.js";
import { resolveUrl } from "../utils/url.js";
import {
  buildSavedSearchShareUrl,
  unknownCamerasMessage,
} from "../utils/saved-search-url.js";

const SELECT_ID = "saved-search-select";
const TITLE_ID = "saved-search-title";

function defaultFetch(path, options = {}) {
  return fetch(resolveUrl(path), options);
}

function sortSearches(searches) {
  return [...searches].sort((left, right) => {
    const leftKey = String(left.name || "").toLocaleLowerCase();
    const rightKey = String(right.name || "").toLocaleLowerCase();
    if (leftKey !== rightKey) return leftKey < rightKey ? -1 : 1;
    return String(left.id) < String(right.id) ? -1 : 1;
  });
}

export class SavedSearchesBar {
  constructor({
    container,
    fetchImpl = null,
    onSelect = null,
    onChanged = null,
    getCurrentFilters = null,
    documentRef = null,
  } = {}) {
    this.container = container || null;
    this.fetchImpl = typeof fetchImpl === "function" ? fetchImpl : defaultFetch;
    this.onSelect = typeof onSelect === "function" ? onSelect : null;
    this.onChanged = typeof onChanged === "function" ? onChanged : null;
    this.getCurrentFilters =
      typeof getCurrentFilters === "function" ? getCurrentFilters : null;
    this.documentRef =
      documentRef ||
      (container && container.ownerDocument) ||
      (typeof document !== "undefined" ? document : null);
    this.searches = [];
    this.activeId = null;
    this.mode = "save";
    this._shareQuery = "";
    this._shareWarnings = [];
    this._buildDom();
    this.dialog = new DialogController({
      dialog: this.modal,
      initialFocus: this.nameInput,
      documentRef: this.documentRef,
    });
  }

  _element(tag) {
    return this.documentRef.createElement(tag);
  }

  _button(label, ariaLabel) {
    const button = this._element("button");
    button.type = "button";
    button.textContent = label;
    button.setAttribute("aria-label", ariaLabel);
    return button;
  }

  _buildDom() {
    if (!this.container) return;
    this.container.innerHTML = "";

    const controls = this._element("div");
    controls.className = "saved-search-controls";

    this.select = this._element("select");
    this.select.className = "saved-search-select";
    this.select.id = SELECT_ID;
    this.select.setAttribute("aria-label", "Select a saved search");
    this.select.addEventListener("change", () => this._handleSelect());
    controls.appendChild(this.select);

    this.saveButton = this._button("Save", "Save current search");
    this.saveButton.className = "btn btn-sm saved-search-save";
    this.saveButton.disabled = true;
    this.saveButton.addEventListener("click", () => this.openSave());
    controls.appendChild(this.saveButton);

    this.manageButton = this._button("Manage", "Manage saved searches");
    this.manageButton.className = "btn btn-sm saved-search-manage";
    this.manageButton.disabled = true;
    this.manageButton.addEventListener("click", () => this.openManage());
    controls.appendChild(this.manageButton);

    this.container.appendChild(controls);

    this.status = this._element("div");
    this.status.className = "saved-search-status";
    this.status.setAttribute("role", "status");
    this.status.setAttribute("aria-live", "polite");
    this.container.appendChild(this.status);

    this.modal = this._element("div");
    this.modal.className = "modal-backdrop saved-search-modal";
    this.modal.hidden = true;
    this.modal.setAttribute("role", "dialog");
    this.modal.setAttribute("aria-modal", "true");
    this.modal.setAttribute("aria-labelledby", TITLE_ID);
    this.modal.setAttribute("inert", "");

    const box = this._element("div");
    box.className = "modal-box";

    const header = this._element("div");
    header.className = "modal-header";
    const title = this._element("h2");
    title.className = "saved-search-title";
    title.id = TITLE_ID;
    title.textContent = "Saved searches";
    header.appendChild(title);
    this.closeButton = this._button("Close", "Close saved searches");
    this.closeButton.className = "btn btn-sm saved-search-close";
    this.closeButton.addEventListener("click", () => this.dialog.close());
    header.appendChild(this.closeButton);
    box.appendChild(header);

    const body = this._element("div");
    body.className = "modal-body";

    this.nameInput = this._element("input");
    this.nameInput.className = "input-control saved-search-name";
    this.nameInput.type = "text";
    this.nameInput.maxLength = 80;
    this.nameInput.setAttribute("aria-label", "Saved search name");
    this.nameInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        void this._submitName();
      }
    });
    body.appendChild(this.nameInput);

    this.error = this._element("div");
    this.error.className = "saved-search-error";
    this.error.setAttribute("role", "alert");
    this.error.hidden = true;
    body.appendChild(this.error);

    this.primaryActions = this._element("div");
    this.primaryActions.className = "saved-search-modal-actions";
    this.submitButton = this._button("Save search", "Save this search");
    this.submitButton.className = "btn btn-primary saved-search-submit";
    this.submitButton.addEventListener("click", () => void this._submitName());
    this.primaryActions.appendChild(this.submitButton);
    body.appendChild(this.primaryActions);

    this.manageActions = this._element("div");
    this.manageActions.className = "saved-search-modal-actions";
    this.renameButton = this._button("Rename", "Rename this search");
    this.renameButton.className = "btn saved-search-rename";
    this.renameButton.addEventListener("click", () => void this.rename(this.nameInput.value));
    this.duplicateButton = this._button("Duplicate", "Duplicate this search");
    this.duplicateButton.className = "btn saved-search-duplicate";
    this.duplicateButton.addEventListener("click", () => void this.duplicate());
    this.deleteButton = this._button("Delete", "Delete this search");
    this.deleteButton.className = "btn btn-danger saved-search-delete";
    this.deleteButton.addEventListener("click", () => void this.remove());
    this.shareButton = this._button("Share", "Share this search as a link");
    this.shareButton.className = "btn saved-search-share";
    this.shareButton.addEventListener("click", () => void this.share());
    this.manageActions.appendChild(this.renameButton);
    this.manageActions.appendChild(this.duplicateButton);
    this.manageActions.appendChild(this.deleteButton);
    this.manageActions.appendChild(this.shareButton);
    body.appendChild(this.manageActions);

    this.shareRow = this._element("div");
    this.shareRow.className = "saved-search-share-row";
    this.shareRow.hidden = true;
    this.shareInput = this._element("input");
    this.shareInput.className = "input-control saved-search-share-url";
    this.shareInput.type = "text";
    this.shareInput.readOnly = true;
    this.shareInput.setAttribute("aria-label", "Share link");
    this.shareRow.appendChild(this.shareInput);
    this.copyButton = this._button("Copy link", "Copy share link");
    this.copyButton.className = "btn btn-sm saved-search-copy";
    this.copyButton.addEventListener("click", () => void this._copyFromButton());
    this.shareRow.appendChild(this.copyButton);
    body.appendChild(this.shareRow);

    this.help = this._element("p");
    this.help.className = "saved-search-help";
    this.help.textContent =
      "Pick a saved search to restore its chip, search text, cameras, zone, entity, threat and time range.";
    body.appendChild(this.help);

    box.appendChild(body);
    this.modal.appendChild(box);
    this.container.appendChild(this.modal);

    this._renderOptions();
    this._setMode("save");
  }

  _setMode(mode) {
    this.mode = mode === "manage" ? "manage" : "save";
    const managing = this.mode === "manage";
    this.submitButton.textContent = managing ? "Rename" : "Save search";
    this.submitButton.setAttribute(
      "aria-label",
      managing ? "Rename this search" : "Save this search",
    );
    this.manageActions.hidden = !managing;
  }

  _renderOptions() {
    if (!this.select) return;
    this.select.innerHTML = "";
    const manual = this._element("option");
    manual.value = "";
    manual.textContent = "Manual filters";
    this.select.appendChild(manual);
    this.searches.forEach((search) => {
      const option = this._element("option");
      option.value = search.id;
      option.textContent = search.name;
      this.select.appendChild(option);
    });
    this.select.value = this.activeId || "";
    this.manageButton.disabled = !this.activeId;
  }

  _activeSearch() {
    return this.searches.find((search) => search.id === this.activeId) || null;
  }

  _setError(message) {
    if (!this.error) return;
    this.error.textContent = message || "";
    this.error.hidden = !message;
  }

  _setStatus(message) {
    if (!this.status) return;
    this.status.textContent = message || "";
  }

  _setActive(searchId, { emit = false } = {}) {
    this.activeId = searchId && this.searches.some((search) => search.id === searchId)
      ? searchId
      : null;
    if (this.select) this.select.value = this.activeId || "";
    this.manageButton.disabled = !this.activeId;
    if (emit && this.onSelect) {
      this.onSelect(this._activeSearch());
    }
  }

  /** Clear the visible active marker without touching the live filters. */
  clearActive() {
    this._setActive(null);
  }

  /** Mark one saved search active without emitting a selection. */
  setActive(searchId) {
    this._setActive(searchId);
  }

  /** Announce save/rename/delete/share or camera degradation in the live region. */
  setStatus(message) {
    this._setStatus(message);
  }

  /** Disable Save until the camera scope has at least one selected camera. */
  refreshSaveState() {
    let cameraIds = [];
    if (this.getCurrentFilters) {
      try {
        const filters = this.getCurrentFilters();
        cameraIds = filters && Array.isArray(filters.camera_ids) ? filters.camera_ids : [];
      } catch (_error) {
        cameraIds = [];
      }
    }
    this.saveButton.disabled = cameraIds.length === 0;
  }

  /** Fetch and render the list; deliberately does not emit a selection. */
  async load() {
    const response = await this.fetchImpl("api/saved-searches");
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.detail || "Could not load saved searches");
    }
    this.searches = Array.isArray(data.searches) ? sortSearches(data.searches) : [];
    this._renderOptions();
    return this.searches;
  }

  _handleSelect() {
    const value = this.select ? this.select.value : "";
    this._setActive(value);
    if (this.onSelect) {
      this.onSelect(this._activeSearch());
    }
  }

  openSave() {
    this._setMode("save");
    this._setError("");
    this.nameInput.value = "";
    this.shareRow.hidden = true;
    this.dialog.open();
  }

  openManage() {
    const active = this._activeSearch();
    if (!active) return;
    this._setMode("manage");
    this._setError("");
    this.nameInput.value = active.name;
    this.shareRow.hidden = true;
    this.dialog.open();
  }

  async _submitName() {
    const name = this.nameInput ? this.nameInput.value : "";
    const record = this.mode === "manage" ? await this.rename(name) : await this.save(name);
    if (record) this.dialog.close();
  }

  async save(name) {
    if (!this.getCurrentFilters) return null;
    const filters = this.getCurrentFilters();
    if (!filters || !Array.isArray(filters.camera_ids) || filters.camera_ids.length === 0) {
      this._setError("Select at least one camera before saving a search.");
      return null;
    }
    const { response, data } = await this._request("api/saved-searches", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: String(name || "").trim(), filters }),
    });
    if (!response.ok) {
      this._setError(data.detail || "Could not save this search.");
      return null;
    }
    this.searches = sortSearches([...this.searches, data]);
    this._setActive(data.id);
    this._renderOptions();
    if (this.onChanged) this.onChanged(this.searches);
    if (this.onSelect) this.onSelect(this._activeSearch());
    this._setStatus(`Saved “${data.name}”.`);
    return data;
  }

  async rename(name) {
    const active = this._activeSearch();
    if (!active) return null;
    const trimmed = String(name || "").trim();
    if (!trimmed) {
      this._setError("Enter a name before renaming this search.");
      return null;
    }
    const { response, data } = await this._request(
      `api/saved-searches/${encodeURIComponent(active.id)}`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: trimmed }),
      },
    );
    if (!response.ok) {
      this._setError(data.detail || "Could not rename this search.");
      return null;
    }
    this.searches = sortSearches(
      this.searches.map((search) => (search.id === data.id ? data : search)),
    );
    this._renderOptions();
    this._setStatus(`Renamed to “${data.name}”.`);
    if (this.onChanged) this.onChanged(this.searches);
    return data;
  }

  async duplicate(name) {
    const active = this._activeSearch();
    if (!active) return null;
    const body = name ? { name: String(name).trim() } : {};
    const { response, data } = await this._request(
      `api/saved-searches/${encodeURIComponent(active.id)}/duplicate`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      },
    );
    if (!response.ok) {
      this._setError(data.detail || "Could not duplicate this search.");
      return null;
    }
    this.searches = sortSearches([...this.searches, data]);
    this._setActive(data.id);
    this._renderOptions();
    if (this.onChanged) this.onChanged(this.searches);
    if (this.onSelect) this.onSelect(this._activeSearch());
    this._setStatus(`Duplicated as “${data.name}”.`);
    return data;
  }

  async remove() {
    const active = this._activeSearch();
    if (!active) return false;
    const { response, data } = await this._request(
      `api/saved-searches/${encodeURIComponent(active.id)}`,
      { method: "DELETE" },
    );
    if (!response.ok) {
      this._setError(data.detail || "Could not delete this search.");
      return false;
    }
    this.searches = this.searches.filter((search) => search.id !== active.id);
    this._setActive(null);
    this._renderOptions();
    this._setStatus(`Deleted “${active.name}”.`);
    if (this.onChanged) this.onChanged(this.searches);
    if (this.onSelect) this.onSelect(null);
    this.dialog.close();
    return true;
  }

  async share() {
    const active = this._activeSearch();
    if (!active) return "";
    const { response, data } = await this._request(
      `api/saved-searches/${encodeURIComponent(active.id)}/share`,
    );
    if (!response.ok) {
      this._setError(data.detail || "Could not create a share link.");
      return "";
    }
    this._shareQuery = data.query || "";
    const url = buildSavedSearchShareUrl(this._shareQuery);
    this.shareInput.value = url;
    this.shareRow.hidden = false;
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    const missing = warnings
      .map((warning) => warning && warning.camera_id)
      .filter(Boolean);
    this._shareWarnings = missing;
    const copied = await this._copyShareLink();
    this._shareStatus(copied);
    return url;
  }

  _shareStatus(copied) {
    const outcome = copied
      ? "Share link copied."
      : "Share link ready. Copy it manually.";
    if (this._shareWarnings.length > 0) {
      this._setStatus(`${unknownCamerasMessage(this._shareWarnings)} ${outcome}`);
    } else {
      this._setStatus(outcome);
    }
  }

  async _copyFromButton() {
    const copied = await this._copyShareLink();
    this._shareStatus(copied);
  }

  async _copyShareLink() {
    const value = this.shareInput ? this.shareInput.value : "";
    if (!value) return false;
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard) {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch (_error) {
      // Insecure/embedded contexts reject clipboard access; fall through.
    }
    if (this.shareInput && typeof this.shareInput.select === "function") {
      this.shareInput.select();
    }
    return false;
  }

  async _request(path, options = {}) {
    const response = await this.fetchImpl(path, options);
    const data = await response.json().catch(() => ({}));
    return { response, data };
  }
}
