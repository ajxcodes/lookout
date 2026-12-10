/**
 * Accessible notification stack with preview, download, error detail, action
 * buttons and auto-dismiss. Layout is entirely class-driven (no inline layout
 * writes). One stack serves capture previews and every mutation outcome.
 */

export class ToastCenter {
  constructor({ container = null } = {}) {
    this.container = container;
    this.toasts = [];
  }

  ensureContainer() {
    if (!this.container) {
      this.container = document.getElementById("capture-toast-stack");
    }
    return this.container;
  }

  /**
   * Show one toast. `timeoutMs: null` means the kind decides: errors stay until
   * dismissed (or replaced), everything else auto-dismisses after 6s.
   */
  show({
    kind = "success",
    title = "",
    message = "",
    previewUrl = null,
    previewKind = "image",
    videoUrl = null,
    downloadUrl = null,
    filename = "capture",
    timeoutMs = null,
    action = null,
    key = null,
    keepOnAction = false,
  } = {}) {
    const stack = this.ensureContainer();

    // Key-based dedupe: the newest toast replaces any earlier one with the
    // same key, so a repeated load failure never piles up.
    if (key !== null && key !== undefined) {
      this.toasts
        .filter((entry) => entry.key === key)
        .slice()
        .forEach((entry) => entry.remove());
    }

    const toast = document.createElement("div");
    toast.className = "capture-toast";
    if (kind === "error") toast.classList.add("capture-toast-error");
    else if (kind === "progress") toast.classList.add("capture-toast-progress");
    else if (kind === "info") toast.classList.add("capture-toast-info");
    else toast.classList.add("capture-toast-success");
    toast.dataset.kind = kind;
    toast.setAttribute("role", kind === "error" ? "alert" : "status");

    const header = document.createElement("div");
    header.className = "capture-toast-header";
    const titleEl = document.createElement("span");
    titleEl.className = "capture-toast-title";
    titleEl.textContent = title;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "capture-toast-close";
    close.textContent = "✕";
    close.setAttribute("aria-label", "Dismiss notification");
    header.appendChild(titleEl);
    header.appendChild(close);
    toast.appendChild(header);

    if (message) {
      const messageEl = document.createElement("div");
      messageEl.className = "capture-toast-message";
      messageEl.textContent = message;
      toast.appendChild(messageEl);
    }

    if (previewKind === "video" || videoUrl) {
      const video = document.createElement("video");
      video.className = "capture-toast-preview";
      video.controls = true;
      video.setAttribute("playsinline", "");
      video.src = videoUrl || previewUrl || "";
      toast.appendChild(video);
    } else if (previewUrl) {
      const img = document.createElement("img");
      img.className = "capture-toast-preview";
      img.src = previewUrl;
      img.alt = "Capture preview";
      toast.appendChild(img);
    }

    const actions = document.createElement("div");
    actions.className = "capture-toast-actions";
    if (downloadUrl) {
      const link = document.createElement("a");
      link.className = "capture-toast-link";
      link.href = downloadUrl;
      link.setAttribute("download", filename || "capture");
      link.textContent = "Download";
      actions.appendChild(link);
    }
    toast.appendChild(actions);

    let timer = null;
    const remove = () => {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (toast.parentNode) toast.parentNode.removeChild(toast);
      this.toasts = this.toasts.filter((entry) => entry.element !== toast);
    };
    close.addEventListener("click", remove);
    toast.remove = remove;

    if (action && action.label) {
      const actionBtn = document.createElement("button");
      actionBtn.type = "button";
      actionBtn.className = "capture-toast-action";
      actionBtn.textContent = action.label;
      actionBtn.addEventListener("click", () => {
        try {
          if (typeof action.onClick === "function") action.onClick();
        } finally {
          if (!keepOnAction) remove();
        }
      });
      actions.appendChild(actionBtn);
    }

    if (stack) stack.appendChild(toast);
    const effectiveTimeout =
      timeoutMs === null ? (kind === "error" ? 0 : 6000) : timeoutMs;
    if (effectiveTimeout > 0) timer = setTimeout(remove, effectiveTimeout);

    const entry = { element: toast, remove, key };
    this.toasts.push(entry);
    return entry;
  }

  /** Remove every toast carrying `key` (used to clear a recovered surface). */
  removeKey(key) {
    this.toasts
      .filter((entry) => entry.key === key)
      .slice()
      .forEach((entry) => entry.remove());
  }
}
