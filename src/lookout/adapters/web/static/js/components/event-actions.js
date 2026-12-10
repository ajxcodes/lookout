/**
 * Timeline mutation actions: bookmarking and confirmation-gated event deletion.
 *
 * Deletion is a deferred client commit. The row disappears immediately, no
 * request is sent during the undo window, and Undo restores the row with zero
 * requests. A failed commit re-inserts the row and offers Retry. Pending and
 * committed ids are suppressed so a streamed or re-fetched row cannot return.
 */
import { runMutation } from "../utils/mutation.js";
import { apiFetch } from "../utils/api.js";
import { confirmDestructive } from "./confirm-dialog.js";

const COMMIT_DELAY_MS = 8000;
const COMMITTED_LIMIT = 50;

export class EventActions {
  constructor({
    timeline = null,
    toastCenter = null,
    confirmFn = confirmDestructive,
    fetchImpl = apiFetch,
    onCommitted = null,
    commitDelayMs = COMMIT_DELAY_MS,
    setTimeoutRef = (...args) => globalThis.setTimeout(...args),
    clearTimeoutRef = (...args) => globalThis.clearTimeout(...args),
  } = {}) {
    this.timeline = timeline;
    this.toastCenter = toastCenter;
    this.confirmFn = confirmFn;
    this.fetchImpl = fetchImpl;
    this.onCommitted = onCommitted;
    this.commitDelayMs = commitDelayMs;
    this.setTimeoutRef = setTimeoutRef;
    this.clearTimeoutRef = clearTimeoutRef;
    this.pending = null;
    this._committed = [];
  }

  _resolveEvent(eventInput) {
    if (!eventInput) return null;
    if (typeof eventInput === "string") {
      if (!this.timeline || !Array.isArray(this.timeline.events)) return null;
      return this.timeline.events.find((evt) => evt.id === eventInput) || null;
    }
    return eventInput;
  }

  _cameraName(evt) {
    const cam =
      this.timeline && this.timeline.camerasMap
        ? this.timeline.camerasMap[evt.camera_id]
        : null;
    return (
      (cam && (cam.name || cam.id)) ||
      evt.camera_name ||
      evt.camera_id ||
      "camera"
    );
  }

  _eventTime(evt) {
    try {
      return new Date(evt.timestamp).toLocaleString();
    } catch (_) {
      return String(evt.timestamp || "unknown time");
    }
  }

  _isBookmarked(evt) {
    return Boolean(
      evt.bookmarked || (evt.metadata && evt.metadata.bookmarked)
    );
  }

  isSuppressed(eventId) {
    if (!eventId) return false;
    if (this.pending && this.pending.id === eventId) return true;
    return this._committed.includes(eventId);
  }

  clearSuppressed(eventId) {
    this._committed = this._committed.filter((id) => id !== eventId);
  }

  _markCommitted(eventId) {
    if (!this._committed.includes(eventId)) this._committed.push(eventId);
    while (this._committed.length > COMMITTED_LIMIT) this._committed.shift();
  }

  pendingCount() {
    return this.pending ? 1 : 0;
  }

  _clearPending() {
    const pending = this.pending;
    if (!pending) return null;
    if (pending.timer !== null && pending.timer !== undefined) {
      this.clearTimeoutRef(pending.timer);
    }
    if (pending.toast && typeof pending.toast.remove === "function") {
      pending.toast.remove();
    }
    this.pending = null;
    return pending;
  }

  _notify(eventItem, ok) {
    if (typeof this.onCommitted === "function") {
      this.onCommitted(eventItem, ok);
    }
  }

  /**
   * Confirmation gate first, then optimistic removal and the deferred timer.
   * Only one event may be pending: starting a second delete commits the first.
   */
  async requestDelete(eventInput, { control = null } = {}) {
    const eventItem = this._resolveEvent(eventInput);
    if (!eventItem) return false;
    if (this.pending && this.pending.id === eventItem.id) return false;
    if (this._committed.includes(eventItem.id)) return false;
    if (this.pending) await this.flush();

    const summary = eventItem.summary || "Motion detected";
    const body = `Delete “${summary}” from ${this._cameraName(eventItem)} at ${this._eventTime(
      eventItem
    )}? This removes the event record.`;
    const confirmed = await this.confirmFn({
      title: "Delete this event?",
      body,
      confirmLabel: "Delete event",
      cancelLabel: "Cancel",
    });
    if (!confirmed) return false;

    if (this.timeline) this.timeline.removeEvent(eventItem.id);

    let toast = null;
    if (this.toastCenter) {
      toast = this.toastCenter.show({
        kind: "success",
        title: "Event deleted",
        message: `“${summary}” removed`,
        timeoutMs: 0,
        action: {
          label: "Undo",
          onClick: () => {
            this.undo(eventItem.id);
          },
        },
      });
    }

    const timer = this.setTimeoutRef(
      () => this.commit(eventItem.id),
      this.commitDelayMs
    );
    this.pending = { id: eventItem.id, event: eventItem, timer, toast, control };
    return true;
  }

  /** Restore the pending row and cancel the commit with zero requests. */
  undo(eventId) {
    const pending = this.pending;
    if (!pending || pending.id !== eventId) return false;
    this._clearPending();
    this.clearSuppressed(eventId);
    if (this.timeline) this.timeline.addEvent(pending.event);
    return true;
  }

  /** Send the DELETE for a pending row. Called only by the commit timer. */
  async commit(eventId) {
    const pending = this.pending;
    if (!pending || pending.id !== eventId) return { ok: false, skipped: true };
    this._clearPending();
    this._markCommitted(eventId);
    return this._sendDelete(eventId, pending.event);
  }

  async _sendDelete(eventId, eventItem) {
    const result = await runMutation({
      label: "Delete event",
      path: `api/events/${encodeURIComponent(eventId)}`,
      options: { method: "DELETE" },
      fetchImpl: this.fetchImpl,
      toastCenter: null,
      showProgress: false,
    });
    if (result.ok) {
      this._notify(eventItem, true);
      return result;
    }
    // Roll the optimistic removal back; the row and its Retry stay visible.
    if (this.timeline) this.timeline.addEvent(eventItem);
    const message =
      (result.error && result.error.message) || "Delete failed";
    if (this.toastCenter) {
      this.toastCenter.show({
        kind: "error",
        title: "Delete failed",
        message,
        timeoutMs: 0,
        action: {
          label: "Retry",
          onClick: () => {
            if (this.timeline) this.timeline.removeEvent(eventId);
            this._markCommitted(eventId);
            this._sendDelete(eventId, eventItem);
          },
        },
      });
    }
    this._notify(eventItem, false);
    return result;
  }

  /** Commit any pending delete (filter/camera/view change or page hide). */
  async flush() {
    if (!this.pending) return null;
    return this.commit(this.pending.id);
  }

  async toggleBookmark(eventInput, { control = null } = {}) {
    const eventItem = this._resolveEvent(eventInput);
    if (!eventItem) return null;
    const target = !this._isBookmarked(eventItem);
    const result = await runMutation({
      label: target ? "Save bookmark" : "Remove bookmark",
      path: `api/events/${encodeURIComponent(eventItem.id)}/bookmark`,
      options: {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bookmarked: target }),
      },
      fetchImpl: this.fetchImpl,
      toastCenter: this.toastCenter,
      control,
      successMessage: target ? "Bookmark saved" : "Bookmark removed",
      showProgress: false,
      retry: true,
    });
    if (result.ok) {
      eventItem.bookmarked = target;
      if (eventItem.metadata) eventItem.metadata.bookmarked = target;
      if (this.timeline) this.timeline.render();
    }
    return result;
  }
}
