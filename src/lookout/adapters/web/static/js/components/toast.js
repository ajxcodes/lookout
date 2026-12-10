/**
 * Accessible capture toast stack with preview, download, error detail, and
 * auto-dismiss. Layout is entirely class-driven (no inline layout writes).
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

  show({
    kind = "success",
    title = "",
    message = "",
    previewUrl = null,
    previewKind = "image",
    videoUrl = null,
    downloadUrl = null,
    filename = "capture",
    timeoutMs = 6000,
  } = {}) {
    const stack = this.ensureContainer();
    const toast = document.createElement("div");
    toast.className =
      kind === "error" ? "capture-toast capture-toast-error" : "capture-toast";
    toast.setAttribute("role", "status");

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

    if (stack) stack.appendChild(toast);
    if (timeoutMs > 0) timer = setTimeout(remove, timeoutMs);

    const entry = { element: toast, remove };
    this.toasts.push(entry);
    return entry;
  }
}
