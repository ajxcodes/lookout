/**
 * Shared native camera discovery/adoption panel.
 *
 * Rendered by both the Setup Wizard's Step 2 and System Administration's
 * Integrations section so discovery, the device checklist, adoption, and the
 * restart notice can never drift between the two surfaces.
 */
import { resolveUrl } from "../utils/url.js";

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
    this._deviceLists = {};
    this._statusEls = {};
    this._enabledEls = {};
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

  render() {
    if (!this.container) return;
    const doc = this.documentRef;
    this.container.innerHTML = "";
    this._deviceLists = {};
    this._statusEls = {};
    this._enabledEls = {};

    for (const provider of this.providers) {
      const section = doc.createElement("div");
      section.className = "native-discovery-section";
      section.id = `native-discovery-${provider}`;

      const title = doc.createElement("div");
      title.className = "native-discovery-title";
      title.textContent = `${providerLabel(provider)} cameras`;
      section.appendChild(title);

      const configured = Boolean(this.status[`${provider}_configured`]);
      const statusLine = doc.createElement("span");
      statusLine.className = "native-discovery-provider-status";
      if (!configured) {
        statusLine.textContent = "Authenticate this provider first";
      } else {
        statusLine.textContent = this.status[`${provider}_native_ingestion`]
          ? "Native ingestion enabled"
          : "Native ingestion disabled";
      }
      section.appendChild(statusLine);

      const discoverButton = doc.createElement("button");
      discoverButton.className = "btn btn-sm btn-native-discover";
      discoverButton.id = `btn-native-discover-${provider}`;
      discoverButton.textContent = NATIVE_DISCOVERY_LABELS.discover;
      discoverButton.disabled = !configured;
      discoverButton.addEventListener("click", () => {
        this.discover(provider);
      });
      section.appendChild(discoverButton);

      const list = doc.createElement("div");
      list.className = "native-device-list";
      list.id = `native-device-list-${provider}`;
      section.appendChild(list);
      this._deviceLists[provider] = list;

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
      section.appendChild(enabledLabel);
      this._enabledEls[provider] = enabledInput;

      const adoptButton = doc.createElement("button");
      adoptButton.className = "btn btn-sm btn-primary btn-native-adopt";
      adoptButton.id = `btn-native-adopt-${provider}`;
      adoptButton.textContent = NATIVE_DISCOVERY_LABELS.adopt;
      adoptButton.addEventListener("click", () => {
        this.adopt(provider);
      });
      section.appendChild(adoptButton);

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

      const select = doc.createElement("input");
      select.type = "checkbox";
      select.className = "native-device-select";
      select.dataset.deviceId = String(camera.id);
      select.dataset.provider = String(provider);
      row.appendChild(select);

      const name = doc.createElement("span");
      name.className = "native-device-name";
      name.textContent = camera.name || camera.id;
      row.appendChild(name);

      const model = doc.createElement("span");
      model.className = "native-device-model";
      model.textContent = camera.model || camera.family || "Unknown model";
      row.appendChild(model);

      const status = doc.createElement("span");
      status.className = "native-device-status";
      status.textContent = deviceStatus(camera);
      row.appendChild(status);

      const providerSpan = doc.createElement("span");
      providerSpan.className = "native-device-provider";
      providerSpan.textContent = camera.provider || provider;
      row.appendChild(providerSpan);

      const idSpan = doc.createElement("span");
      idSpan.className = "native-device-id";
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
    const statusText = this._statusEls[provider];
    if (statusText) statusText.textContent = "Discovering cameras…";
    try {
      const data = await this._post("/api/native/discover", { provider });
      let cameras = Array.isArray(data.cameras) ? data.cameras : null;
      if (cameras === null) {
        cameras = this._normalizeDevices(provider, data.devices);
      }
      this.devices[provider] = cameras;
      this.renderDevices(provider, cameras);
      if (statusText) {
        statusText.textContent = `${cameras.length} camera(s) found.`;
      }
    } catch (err) {
      if (statusText) statusText.textContent = err.message || "Discovery failed.";
    }
  }

  async adopt(provider) {
    const statusText = this._statusEls[provider];
    const list = this._deviceLists[provider];
    const selected = [];
    if (list) {
      for (const box of list.querySelectorAll(".native-device-select")) {
        if (!box.checked) continue;
        const deviceId = box.dataset.deviceId;
        if (deviceId && !selected.includes(deviceId)) selected.push(deviceId);
      }
    }
    if (selected.length === 0) {
      if (statusText) statusText.textContent = "Select at least one camera.";
      return;
    }

    const enabledEl = this._enabledEls[provider];
    const enabled = enabledEl ? Boolean(enabledEl.checked) : true;
    try {
      const data = await this._post("/api/native/adopt", {
        provider,
        device_ids: selected,
        enabled,
      });
      const count = Array.isArray(data.adopted) ? data.adopted.length : selected.length;
      let text = `${count} camera(s) adopted. Native ingestion enabled.`;
      if (data.restart_required) {
        text += ` ${NATIVE_DISCOVERY_LABELS.restart}`;
        const detail = data.activation && data.activation.detail;
        if (detail) text += ` (${detail})`;
      }
      if (statusText) statusText.textContent = text;
      this.markAdopted(provider, selected);
      if (typeof this.onAdopted === "function") this.onAdopted(data);
    } catch (err) {
      if (statusText) statusText.textContent = err.message || "Adoption failed.";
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
