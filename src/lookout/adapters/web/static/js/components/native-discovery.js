/**
 * Shared native camera discovery/adoption panel.
 *
 * Rendered by both the Setup Wizard's Step 2 and Camera Management so
 * discovery, the device checklist, adoption, and the restart notice can never
 * drift between the two surfaces.
 */
import { resolveUrl } from "../utils/url.js";
import { createEmojiInput, normalizeEmoji } from "../utils/emoji.js";

export const NATIVE_DISCOVERY_LABELS = {
  discover: "Discover cameras",
  adopt: "Adopt selected cameras",
  restart: "Restart Lookout to activate native ingestion",
};

const identityKey = (camera) => {
  if (!camera || typeof camera !== "object") return null;
  const provider = camera.native_provider;
  const deviceId = camera.native_device_id;
  if (provider === undefined || provider === null) return null;
  if (deviceId === undefined || deviceId === null) return null;
  return `${String(provider).toLowerCase()}::${String(deviceId)}`;
};

/** Upsert adopted cameras by (native_provider, native_device_id), keeping legacy cameras. */
export function mergeAdoptedCameras(existing, adopted) {
  const base = Array.isArray(existing) ? existing.slice() : [];
  const incoming = Array.isArray(adopted) ? adopted : [];
  for (const camera of incoming) {
    if (!camera || typeof camera !== "object") continue;
    const key = identityKey(camera);
    let index = -1;
    if (key !== null) {
      index = base.findIndex((candidate) => identityKey(candidate) === key);
    }
    if (index < 0) {
      index = base.findIndex((candidate) => candidate && candidate.id === camera.id);
    }
    if (index >= 0) {
      base[index] = { ...base[index], ...camera };
    } else {
      base.push({ ...camera });
    }
  }
  return base;
}

function deviceStatus(camera) {
  if (camera && camera.online === true) return "Online";
  if (camera && camera.online === false) return "Offline";
  if (camera && typeof camera.connection_status === "string" && camera.connection_status) {
    return camera.connection_status;
  }
  return "Unknown";
}

function deviceTone(camera) {
  if (camera && camera.online === true) return "is-online";
  if (camera && camera.online === false) return "is-offline";
  return "is-unknown";
}

function providerLabel(provider) {
  if (!provider) return "Provider";
  return provider.charAt(0).toUpperCase() + provider.slice(1);
}

export class NativeDiscoveryPanel {
  constructor({
    container,
    documentRef = document,
    providers = ["wyze", "ring"],
    onAdopted = null,
  } = {}) {
    this.container = container || null;
    this.documentRef = documentRef;
    this.providers = providers;
    this.onAdopted = onAdopted;

    this.status = {};
    this.devices = {};
    this._sections = {};
    this._deviceLists = {};
    this._statusEls = {};
    this._enabledEls = {};
    this._selectAllEls = {};
    this._selectionCountEls = {};
    this._adoptEls = {};
    this._discoverEls = {};
  }

  async refresh() {
    if (!this.container) return;
    try {
      const res = await fetch(resolveUrl("/api/native/status"));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      this.status = (await res.json()) || {};
    } catch (_err) {
      this.status = {};
    }
    this.render();
  }

  _setState(provider, state, message, detail) {
    const section = this._sections[provider];
    if (section) section.dataset.state = state;
    const statusText = this._statusEls[provider];
    if (!statusText) return;
    // `state` is a finite contract (loading/empty/error/success) that the CSS
    // coverage guard expands to the matching `is-<state>` tone rules.
    statusText.className =
      state === "idle"
        ? "native-discovery-status"
        : `native-discovery-status is-${state}`;
    if (message !== undefined) statusText.textContent = message;
    if (detail) statusText.textContent = `${statusText.textContent} ${detail}`.trim();
  }

  render() {
    if (!this.container) return;
    const doc = this.documentRef;
    this.container.innerHTML = "";
    this._sections = {};
    this._deviceLists = {};
    this._statusEls = {};
    this._enabledEls = {};
    this._selectAllEls = {};
    this._selectionCountEls = {};
    this._adoptEls = {};
    this._discoverEls = {};

    for (const provider of this.providers) {
      const section = doc.createElement("div");
      section.className = "native-discovery-section";
      section.id = `native-discovery-${provider}`;
      section.dataset.provider = provider;
      section.dataset.state = "idle";
      this._sections[provider] = section;

      const configured = Boolean(this.status[`${provider}_configured`]);
      const ingestion = Boolean(this.status[`${provider}_native_ingestion`]);

      const header = doc.createElement("div");
      header.className = "native-provider-header";

      const heading = doc.createElement("div");
      heading.className = "native-provider-heading";

      const title = doc.createElement("span");
      title.className = "native-discovery-title";
      title.textContent = `${providerLabel(provider)} cameras`;
      heading.appendChild(title);

      const pill = doc.createElement("span");
      pill.className = "native-provider-status-pill";
      if (!configured) {
        pill.classList.add("is-unconfigured");
        pill.textContent = "Not connected";
      } else if (ingestion) {
        pill.classList.add("is-configured", "is-enabled");
        pill.textContent = "Ingestion enabled";
      } else {
        pill.classList.add("is-configured", "is-disabled");
        pill.textContent = "Ingestion disabled";
      }
      heading.appendChild(pill);
      header.appendChild(heading);

      const discoverButton = doc.createElement("button");
      discoverButton.className = "btn btn-sm btn-native-discover";
      discoverButton.id = `btn-native-discover-${provider}`;
      discoverButton.textContent = NATIVE_DISCOVERY_LABELS.discover;
      discoverButton.disabled = !configured;
      discoverButton.addEventListener("click", () => {
        this.discover(provider);
      });
      header.appendChild(discoverButton);
      this._discoverEls[provider] = discoverButton;
      section.appendChild(header);

      const toolbar = doc.createElement("div");
      toolbar.className = "native-device-toolbar";

      const selectAllLabel = doc.createElement("label");
      selectAllLabel.className = "native-select-all-label";
      const selectAll = doc.createElement("input");
      selectAll.type = "checkbox";
      selectAll.id = `native-select-all-${provider}`;
      selectAll.addEventListener("change", () => this._toggleSelectAll(provider));
      selectAllLabel.appendChild(selectAll);
      const selectAllText = doc.createElement("span");
      selectAllText.textContent = "Select all";
      selectAllLabel.appendChild(selectAllText);
      toolbar.appendChild(selectAllLabel);
      this._selectAllEls[provider] = selectAll;

      const selectionCount = doc.createElement("span");
      selectionCount.className = "native-selection-count";
      selectionCount.textContent = "0 selected";
      toolbar.appendChild(selectionCount);
      this._selectionCountEls[provider] = selectionCount;
      section.appendChild(toolbar);

      const list = doc.createElement("div");
      list.className = "native-device-list";
      list.id = `native-device-list-${provider}`;
      section.appendChild(list);
      this._deviceLists[provider] = list;

      const adoptRow = doc.createElement("div");
      adoptRow.className = "native-adopt-row";

      const enabledLabel = doc.createElement("label");
      enabledLabel.className = "native-adopt-enabled-label";
      const enabledInput = doc.createElement("input");
      enabledInput.type = "checkbox";
      enabledInput.className = "native-adopt-enabled";
      enabledInput.id = `native-adopt-enabled-${provider}`;
      enabledInput.checked = true;
      enabledLabel.appendChild(enabledInput);
      const enabledText = doc.createElement("span");
      enabledText.textContent = "Enable adopted cameras";
      enabledLabel.appendChild(enabledText);
      adoptRow.appendChild(enabledLabel);
      this._enabledEls[provider] = enabledInput;

      const adoptButton = doc.createElement("button");
      adoptButton.className = "btn btn-sm btn-primary btn-native-adopt";
      adoptButton.id = `btn-native-adopt-${provider}`;
      adoptButton.textContent = NATIVE_DISCOVERY_LABELS.adopt;
      adoptButton.disabled = true;
      adoptButton.addEventListener("click", () => {
        this.adopt(provider);
      });
      adoptRow.appendChild(adoptButton);
      this._adoptEls[provider] = adoptButton;
      section.appendChild(adoptRow);

      const statusText = doc.createElement("span");
      statusText.className = "native-discovery-status";
      statusText.id = `native-discovery-status-${provider}`;
      section.appendChild(statusText);
      this._statusEls[provider] = statusText;

      this.container.appendChild(section);
    }

    for (const provider of this.providers) {
      if (Array.isArray(this.devices[provider])) {
        this.renderDevices(provider, this.devices[provider]);
      }
    }
  }

  renderDevices(provider, cameras) {
    const list = this._deviceLists[provider];
    if (!list) return;
    const doc = this.documentRef;
    list.innerHTML = "";

    for (const camera of Array.isArray(cameras) ? cameras : []) {
      const row = doc.createElement("div");
      row.className = "native-device-row";
      row.dataset.deviceId = String(camera.id);
      row.dataset.provider = String(provider);
      row.dataset.initialIcon = normalizeEmoji(camera.icon_custom);

      const select = doc.createElement("input");
      select.type = "checkbox";
      select.className = "native-device-select";
      select.dataset.deviceId = String(camera.id);
      select.dataset.provider = String(provider);
      select.addEventListener("change", () => this._updateSelection(provider));
      row.appendChild(select);

      const emoji = createEmojiInput({
        documentRef: doc,
        value: camera.icon_custom || "",
        placeholder: camera.icon || "📷",
        title: "Camera display emoji",
      });
      emoji.classList.add("native-device-emoji");
      emoji.dataset.deviceId = String(camera.id);
      row.appendChild(emoji);

      const identity = doc.createElement("div");
      identity.className = "native-device-identity";

      const name = doc.createElement("span");
      name.className = "native-device-name";
      name.textContent = camera.name || camera.id;
      identity.appendChild(name);

      const model = doc.createElement("span");
      model.className = "native-device-model";
      model.textContent = camera.model || camera.family || "Unknown model";
      identity.appendChild(model);
      row.appendChild(identity);

      const status = doc.createElement("span");
      status.className = `native-device-status ${deviceTone(camera)}`;
      status.textContent = deviceStatus(camera);
      row.appendChild(status);

      const providerSpan = doc.createElement("span");
      providerSpan.className = "native-device-provider";
      providerSpan.textContent = camera.provider || provider;
      row.appendChild(providerSpan);

      const idSpan = doc.createElement("span");
      idSpan.className = "native-device-id visually-hidden";
      idSpan.textContent = String(camera.id);
      row.appendChild(idSpan);

      if (camera.adopted) {
        const adoptedSpan = doc.createElement("span");
        adoptedSpan.className = "native-device-adopted";
        adoptedSpan.textContent = "Adopted";
        row.appendChild(adoptedSpan);
      }

      list.appendChild(row);
    }

    this._updateSelection(provider);
  }

  _selectedRows(provider) {
    const list = this._deviceLists[provider];
    if (!list) return [];
    return Array.from(list.querySelectorAll(".native-device-select")).filter((box) => box.checked);
  }

  _toggleSelectAll(provider) {
    const selectAll = this._selectAllEls[provider];
    const list = this._deviceLists[provider];
    if (!selectAll || !list) return;
    list.querySelectorAll(".native-device-select").forEach((box) => {
      box.checked = Boolean(selectAll.checked);
    });
    this._updateSelection(provider);
  }

  _updateSelection(provider) {
    const list = this._deviceLists[provider];
    if (!list) return;
    const boxes = Array.from(list.querySelectorAll(".native-device-select"));
    const checked = boxes.filter((box) => box.checked);
    const count = checked.length;

    const adoptButton = this._adoptEls[provider];
    if (adoptButton) adoptButton.disabled = count === 0;

    const countEl = this._selectionCountEls[provider];
    if (countEl) countEl.textContent = `${count} selected`;

    const selectAll = this._selectAllEls[provider];
    if (selectAll) {
      selectAll.checked = boxes.length > 0 && count === boxes.length;
      selectAll.indeterminate = count > 0 && count < boxes.length;
    }
  }

  _normalizeDevices(provider, devices) {
    const normalized = [];
    for (const device of Array.isArray(devices) ? devices : []) {
      if (!device || typeof device !== "object") continue;
      const id = device.id ?? device.mac ?? device.device_api_id ?? device.device_id;
      if (id === undefined || id === null || String(id) === "") continue;
      normalized.push({
        id: String(id),
        name: device.name || device.nickname || String(id),
        model: device.model ?? device.product_model ?? null,
        family: device.family ?? device.kind ?? null,
        online: typeof device.online === "boolean" ? device.online : null,
        connection_status:
          typeof device.connection_status === "string" ? device.connection_status : null,
        provider,
        adopted: false,
        icon: typeof device.icon === "string" ? device.icon : null,
        icon_custom: typeof device.icon_custom === "string" ? device.icon_custom : null,
      });
    }
    return normalized;
  }

  async _post(path, body) {
    const res = await fetch(resolveUrl(path), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = {};
    try {
      data = (await res.json()) || {};
    } catch (_err) {
      data = {};
    }
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  async discover(provider) {
    const discoverButton = this._discoverEls[provider];
    if (discoverButton) discoverButton.disabled = true;
    this._setState(provider, "loading", "Discovering cameras…");
    try {
      const data = await this._post("/api/native/discover", { provider });
      let cameras = Array.isArray(data.cameras) ? data.cameras : null;
      if (cameras === null) {
        cameras = this._normalizeDevices(provider, data.devices);
      }
      this.devices[provider] = cameras;
      this.renderDevices(provider, cameras);
      if (cameras.length === 0) {
        this._setState(provider, "empty", "No cameras found for this account.");
      } else {
        this._setState(provider, "success", `${cameras.length} camera(s) found.`);
      }
    } catch (err) {
      this._setState(provider, "error", err.message || "Discovery failed.");
    } finally {
      if (discoverButton) discoverButton.disabled = false;
    }
  }

  _collectIcons(provider, selectedIds) {
    const list = this._deviceLists[provider];
    const icons = {};
    if (!list) return icons;
    const selected = new Set((selectedIds || []).map(String));
    list.querySelectorAll(".native-device-row").forEach((row) => {
      const deviceId = String(row.dataset.deviceId);
      if (!selected.has(deviceId)) return;
      const input = row.querySelector(".native-device-emoji");
      const value = normalizeEmoji(input ? input.value : "");
      const initial = normalizeEmoji(row.dataset.initialIcon);
      if (value) {
        icons[deviceId] = value;
      } else if (initial) {
        // An explicitly cleared custom icon sends "" so the API clears it.
        icons[deviceId] = "";
      }
    });
    return icons;
  }

  async adopt(provider) {
    const selected = this._selectedRows(provider).map((box) => String(box.dataset.deviceId));
    if (selected.length === 0) {
      this._setState(provider, "idle", "Select at least one camera.");
      return;
    }

    const enabledEl = this._enabledEls[provider];
    const enabled = enabledEl ? Boolean(enabledEl.checked) : true;
    const body = { provider, device_ids: selected, enabled };
    const icons = this._collectIcons(provider, selected);
    if (Object.keys(icons).length > 0) body.icons = icons;

    try {
      const data = await this._post("/api/native/adopt", body);
      const count = Array.isArray(data.adopted) ? data.adopted.length : selected.length;
      let text = `${count} camera(s) adopted. Native ingestion enabled.`;
      if (data.restart_required) {
        text += ` ${NATIVE_DISCOVERY_LABELS.restart}`;
        const detail = data.activation && data.activation.detail;
        if (detail) text += ` (${detail})`;
      }
      this._setState(provider, "success", text);
      this.markAdopted(provider, selected);
      if (typeof this.onAdopted === "function") this.onAdopted(data);
    } catch (err) {
      this._setState(provider, "error", err.message || "Adoption failed.");
    }
  }

  markAdopted(provider, deviceIds) {
    const adopted = new Set((deviceIds || []).map(String));
    const cameras = Array.isArray(this.devices[provider]) ? this.devices[provider] : [];
    for (const camera of cameras) {
      if (adopted.has(String(camera.id))) camera.adopted = true;
    }
    this.renderDevices(provider, cameras);
  }
}
