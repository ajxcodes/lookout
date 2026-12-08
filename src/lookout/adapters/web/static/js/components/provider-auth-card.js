/**
 * Shared provider authentication component.
 *
 * One panel renders the provider cards, the credentials modal, the 2FA modal,
 * and every /api/auth/* request. The Setup Wizard and System Administration
 * both mount this component so the action set, status vocabulary, and wording
 * can never drift between the two surfaces.
 */
import { resolveUrl } from "../utils/url.js";

export const PROVIDER_AUTH_ACTIONS = [
  "Adopt Stream",
  "Authenticate",
  "Rotate credentials",
  "Log out",
  "Test",
];

const STATUS_LABELS = {
  pre_authenticated: "Connected (Pre-authenticated)",
  authenticated: "Connected (Authenticated)",
  connected: "Connected",
  "2fa_required": "2FA required",
  logged_out: "Logged out",
  error: "Authentication error",
  disconnected: "Disconnected",
  unknown: "Unconfigured",
};

/** Single mapping from an auth status value to the badge text. */
export function providerStatusLabel(status) {
  if (status === undefined || status === null || status === "") return STATUS_LABELS.unknown;
  return STATUS_LABELS[status] || STATUS_LABELS.unknown;
}

function statusTone(status) {
  if (status === "pre_authenticated" || status === "authenticated" || status === "connected") {
    return "success";
  }
  if (status === "2fa_required") return "warning";
  if (status === "error") return "error";
  return "muted";
}

const STATUS_COLORS = {
  success: { background: "#10b981", color: "#ffffff" },
  warning: { background: "#f59e0b", color: "#ffffff" },
  error: { background: "#ef4444", color: "#ffffff" },
  muted: { background: "var(--bg-subtle)", color: "var(--text-muted)" },
};

// Stable key -> DOM id/payload map. Provider-specific fields stay manifest-driven;
// only the identifier wiring is fixed so existing selectors keep working.
const FIELD_MAP = {
  email: { id: "cred-email", payload: "email", type: "email" },
  password: { id: "cred-password", payload: "password", type: "password" },
  key_id: { id: "cred-api-id", payload: "api_id", type: "text" },
  api_id: { id: "cred-api-id", payload: "api_id", type: "text" },
  api_key: { id: "cred-api-key", payload: "api_key", type: "password" },
};

const DEFAULT_AUTH_FIELDS = [
  { key: "email", label: "Email", type: "email", required: true },
  { key: "password", label: "Password", type: "password", required: true },
];

const KNOWN_FIELD_IDS = ["cred-email", "cred-password", "cred-api-id", "cred-api-key"];

function providerLabel(providerId) {
  if (!providerId) return "Provider";
  return providerId.charAt(0).toUpperCase() + providerId.slice(1);
}

export class ProviderAuthPanel {
  constructor({
    container,
    onAdopt = null,
    adoptMode = "callback",
    onStatusChange = null,
    onAuthComplete = null,
    documentRef = document,
    modalRoot = document.body,
  } = {}) {
    this.container = container || null;
    this.onAdopt = onAdopt;
    this.adoptMode = adoptMode;
    this.onStatusChange = onStatusChange;
    this.onAuthComplete = onAuthComplete;
    this.documentRef = documentRef;
    this.modalRoot = modalRoot || documentRef.body;

    this.manifests = [];
    this.statusById = {};
    this.activeCredentialProvider = null;
    this.activeFields = [];
    this.forceAuth = false;
    this.active2faProvider = null;
    this.active2faSessionId = null;
    this.countdownTimer = null;

    this.credentialsModal = this._buildCredentialsModal();
    this.modal2fa = this._build2faModal();
  }

  // ---------------------------------------------------------------------------
  // Card rendering
  // ---------------------------------------------------------------------------

  async refresh() {
    if (!this.container) return;
    let manifests = [];
    try {
      const res = await fetch(resolveUrl("/api/providers"));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      manifests = this._dedupe(data.providers || []);
    } catch (err) {
      this.manifests = [];
      this.statusById = {};
      this._renderError(
        "Unable to load the provider list. Go back and re-enter this step to retry."
      );
      return;
    }

    const statuses = await Promise.all(
      manifests.map(async (manifest) => {
        const providerId = manifest.id;
        try {
          const res = await fetch(resolveUrl(`/api/auth/${providerId}/status`));
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          return { id: providerId, data: (await res.json()) || {} };
        } catch (_err) {
          return { id: providerId, data: { status: "unknown" } };
        }
      })
    );

    this.statusById = {};
    statuses.forEach(({ id, data }) => {
      this.statusById[id] = data;
    });
    this.manifests = manifests;
    this.renderCards(manifests, this.statusById);
    if (this.onStatusChange) this.onStatusChange(this.statusById);
  }

  _dedupe(providers) {
    const seen = new Set();
    return (providers || []).filter((prov) => {
      if (!prov || !prov.id || seen.has(prov.id)) return false;
      seen.add(prov.id);
      return true;
    });
  }

  _renderError(message) {
    this.container.innerHTML = "";
    const el = this.documentRef.createElement("p");
    el.className = "provider-placeholder";
    el.style.fontSize = "0.75rem";
    el.style.color = "var(--text-muted)";
    el.textContent = message;
    this.container.appendChild(el);
  }

  renderCards(manifests, statusReport) {
    if (!this.container) return;
    this.container.innerHTML = "";
    if (!manifests.length) {
      this._renderError("No stream providers are registered.");
      return;
    }

    manifests.forEach((manifest) => {
      const id = manifest.id;
      const displayName = manifest.display_name || manifest.name || id;
      const status = statusReport[id] || {};

      const card = this.documentRef.createElement("div");
      card.className = "provider-auth-card";
      card.id = `card-provider-${id}`;
      card.dataset.providerId = id;
      card.style.border = "1px solid var(--border-subtle)";
      card.style.borderRadius = "var(--radius-md)";
      card.style.padding = "var(--space-sm)";
      card.style.background = "var(--bg-surface)";

      const header = this.documentRef.createElement("div");
      header.style.display = "flex";
      header.style.justifyContent = "space-between";
      header.style.alignItems = "center";
      header.style.marginBottom = "var(--space-xs)";

      const title = this.documentRef.createElement("span");
      title.style.fontWeight = "600";
      title.style.fontSize = "0.8125rem";
      title.textContent = displayName;

      const badge = this.documentRef.createElement("span");
      badge.className = "badge provider-auth-badge";
      badge.id = `badge-${id}-status`;
      badge.style.fontSize = "0.6875rem";
      badge.style.padding = "2px 6px";
      badge.style.borderRadius = "4px";
      const colors = STATUS_COLORS[statusTone(status.status)];
      badge.style.background = colors.background;
      badge.style.color = colors.color;
      badge.textContent = providerStatusLabel(status.status);

      header.appendChild(title);
      header.appendChild(badge);

      const desc = this.documentRef.createElement("div");
      desc.id = `desc-${id}`;
      desc.style.fontSize = "0.75rem";
      desc.style.color = "var(--text-muted)";
      desc.style.marginBottom = "var(--space-xs)";
      desc.textContent = manifest.description || "";

      card.appendChild(header);
      card.appendChild(desc);

      (manifest.auth_guidance || []).forEach((line) => {
        const guidance = this.documentRef.createElement("div");
        guidance.className = "provider-auth-guidance";
        guidance.style.fontSize = "0.6875rem";
        guidance.style.color = "var(--text-muted)";
        guidance.style.marginBottom = "var(--space-xs)";
        guidance.textContent = line;
        card.appendChild(guidance);
      });

      const row = this.documentRef.createElement("div");
      row.style.display = "flex";
      row.style.gap = "var(--space-xs)";
      row.style.flexWrap = "wrap";

      const handlers = [
        () => this._handleAdopt(manifest),
        () => this.startAuth(id, false),
        () => this.startAuth(id, true),
        () => this.logoutProvider(id),
        () => this.testProvider(id),
      ];
      const ids = [`btn-adopt-${id}`, `btn-auth-${id}`, `btn-rotate-${id}`, `btn-logout-${id}`, `btn-test-${id}`];
      PROVIDER_AUTH_ACTIONS.forEach((label, index) => {
        const button = this._makeButton(ids[index], label, label === "Authenticate");
        button.addEventListener("click", handlers[index]);
        row.appendChild(button);
      });

      const testResult = this.documentRef.createElement("div");
      testResult.id = `test-result-${id}`;
      testResult.style.fontSize = "0.6875rem";
      testResult.style.marginTop = "var(--space-xs)";

      card.appendChild(row);
      card.appendChild(testResult);
      this.container.appendChild(card);
    });
  }

  _makeButton(buttonId, label, primary = false) {
    const button = this.documentRef.createElement("button");
    button.className = primary ? "btn btn-sm btn-primary" : "btn btn-sm";
    button.id = buttonId;
    button.type = "button";
    button.style.fontSize = "0.75rem";
    button.style.padding = "3px 8px";
    button.textContent = label;
    return button;
  }

  // ---------------------------------------------------------------------------
  // Adopt / logout / test
  // ---------------------------------------------------------------------------

  async _handleAdopt(manifest) {
    if (this.onAdopt) {
      this.onAdopt(manifest);
      return;
    }
    if (this.adoptMode !== "api") return;

    const resultEl = this.documentRef.getElementById(`test-result-${manifest.id}`);
    const id = manifest.id;
    try {
      const res = await fetch(resolveUrl("/api/auth/adopt"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: id,
          stream_url: manifest.default_stream_url || `rtsp://localhost:8554/${id}`,
          camera_id: `${id}-camera`,
          camera_name: manifest.default_camera_name || manifest.display_name || manifest.name || id,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (resultEl) {
        resultEl.textContent = res.ok ? "Adopted stream" : data.detail || "Adopt failed";
        resultEl.style.color = res.ok ? "#10b981" : "#ef4444";
      }
    } catch (_err) {
      if (resultEl) {
        resultEl.textContent = "Adopt failed";
        resultEl.style.color = "#ef4444";
      }
    }
  }

  async logoutProvider(providerId) {
    try {
      const res = await fetch(resolveUrl(`/api/auth/${providerId}/logout`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (res.ok) await this.refresh();
    } catch (err) {
      console.warn(`logout failed for ${providerId}:`, err);
    }
  }

  async testProvider(providerId) {
    const button = this.documentRef.getElementById(`btn-test-${providerId}`);
    const resultEl = this.documentRef.getElementById(`test-result-${providerId}`);
    if (button) button.disabled = true;
    if (resultEl) {
      resultEl.textContent = "Testing...";
      resultEl.style.color = "inherit";
    }
    try {
      const res = await fetch(resolveUrl(`/api/auth/${providerId}/test-connection`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = await res.json().catch(() => ({}));
      const reachable = Boolean(data.reachable);
      if (resultEl) {
        resultEl.textContent = reachable ? "Reachable" : "Failed";
        resultEl.style.color = reachable ? "#10b981" : "#ef4444";
      }
    } catch (_err) {
      if (resultEl) {
        resultEl.textContent = "Failed";
        resultEl.style.color = "#ef4444";
      }
    } finally {
      if (button) button.disabled = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Credentials modal
  // ---------------------------------------------------------------------------

  async startAuth(providerId, force = false) {
    if (!this.manifests.some((manifest) => manifest.id === providerId)) {
      await this.refresh();
    }
    const manifest = this.manifests.find((entry) => entry.id === providerId);
    if (!manifest) return;

    this.activeCredentialProvider = providerId;
    this.forceAuth = Boolean(force);

    const title = this.documentRef.getElementById("cred-title");
    if (title) {
      title.textContent = force ? `Rotate ${providerId.toUpperCase()} credentials` : `${providerId.toUpperCase()} Login`;
    }
    const desc = this.documentRef.getElementById("cred-desc");
    if (desc) {
      desc.textContent = force
        ? "Re-enter your credentials to issue fresh tokens. Existing credentials are replaced."
        : "Enter your real provider credentials to issue authentication tokens.";
    }

    const fields =
      Array.isArray(manifest.auth_fields) && manifest.auth_fields.length
        ? manifest.auth_fields
        : DEFAULT_AUTH_FIELDS;
    this._applyCredentialFields(fields, manifest);

    const status = this.documentRef.getElementById("cred-status");
    if (status) {
      status.textContent = "";
      status.style.color = "inherit";
    }
    const submit = this.documentRef.getElementById("btn-cred-submit");
    if (submit) {
      submit.disabled = false;
      submit.textContent = "Authenticate";
    }
    this._showModal(this.credentialsModal);
  }

  _applyCredentialFields(fields, manifest) {
    const guidance = this.documentRef.getElementById("cred-guidance");
    if (guidance) {
      guidance.innerHTML = "";
      (manifest.auth_guidance || []).forEach((line) => {
        const el = this.documentRef.createElement("p");
        el.className = "provider-auth-guidance";
        el.style.fontSize = "0.75rem";
        el.style.color = "#94a3b8";
        el.style.margin = "0";
        el.textContent = line;
        guidance.appendChild(el);
      });
    }

    KNOWN_FIELD_IDS.forEach((id) => {
      const group = this.documentRef.getElementById(`${id}-group`);
      if (group) group.style.display = "none";
    });
    const devGroup = this.documentRef.getElementById("cred-developer-keys");
    if (devGroup) devGroup.style.display = "none";

    this.activeFields = [];
    fields.forEach((field) => {
      const mapped = FIELD_MAP[field.key] || {
        id: `cred-${field.key}`,
        payload: field.key,
        type: field.type || "text",
      };
      const group = this.documentRef.getElementById(`${mapped.id}-group`);
      const input = this.documentRef.getElementById(mapped.id);
      const labelEl = this.documentRef.getElementById(`${mapped.id}-label`);
      if (labelEl && field.label) labelEl.textContent = field.label;
      if (input) {
        input.value = "";
        if (field.type) input.type = field.type;
      }
      if (group) group.style.display = "block";
      if (mapped.id === "cred-api-id" || mapped.id === "cred-api-key") {
        if (devGroup) devGroup.style.display = "block";
      }
      this.activeFields.push({
        id: mapped.id,
        payload: mapped.payload,
        label: field.label || mapped.payload,
        required: Boolean(field.required),
        type: field.type || mapped.type || "text",
      });
    });
  }

  closeCredentialsModal() {
    this._hideModal(this.credentialsModal);
    this._clearCredentialInputs();
    this.activeCredentialProvider = null;
  }

  _clearCredentialInputs() {
    KNOWN_FIELD_IDS.forEach((id) => {
      const input = this.documentRef.getElementById(id);
      if (input) input.value = "";
    });
  }

  _statusError(message) {
    const status = this.documentRef.getElementById("cred-status");
    if (status) {
      status.textContent = message;
      status.style.color = "#ef4444";
    }
  }

  async submitCredentials() {
    const providerId = this.activeCredentialProvider;
    if (!providerId) return;

    const credentials = { force: this.forceAuth };
    const missing = [];
    this.activeFields.forEach((field) => {
      const input = this.documentRef.getElementById(field.id);
      const raw = input && input.value !== undefined ? String(input.value) : "";
      const value = field.type === "password" ? raw : raw.trim();
      if (field.required && !value) {
        missing.push(field.label);
        return;
      }
      if (value !== "") credentials[field.payload] = value;
    });
    if (missing.length) {
      this._statusError(`${missing[0]} is required.`);
      return;
    }

    const submit = this.documentRef.getElementById("btn-cred-submit");
    if (submit) {
      submit.disabled = true;
      submit.textContent = "Authenticating...";
    }

    try {
      const url = this.forceAuth
        ? `/api/auth/${providerId}/rotate`
        : `/api/auth/${providerId}/login`;
      const res = await fetch(resolveUrl(url), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(credentials),
      });
      const data = await res.json();

      if (data.status === "2fa_required") {
        this.closeCredentialsModal();
        this.open2faModal(providerId, data.session_id, data.message);
      } else if (data.status === "authenticated" || data.status === "pre_authenticated") {
        this.closeCredentialsModal();
        this.forceAuth = false;
        await this.refresh();
        if (this.onAuthComplete) this.onAuthComplete(providerId, data.status);
      } else {
        this._statusError(data.message || "Authentication failed");
      }
    } catch (err) {
      this._statusError(`Authentication error: ${err.message}`);
    } finally {
      if (submit) {
        submit.disabled = false;
        submit.textContent = "Authenticate";
      }
    }
  }

  // ---------------------------------------------------------------------------
  // 2FA modal
  // ---------------------------------------------------------------------------

  open2faModal(providerId, sessionId, message) {
    this.active2faProvider = providerId;
    this.active2faSessionId = sessionId || null;

    const title = this.documentRef.getElementById("modal-2fa-title");
    if (title) title.textContent = `${providerLabel(providerId)} 2FA Verification`;
    const desc = this.documentRef.getElementById("modal-2fa-desc");
    if (desc) {
      desc.textContent =
        message || "Enter the one-time code from your email, text message, or authenticator app.";
    }
    const codeInput = this.documentRef.getElementById("code-2fa");
    if (codeInput) codeInput.value = "";
    const status = this.documentRef.getElementById("status-2fa");
    if (status) {
      status.textContent = "";
      status.style.color = "inherit";
    }
    this._showModal(this.modal2fa);

    let timeLeft = 60;
    if (this.countdownTimer) clearInterval(this.countdownTimer);
    const countdown = this.documentRef.getElementById("countdown-2fa");
    if (countdown) countdown.textContent = `Expires in: ${timeLeft}s`;
    this.countdownTimer = setInterval(() => {
      timeLeft -= 1;
      if (countdown) {
        countdown.textContent = timeLeft > 0 ? `Expires in: ${timeLeft}s` : "Code expired";
      }
      if (timeLeft <= 0) clearInterval(this.countdownTimer);
    }, 1000);
  }

  close2faModal() {
    this._hideModal(this.modal2fa);
    if (this.countdownTimer) {
      clearInterval(this.countdownTimer);
      this.countdownTimer = null;
    }
    const codeInput = this.documentRef.getElementById("code-2fa");
    if (codeInput) codeInput.value = "";
    this.active2faProvider = null;
    this.active2faSessionId = null;
  }

  _status2fa(message, color = "inherit") {
    const status = this.documentRef.getElementById("status-2fa");
    if (status) {
      status.textContent = message;
      status.style.color = color;
    }
  }

  async resend2fa() {
    const providerId = this.active2faProvider;
    if (!providerId) return;
    this._status2fa("Resending 2FA code...");
    try {
      const res = await fetch(resolveUrl(`/api/auth/${providerId}/resend`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: this.active2faSessionId }),
      });
      const data = await res.json();
      this._status2fa(
        data.message || "A new code was requested.",
        data.status === "error" ? "#ef4444" : "inherit"
      );
    } catch (err) {
      this._status2fa(`Resend error: ${err.message}`, "#ef4444");
    }
  }

  async submit2fa() {
    const providerId = this.active2faProvider;
    if (!providerId) return;
    const codeInput = this.documentRef.getElementById("code-2fa");
    const code = codeInput ? String(codeInput.value || "").trim() : "";
    if (!code) {
      this._status2fa("Please enter the 6-digit code", "#ef4444");
      return;
    }

    const button = this.documentRef.getElementById("btn-verify-2fa");
    if (button) {
      button.disabled = true;
      button.textContent = "Verifying...";
    }
    try {
      const res = await fetch(resolveUrl(`/api/auth/${providerId}/verify`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: this.active2faSessionId, code }),
      });
      const data = await res.json();
      if (data.status === "authenticated") {
        this.close2faModal();
        await this.refresh();
        if (this.onAuthComplete) this.onAuthComplete(providerId, data.status);
      } else {
        this._status2fa(data.message || "Invalid verification code", "#ef4444");
      }
    } catch (err) {
      this._status2fa(`Verification error: ${err.message}`, "#ef4444");
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = "Verify Code";
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Modal lifecycle
  // ---------------------------------------------------------------------------

  closeModals() {
    this.closeCredentialsModal();
    this.close2faModal();
  }

  destroy() {
    this.closeModals();
    [this.credentialsModal, this.modal2fa].forEach((modal) => {
      if (modal && modal.remove) modal.remove();
    });
    if (this.container) this.container.innerHTML = "";
    this.manifests = [];
    this.statusById = {};
  }

  _showModal(modal) {
    if (!modal) return;
    modal.style.display = "flex";
    const first = modal.querySelector("input");
    if (first && first.focus) first.focus();
  }

  _hideModal(modal) {
    if (!modal) return;
    modal.style.display = "none";
  }

  _handleModalKeydown(event, modal, closeFn) {
    if (!event) return;
    if (event.stopPropagation) event.stopPropagation();
    if (event.key === "Escape") {
      if (event.preventDefault) event.preventDefault();
      closeFn();
    } else if (event.key === "Tab") {
      this._trapFocus(event, modal);
    }
  }

  _trapFocus(event, modal) {
    if (!modal) return;
    const focusables = []
      .concat(modal.querySelectorAll("button"), modal.querySelectorAll("input"))
      .filter((el) => !el.disabled && this._isVisible(el));
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = this.documentRef.activeElement;
    if (event.shiftKey && active === first) {
      if (event.preventDefault) event.preventDefault();
      if (last.focus) last.focus();
    } else if (!event.shiftKey && active === last) {
      if (event.preventDefault) event.preventDefault();
      if (first.focus) first.focus();
    }
  }

  _isVisible(el) {
    let node = el;
    while (node) {
      if (node.style && node.style.display === "none") return false;
      node = node.parentNode;
    }
    return true;
  }

  _buildModalShell(id) {
    const backdrop = this.documentRef.createElement("div");
    backdrop.id = id;
    backdrop.className = "provider-auth-modal-backdrop";
    backdrop.setAttribute("role", "dialog");
    backdrop.setAttribute("aria-modal", "true");
    backdrop.style.display = "none";
    backdrop.style.position = "fixed";
    backdrop.style.inset = "0";
    backdrop.style.background = "rgba(0,0,0,0.6)";
    backdrop.style.alignItems = "center";
    backdrop.style.justifyContent = "center";
    backdrop.style.zIndex = "10000";

    const box = this.documentRef.createElement("div");
    box.className = "provider-auth-modal-box";
    box.style.background = "#1e293b";
    box.style.padding = "24px";
    box.style.borderRadius = "8px";
    box.style.maxWidth = "420px";
    box.style.width = "90%";
    box.style.color = "#fff";
    box.style.boxShadow = "0 10px 25px rgba(0,0,0,0.5)";
    backdrop.appendChild(box);
    return { backdrop, box };
  }

  _buildHeader(box, titleId, titleText, closeId, closeFn) {
    const header = this.documentRef.createElement("div");
    header.style.display = "flex";
    header.style.justifyContent = "space-between";
    header.style.alignItems = "center";
    header.style.marginBottom = "12px";

    const title = this.documentRef.createElement("h3");
    title.id = titleId;
    title.style.margin = "0";
    title.style.fontSize = "1.125rem";
    title.style.fontWeight = "600";
    title.textContent = titleText;

    const close = this.documentRef.createElement("button");
    close.className = "btn";
    close.id = closeId;
    close.type = "button";
    close.style.padding = "2px 8px";
    close.textContent = "✕";
    close.addEventListener("click", closeFn);

    header.appendChild(title);
    header.appendChild(close);
    box.appendChild(header);
  }

  _buildFieldGroup(box, inputId, labelText, type, parent) {
    const group = this.documentRef.createElement("div");
    group.id = `${inputId}-group`;
    group.className = "form-group";
    group.style.marginBottom = "12px";

    const label = this.documentRef.createElement("label");
    label.className = "form-label";
    label.id = `${inputId}-label`;
    label.style.display = "block";
    label.style.marginBottom = "4px";
    label.style.fontSize = "0.8125rem";
    label.textContent = labelText;

    const input = this.documentRef.createElement("input");
    input.className = "form-input";
    input.id = inputId;
    input.type = type;
    input.style.width = "100%";
    input.style.boxSizing = "border-box";

    group.appendChild(label);
    group.appendChild(input);
    (parent || box).appendChild(group);
    return group;
  }

  _buildCredentialsModal() {
    const { backdrop, box } = this._buildModalShell("modal-credentials");
    this._buildHeader(box, "cred-title", "Provider Login", "cred-close", () =>
      this.closeCredentialsModal()
    );

    const desc = this.documentRef.createElement("p");
    desc.id = "cred-desc";
    desc.style.fontSize = "0.875rem";
    desc.style.color = "#94a3b8";
    desc.style.marginBottom = "16px";
    desc.textContent = "Enter your provider credentials to issue real tokens.";
    box.appendChild(desc);

    this._buildFieldGroup(box, "cred-email", "Email", "email");
    this._buildFieldGroup(box, "cred-password", "Password", "password");

    const developerKeys = this.documentRef.createElement("div");
    developerKeys.id = "cred-developer-keys";
    developerKeys.style.display = "none";
    developerKeys.style.marginBottom = "12px";
    box.appendChild(developerKeys);
    this._buildFieldGroup(
      developerKeys,
      "cred-api-id",
      "Wyze Developer API Key ID",
      "text",
      developerKeys
    );
    this._buildFieldGroup(
      developerKeys,
      "cred-api-key",
      "Wyze Developer API Key",
      "password",
      developerKeys
    );

    const guidance = this.documentRef.createElement("div");
    guidance.id = "cred-guidance";
    guidance.style.display = "flex";
    guidance.style.flexDirection = "column";
    guidance.style.gap = "4px";
    guidance.style.marginBottom = "12px";
    box.appendChild(guidance);

    const status = this.documentRef.createElement("div");
    status.id = "cred-status";
    status.style.fontSize = "0.8125rem";
    status.style.marginBottom = "16px";
    box.appendChild(status);

    const footer = this.documentRef.createElement("div");
    footer.style.display = "flex";
    footer.style.justifyContent = "flex-end";
    footer.style.gap = "8px";

    const cancel = this.documentRef.createElement("button");
    cancel.className = "btn";
    cancel.id = "btn-cred-cancel";
    cancel.type = "button";
    cancel.textContent = "Cancel";
    cancel.addEventListener("click", () => this.closeCredentialsModal());

    const submit = this.documentRef.createElement("button");
    submit.className = "btn btn-primary";
    submit.id = "btn-cred-submit";
    submit.type = "button";
    submit.textContent = "Authenticate";
    submit.addEventListener("click", () => this.submitCredentials());

    footer.appendChild(cancel);
    footer.appendChild(submit);
    box.appendChild(footer);

    backdrop.addEventListener("keydown", (event) =>
      this._handleModalKeydown(event, backdrop, () => this.closeCredentialsModal())
    );

    this.modalRoot.appendChild(backdrop);
    return backdrop;
  }

  _build2faModal() {
    const { backdrop, box } = this._buildModalShell("modal-2fa");
    this._buildHeader(box, "modal-2fa-title", "Two-Factor Authentication", "modal-2fa-close", () =>
      this.close2faModal()
    );

    const desc = this.documentRef.createElement("p");
    desc.id = "modal-2fa-desc";
    desc.style.fontSize = "0.875rem";
    desc.style.color = "#94a3b8";
    desc.style.marginBottom = "16px";
    desc.textContent =
      "Enter the one-time code from your email, text message, or authenticator app.";
    box.appendChild(desc);

    this._buildFieldGroup(box, "code-2fa", "Verification Code", "text");

    const meta = this.documentRef.createElement("div");
    meta.style.display = "flex";
    meta.style.justifyContent = "space-between";
    meta.style.alignItems = "center";
    meta.style.marginBottom = "16px";
    meta.style.fontSize = "0.75rem";
    meta.style.color = "#94a3b8";

    const countdown = this.documentRef.createElement("span");
    countdown.id = "countdown-2fa";
    countdown.textContent = "Expires in: 60s";

    const resend = this.documentRef.createElement("button");
    resend.className = "btn-link";
    resend.id = "btn-resend-2fa";
    resend.type = "button";
    resend.style.background = "none";
    resend.style.border = "none";
    resend.style.color = "#38bdf8";
    resend.style.cursor = "pointer";
    resend.style.padding = "0";
    resend.textContent = "Resend Code";
    resend.addEventListener("click", () => this.resend2fa());

    meta.appendChild(countdown);
    meta.appendChild(resend);
    box.appendChild(meta);

    const status = this.documentRef.createElement("div");
    status.id = "status-2fa";
    status.style.fontSize = "0.8125rem";
    status.style.marginBottom = "16px";
    box.appendChild(status);

    const footer = this.documentRef.createElement("div");
    footer.style.display = "flex";
    footer.style.justifyContent = "flex-end";
    footer.style.gap = "8px";

    const cancel = this.documentRef.createElement("button");
    cancel.className = "btn";
    cancel.id = "btn-cancel-2fa";
    cancel.type = "button";
    cancel.textContent = "Cancel";
    cancel.addEventListener("click", () => this.close2faModal());

    const verify = this.documentRef.createElement("button");
    verify.className = "btn btn-primary";
    verify.id = "btn-verify-2fa";
    verify.type = "button";
    verify.textContent = "Verify Code";
    verify.addEventListener("click", () => this.submit2fa());

    footer.appendChild(cancel);
    footer.appendChild(verify);
    box.appendChild(footer);

    backdrop.addEventListener("keydown", (event) =>
      this._handleModalKeydown(event, backdrop, () => this.close2faModal())
    );

    this.modalRoot.appendChild(backdrop);
    return backdrop;
  }
}
