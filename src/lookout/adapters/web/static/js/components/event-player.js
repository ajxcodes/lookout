/**
 * Recorded event video player and dedicated snapshot card presentation component.
 */
import { resolveUrl } from "../utils/url.js";
import { apiFetch, readErrorDetail } from "../utils/api.js";
import {
  eventTimeWithLocalHint,
  formatInDisplayZone,
  getDisplayTimezone,
} from "../utils/timezone.js";
import { ZoomController } from "./zoom-controller.js";
import {
  renderStoryInto,
  renderStoryPlaybackInto,
  storyFromEvent,
  storyPlaybackModel,
  syncStoryPlayback,
} from "./story.js";
import { humanizeCategory } from "./categories.js";
import { downloadFilename } from "../utils/playback-source.js";
import {
  CORRECTION_ACTIONS,
  buildFalseCorrectionPayload,
  buildMissedCorrectionPayload,
  offsetToIso,
  renderCorrectionList,
} from "../utils/story-corrections.js";
import {
  matchedReferenceState,
  renderMatchedReferences,
} from "../utils/matched-reference.js";
import {
  matchExplanationState,
  renderMatchExplanation,
} from "../utils/match-explanation.js";
import {
  buildAssignEntityPayload,
  buildFalsePositivePayload,
  boundingBoxesForEvent,
} from "../utils/event-assignment.js";

export class EventPlayer {
  constructor({
    videoElement,
    controlsContainer,
    snapshotCardElement,
    snapshotImgElement,
    snapshotMetaElement,
    videoControlsElement,
    snapshotControlsElement,
    controller = null,
    onTimeUpdate,
    onEnded,
    onOpenCatalog = null,
    fetchImpl = apiFetch,
    onEventUpdated = null,
  }) {
    this.video = videoElement;
    this.controller = controller;
    this.videoContainer = this.video
      ? this.video.closest(".video-container")
      : document.querySelector(".video-container");
    this.controlsContainer = controlsContainer;
    this.snapshotCard = snapshotCardElement || document.getElementById("event-snapshot-card");
    this.snapshotImg = snapshotImgElement || document.getElementById("snapshot-card-img");
    this.snapshotMeta = snapshotMetaElement || document.getElementById("snapshot-card-meta");
    this.videoControls = videoControlsElement || document.getElementById("video-playback-controls");
    this.snapshotControls = snapshotControlsElement || document.getElementById("snapshot-playback-controls");
    this.onTimeUpdate = onTimeUpdate;
    this.onEnded = onEnded;
    this.onOpenCatalog = onOpenCatalog;
    this.fetchImpl = fetchImpl;
    this.onEventUpdated = onEventUpdated;
    this.currentSpeed = 1.0;
    this.isLooping = false;
    this.currentEvent = null;
    this.storyButton = document.getElementById("player-story-btn");
    this.storyPanel = document.getElementById("player-story-panel");
    this.storySummary = document.getElementById("player-story-summary");
    this.storyTimeline = document.getElementById("player-story-timeline");
    this.storyStatus = document.getElementById("player-story-status");
    this.storyEmpty = document.getElementById("player-story-empty");
    this.storyClose = document.getElementById("player-story-close");
    this.storyReference = document.getElementById("player-story-reference");
    this.storyCorrectionsList = document.getElementById("player-story-corrections-list");
    this.storyCorrectionForm = document.getElementById("player-story-correction-form");
    this.storyExpectedAction = document.getElementById("player-story-expected-action");
    this.storyOffset = document.getElementById("player-story-offset");
    this.storyNoteInput = document.getElementById("player-story-note");
    this.storyReviewerInput = document.getElementById("player-story-reviewer");
    this.storyCorrectionStatus = document.getElementById("player-story-correction-status");
    this.aiDetailsReference = document.getElementById("ai-details-reference");
    this.aiDetailsExplanation = document.getElementById("ai-details-match-explanation");
    this.storyExplanation = document.getElementById("player-story-match-explanation");
    this.storyModel = null;
    this._storyOpen = false;
    this.reviewActions = document.getElementById("event-review-actions");
    this.identifyButton = document.getElementById("event-identify-btn");
    this.falsePositiveButton = document.getElementById("event-false-positive-btn");
    this.reviewPanel = document.getElementById("event-review-panel");
    this.reviewClose = document.getElementById("event-review-close");
    this.assignForm = document.getElementById("event-assign-form");
    this.assignEntity = document.getElementById("event-assign-entity");
    this.assignBbox = document.getElementById("event-assign-bbox");
    this.assignKind = document.getElementById("event-assign-kind");
    this.assignReviewer = document.getElementById("event-assign-reviewer");
    this.assignNote = document.getElementById("event-assign-note");
    this.assignStatus = document.getElementById("event-assign-status");
    this.falsePositiveForm = document.getElementById("event-false-positive-form");
    this.falsePositiveReason = document.getElementById("event-false-positive-reason");
    this.falsePositiveReviewer = document.getElementById("event-false-positive-reviewer");
    this.falsePositiveStatus = document.getElementById("event-false-positive-status");
    this._reviewOpen = false;
    this._entityTypes = new Map();
    this._entitiesLoading = null;
    this._lastCorrectionId = null;
    this._populateCorrectionActions();
    this._restoreReviewer();

    this.bindEvents();
    this.initLightbox();
  }

  bindEvents() {
    this.bindStoryEvents();
    this.bindReviewEvents();
    if (!this.video) return;

    this.video.addEventListener("timeupdate", () => {
      this._syncStoryPlayback();
      if (this.onTimeUpdate) {
        this.onTimeUpdate(this.video.currentTime, this.video.duration);
      }
    });

    this.video.addEventListener("seeked", () => {
      this._syncStoryPlayback();
    });

    this.video.addEventListener("ended", () => {
      if (this.onEnded) {
        this.onEnded();
      }
    });

    this.video.addEventListener("error", () => {
      console.warn("Event video failed to load, falling back to snapshot card:", this.video.src);
      if (this.currentEvent) {
        this.renderSnapshotCard(this.currentEvent);
      }
    });

    const downloadSnapBtn = document.getElementById("download-snapshot-btn");
    if (downloadSnapBtn) {
      downloadSnapBtn.addEventListener("click", () => this.downloadSnapshot());
    }

    const inspectBtn = document.getElementById("inspect-frame-btn");
    if (inspectBtn) {
      inspectBtn.addEventListener("click", () => this.inspectFrame());
    }
  }

  bindStoryEvents() {
    if (this.storyButton) {
      this.storyButton.addEventListener("click", () => {
        this.setStoryOpen(!this._storyOpen, { focus: true });
      });
    }
    if (this.storyClose) {
      this.storyClose.addEventListener("click", () => this.setStoryOpen(false, { focus: true }));
    }
    if (this.storyPanel) {
      this.storyPanel.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (!this._storyOpen) return;
        event.stopPropagation();
        this.setStoryOpen(false, { focus: true });
      });
    }
    if (this.storyCorrectionForm) {
      this.storyCorrectionForm.addEventListener("submit", (event) => {
        event.preventDefault();
        void this.reportMissedAction();
      });
    }
    if (this.storyReviewerInput) {
      this.storyReviewerInput.addEventListener("change", () => this._rememberReviewer());
    }
  }

  bindReviewEvents() {
    if (this.identifyButton) {
      this.identifyButton.addEventListener("click", () => {
        void this.openReviewPanel({ focus: "entity" });
      });
    }
    if (this.falsePositiveButton) {
      this.falsePositiveButton.addEventListener("click", () => {
        void this.openReviewPanel({ focus: "reason" });
      });
    }
    if (this.reviewClose) {
      this.reviewClose.addEventListener("click", () => this.setReviewOpen(false));
    }
    if (this.reviewPanel) {
      this.reviewPanel.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (!this._reviewOpen) return;
        event.stopPropagation();
        this.setReviewOpen(false);
      });
    }
    if (this.assignForm) {
      this.assignForm.addEventListener("submit", (event) => {
        event.preventDefault();
        void this.submitEntityAssignment();
      });
    }
    if (this.falsePositiveForm) {
      this.falsePositiveForm.addEventListener("submit", (event) => {
        event.preventDefault();
        void this.markFalsePositive();
      });
    }
  }

  _populateReviewBboxOptions(eventItem) {
    if (!this.assignBbox || typeof document.createElement !== "function") return;
    this.assignBbox.innerHTML = "";
    const whole = document.createElement("option");
    whole.value = "";
    whole.textContent = "Whole frame";
    this.assignBbox.appendChild(whole);
    for (const box of boundingBoxesForEvent(eventItem)) {
      const option = document.createElement("option");
      option.value = String(box.index);
      let label = `#${box.index} ${box.label || "detection"}`;
      if (box.confidence) label += ` (${Math.round(box.confidence * 100)}%)`;
      if (box.entityName) label += ` — ${box.entityName}`;
      option.textContent = label;
      this.assignBbox.appendChild(option);
    }
  }

  async _ensureEntityOptions() {
    if (!this.assignEntity || typeof document.createElement !== "function") return;
    if (this._entitiesLoading) return this._entitiesLoading;
    this._entitiesLoading = (async () => {
      const previous = String(this.assignEntity.value || "");
      this.assignEntity.innerHTML = "";
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = "Choose entity";
      this.assignEntity.appendChild(placeholder);
      this._entityTypes = new Map();
      try {
        const response = await this.fetchImpl("/api/entities");
        if (!response || !response.ok) return;
        const data = await response.json();
        const entities = data && Array.isArray(data.entities) ? data.entities : [];
        for (const entity of entities) {
          if (!entity || !entity.id) continue;
          const entityType = String(entity.entity_type || "resident");
          if (!["resident", "pet", "vehicle"].includes(entityType)) continue;
          const option = document.createElement("option");
          option.value = String(entity.id);
          option.textContent = `${entity.name || entity.id} (${entityType})`;
          this.assignEntity.appendChild(option);
          this._entityTypes.set(String(entity.id), entityType);
        }
        if (previous) this.assignEntity.value = previous;
      } catch (_error) {
        // Keep the placeholder option; the user can retry opening the panel.
      }
    })();
    try {
      await this._entitiesLoading;
    } finally {
      this._entitiesLoading = null;
    }
  }

  /** Open the fix/review panel for the loaded event and focus its target. */
  async openReviewPanel({ focus = "entity" } = {}) {
    if (!this.currentEvent) return false;
    this._populateReviewBboxOptions(this.currentEvent);
    this.setReviewOpen(true);
    await this._ensureEntityOptions();
    if (focus === "reason") {
      if (this.falsePositiveReason && typeof this.falsePositiveReason.focus === "function") {
        this.falsePositiveReason.focus();
      }
    } else if (this.assignEntity && typeof this.assignEntity.focus === "function") {
      this.assignEntity.focus();
    }
    return true;
  }

  setReviewOpen(open) {
    const next = Boolean(open);
    this._reviewOpen = next;
    if (this.reviewPanel) this.reviewPanel.hidden = !next;
    for (const button of [this.identifyButton, this.falsePositiveButton]) {
      if (button) button.setAttribute("aria-expanded", next ? "true" : "false");
    }
    return next;
  }

  _announceAssign(message) {
    if (this.assignStatus) this.assignStatus.textContent = message;
  }

  _announceFalsePositive(message) {
    if (this.falsePositiveStatus) this.falsePositiveStatus.textContent = message;
  }

  /** Merge the server's updated event into the player and re-render its cards. */
  _applyEventUpdate(updated) {
    if (!updated || typeof updated !== "object") return;
    if (this.currentEvent) {
      Object.assign(this.currentEvent, updated);
    } else {
      this.currentEvent = updated;
    }
    const eventItem = this.currentEvent;
    this.renderStory(eventItem);
    this.updateAiDetailsCard(eventItem);
    if (this.isSnapshotOnly()) {
      this.renderSnapshotCard(eventItem);
    }
    if (typeof this.onEventUpdated === "function") {
      this.onEventUpdated(this.currentEvent);
    }
  }

  /** POST the selected entity/bbox/kind to the assign-entity endpoint. */
  async submitEntityAssignment() {
    if (!this.currentEvent) return null;
    const entityId = this.assignEntity ? String(this.assignEntity.value || "") : "";
    if (!entityId) {
      this._announceAssign("Choose an entity to assign first.");
      return null;
    }
    const bboxValue = this.assignBbox ? String(this.assignBbox.value ?? "") : "";
    const payload = buildAssignEntityPayload({
      entityId,
      entityType: this._entityTypes.get(entityId),
      bboxIndex: bboxValue === "" ? undefined : bboxValue,
      kind: this.assignKind ? String(this.assignKind.value || "auto") : "auto",
      reviewer: this.assignReviewer ? String(this.assignReviewer.value || "") : "",
      note: this.assignNote ? String(this.assignNote.value || "") : "",
    });
    try {
      const response = await this.fetchImpl(
        `/api/events/${encodeURIComponent(this.currentEvent.id)}/assign-entity`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }
      );
      if (!response.ok) {
        const detail = await readErrorDetail(response);
        this._announceAssign(detail || "Could not assign entity.");
        return null;
      }
      const data = await response.json();
      if (data && data.event) this._applyEventUpdate(data.event);
      const name =
        (data && data.assignment && data.assignment.entity_name) || entityId;
      this._announceAssign(`Assigned ${name}.`);
      return data;
    } catch (_error) {
      this._announceAssign("Could not assign entity.");
      return null;
    }
  }

  /** POST a false-positive mark and announce the outcome. */
  async markFalsePositive() {
    if (!this.currentEvent) return null;
    const payload = buildFalsePositivePayload({
      reason: this.falsePositiveReason ? String(this.falsePositiveReason.value || "") : "",
      reviewer: this.falsePositiveReviewer
        ? String(this.falsePositiveReviewer.value || "")
        : "",
    });
    try {
      const response = await this.fetchImpl(
        `/api/events/${encodeURIComponent(this.currentEvent.id)}/mark-false-positive`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }
      );
      if (!response.ok) {
        const detail = await readErrorDetail(response);
        this._announceFalsePositive(detail || "Could not mark false positive.");
        return null;
      }
      const data = await response.json();
      if (data && data.event) this._applyEventUpdate(data.event);
      this._announceFalsePositive("Marked false positive.");
      return data;
    } catch (_error) {
      this._announceFalsePositive("Could not mark false positive.");
      return null;
    }
  }

  /** Fill the missed-action select from the shared story action vocabulary. */
  _populateCorrectionActions() {
    if (!this.storyExpectedAction || typeof document.createElement !== "function") return;
    this.storyExpectedAction.innerHTML = "";
    CORRECTION_ACTIONS.forEach((action) => {
      const option = document.createElement("option");
      option.value = action;
      option.textContent = action;
      this.storyExpectedAction.appendChild(option);
    });
  }

  _restoreReviewer() {
    if (!this.storyReviewerInput) return;
    let stored = "";
    try {
      stored = localStorage?.getItem("lookout_story_correction_reviewer") || "";
    } catch (_error) {
      stored = "";
    }
    if (stored) this.storyReviewerInput.value = stored;
  }

  _rememberReviewer() {
    if (!this.storyReviewerInput) return;
    try {
      localStorage?.setItem(
        "lookout_story_correction_reviewer",
        String(this.storyReviewerInput.value || "")
      );
    } catch (_error) {
      // Storage can be disabled; the in-memory field still works.
    }
  }

  _reviewerValue() {
    return this.storyReviewerInput ? String(this.storyReviewerInput.value || "") : "";
  }

  _noteValue() {
    return this.storyNoteInput ? String(this.storyNoteInput.value || "") : "";
  }

  _clearNote() {
    if (this.storyNoteInput) this.storyNoteInput.value = "";
  }

  /** Announce a disposition through the panel's polite live region. */
  _announceCorrection(message) {
    if (this.storyCorrectionStatus) this.storyCorrectionStatus.textContent = message;
  }

  _correctionEndpoint(eventId) {
    // apiFetch resolves the relative path once, so ingress base paths are not
    // applied twice.
    return `/api/events/${encodeURIComponent(eventId)}/story-corrections`;
  }

  /** Replace the in-memory event with the server's corrected overlay. */
  _applyCorrectionOverlay(payload) {
    if (!this.currentEvent || !payload) return;
    if (payload.story) {
      this.currentEvent.story = payload.story;
      if (this.currentEvent.metadata && typeof this.currentEvent.metadata === "object") {
        this.currentEvent.metadata.story = payload.story;
      }
    }
    if (Array.isArray(payload.story_corrections)) {
      this.currentEvent.story_corrections = payload.story_corrections;
    }
    this.renderStory(this.currentEvent);
  }

  _focusCorrectionControl(selector) {
    if (!this.storyTimeline || typeof this.storyTimeline.querySelector !== "function") return;
    const target = selector ? this.storyTimeline.querySelector(selector) : null;
    if (target && typeof target.focus === "function") target.focus();
  }

  /** Mark one stored action false (AC1); undo is offered on the same row. */
  async markActionFalse(index) {
    if (!this.currentEvent || !this.storyModel) return null;
    const action = this.storyModel.actions[index];
    if (!action) return null;
    const payload = buildFalseCorrectionPayload(action, {
      note: this._noteValue(),
      reviewer: this._reviewerValue(),
    });
    this._rememberReviewer();
    try {
      const response = await apiFetch(this._correctionEndpoint(this.currentEvent.id), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        this._announceCorrection(`Could not mark ${action.action} false.`);
        return null;
      }
      const data = await response.json();
      this._lastCorrectionId = data.correction ? String(data.correction.id || "") : null;
      this._applyCorrectionOverlay(data);
      this._clearNote();
      this._focusCorrectionControl(
        this._lastCorrectionId
          ? `.player-story-undo[data-correction-id="${this._lastCorrectionId}"]`
          : null
      );
      this._announceCorrection(
        `Marked ${action.action} false. Undo is available on the same row.`
      );
      return data;
    } catch (error) {
      this._announceCorrection(`Could not mark ${action.action} false.`);
      return null;
    }
  }

  /** Report an action the model missed (AC2) without inventing a track. */
  async reportMissedAction() {
    if (!this.currentEvent || !this.storyModel) return null;
    const expectedAction = this.storyExpectedAction
      ? String(this.storyExpectedAction.value || "")
      : "";
    const origin =
      this.storyModel.originSeconds !== null
        ? this.storyModel.originSeconds * 1000
        : this.currentEvent.timestamp;
    const offset = this.storyOffset ? Number(this.storyOffset.value) : NaN;
    const at =
      Number.isFinite(offset) && offset >= 0
        ? offsetToIso(origin, offset)
        : this.currentEvent.timestamp
        ? new Date(this.currentEvent.timestamp).toISOString()
        : null;
    if (!expectedAction || !at) {
      this._announceCorrection("Choose an expected action and a clip offset first.");
      return null;
    }
    const payload = buildMissedCorrectionPayload({
      expectedAction,
      at,
      note: this._noteValue(),
      reviewer: this._reviewerValue(),
    });
    this._rememberReviewer();
    try {
      const response = await apiFetch(this._correctionEndpoint(this.currentEvent.id), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        this._announceCorrection(`Could not record the missed ${expectedAction} action.`);
        return null;
      }
      const data = await response.json();
      this._lastCorrectionId = data.correction ? String(data.correction.id || "") : null;
      this._applyCorrectionOverlay(data);
      this._clearNote();
      this._focusCorrectionControl(
        this._lastCorrectionId
          ? `.player-story-undo[data-correction-id="${this._lastCorrectionId}"]`
          : null
      );
      this._announceCorrection(
        `Recorded a missed ${expectedAction} action. No track was created.`
      );
      return data;
    } catch (error) {
      this._announceCorrection(`Could not record the missed ${expectedAction} action.`);
      return null;
    }
  }

  /** Undo one correction and restore the unmarked row. */
  async undoStoryCorrection(correctionId, index = null) {
    if (!this.currentEvent || !correctionId) return null;
    try {
      const response = await apiFetch(
        `/api/story-corrections/${encodeURIComponent(correctionId)}`,
        { method: "DELETE" }
      );
      if (!response.ok) {
        this._announceCorrection("Could not undo the correction.");
        return null;
      }
      const data = await response.json();
      this._applyCorrectionOverlay(data);
      if (Number.isInteger(index) && index >= 0) {
        this._focusCorrectionControl(`.player-story-false[data-story-index="${index}"]`);
      }
      this._announceCorrection("Correction undone. The action is no longer marked.");
      return data;
    } catch (error) {
      this._announceCorrection("Could not undo the correction.");
      return null;
    }
  }

  /**
   * Map an audit-list correction to its projected story row so focus lands on
   * the restored row, not on the audit list's own index (which can differ).
   * A missed row is removed on undo, so it has no restored row to focus.
   */
  _storyRowIndexForCorrection(correctionId) {
    if (!this.storyModel || !Array.isArray(this.storyModel.actions)) return null;
    const index = this.storyModel.actions.findIndex(
      (action) =>
        action &&
        action.correction &&
        String(action.correction.id || "") === String(correctionId)
    );
    if (index < 0) return null;
    const correction = this.storyModel.actions[index].correction;
    return correction && correction.kind === "missed" ? null : index;
  }

  /** Render the player-owned story panel for the loaded event. */
  renderStory(eventItem) {
    const story = storyFromEvent(eventItem);
    this.storyModel = story ? storyPlaybackModel(story, eventItem) : null;

    if (!story) {
      if (this.storyButton) this.storyButton.hidden = true;
      if (this.storySummary) this.storySummary.textContent = "";
      if (this.storyReference) {
        this.storyReference.innerHTML = "";
      }
      if (this.storyExplanation) {
        this.storyExplanation.innerHTML = "";
        this.storyExplanation.hidden = true;
      }
      if (this.storyTimeline) {
        this.storyTimeline.innerHTML = "";
        delete this.storyTimeline.dataset.storyActiveIndex;
      }
      if (this.storyCorrectionsList) this.storyCorrectionsList.innerHTML = "";
      if (this.storyEmpty) this.storyEmpty.hidden = true;
      if (this.storyStatus) this.storyStatus.textContent = "";
      if (this.storyCorrectionStatus) this.storyCorrectionStatus.textContent = "";
      this.setStoryOpen(false);
      return;
    }

    if (this.storyButton) this.storyButton.hidden = false;
    if (this.storySummary) {
      this.storySummary.textContent = this.storyModel.summary || "What happened";
    }
    const rowCount = this.storyTimeline
      ? renderStoryPlaybackInto(this.storyTimeline, this.storyModel, {
          eventId: eventItem.id,
          onFalse: (index) => this.markActionFalse(index),
          onUndo: (correctionId, index) => this.undoStoryCorrection(correctionId, index),
        })
      : 0;
    if (this.storyCorrectionsList) {
      renderCorrectionList(this.storyCorrectionsList, eventItem.story_corrections || [], {
        onUndo: (correctionId) =>
          this.undoStoryCorrection(
            correctionId,
            this._storyRowIndexForCorrection(correctionId)
          ),
      });
    }
    if (this.storyEmpty) this.storyEmpty.hidden = rowCount > 0;
    if (this.storyStatus) this.storyStatus.textContent = "";
    if (this.storyReference) {
      renderMatchedReferences(this.storyReference, eventItem);
    }
    if (this.storyExplanation) {
      renderMatchExplanation(
        this.storyExplanation,
        eventItem,
        this._explanationOptions(eventItem)
      );
    }
    this.updateStoryPlayback(this.isSnapshotOnly() ? null : this.video?.currentTime ?? 0);
  }

  /** First un-corrected story action whose entity equals the matched name. */
  _matchedActionIndex(entityName) {
    if (!entityName || !this.storyModel || !Array.isArray(this.storyModel.actions)) {
      return null;
    }
    const index = this.storyModel.actions.findIndex(
      (action) => action && action.entity === entityName && !action.correction
    );
    return index >= 0 ? index : null;
  }

  _explanationOptions(eventItem) {
    return {
      correctionIndexFor: (entityName) => this._matchedActionIndex(entityName),
      onCorrectMatch: (index) => this.markActionFalse(index),
      onOpenCatalog: this.onOpenCatalog || undefined,
    };
  }

  /** Open/close the story panel; focus moves in on open and back on close. */
  setStoryOpen(open, { focus = false } = {}) {
    const next = this.storyModel ? Boolean(open) : false;
    this._storyOpen = next;
    if (this.storyPanel) this.storyPanel.hidden = !next;
    if (this.storyButton) {
      this.storyButton.setAttribute("aria-expanded", next ? "true" : "false");
    }
    if (next && focus && this.storyPanel) {
      this.storyPanel.focus();
    } else if (!next && focus && this.storyButton && !this.storyButton.hidden) {
      this.storyButton.focus();
    }
    return next;
  }

  /** Highlight the story action that matches a playback time. */
  updateStoryPlayback(currentTime) {
    if (!this.storyModel || !this.storyTimeline) return -1;
    return syncStoryPlayback(this.storyTimeline, this.storyStatus, this.storyModel, currentTime);
  }

  _syncStoryPlayback() {
    if (!this.storyModel) return -1;
    if (this.isSnapshotOnly()) return this.updateStoryPlayback(null);
    const time = this.video && Number.isFinite(this.video.currentTime) ? this.video.currentTime : null;
    return this.updateStoryPlayback(time);
  }

  stop() {
    if (this.videoContainer) {
      this.videoContainer.classList.remove("snapshot-only");
    }
    if (this.video) {
      if (this.controller) {
        this.controller.clearRecorded();
      } else {
        this.video.pause();
        this.video.removeAttribute("src");
        this.video.load();
      }
      if (!this.controller || !this.controller.isLive()) {
        this.video.style.display = "none";
      }
    }
    if (this.snapshotCard) {
      this.snapshotCard.style.display = "none";
    }
    const aiDetails = document.getElementById("focus-ai-details-card");
    if (aiDetails) {
      aiDetails.style.display = "none";
    }
    this.storyModel = null;
    this.setStoryOpen(false);
    this.setReviewOpen(false);
    if (this.storyButton) this.storyButton.hidden = true;
    if (this.reviewActions) this.reviewActions.hidden = true;
    if (this.identifyButton) this.identifyButton.hidden = true;
    if (this.falsePositiveButton) this.falsePositiveButton.hidden = true;
    if (this.assignBbox) this.assignBbox.innerHTML = "";
    this._announceAssign("");
    this._announceFalsePositive("");
    if (this.storySummary) this.storySummary.textContent = "";
    if (this.storyTimeline) {
      this.storyTimeline.innerHTML = "";
      delete this.storyTimeline.dataset.storyActiveIndex;
    }
    if (this.storyCorrectionsList) this.storyCorrectionsList.innerHTML = "";
    if (this.storyEmpty) this.storyEmpty.hidden = true;
    if (this.storyStatus) this.storyStatus.textContent = "";
    if (this.storyCorrectionStatus) this.storyCorrectionStatus.textContent = "";
    if (this.storyExplanation) {
      this.storyExplanation.innerHTML = "";
      this.storyExplanation.hidden = true;
    }
    this.currentEvent = null;
  }

  renderSnapshotCard(eventItem) {
    this.updateAiDetailsCard(eventItem);

    // Snapshot-only events size the stage to the image instead of reserving a
    // full video-player box (which left a large empty black area).
    if (this.videoContainer) {
      this.videoContainer.classList.add("snapshot-only");
    }

    if (this.video) {
      this.video.pause();
      this.video.style.display = "none";
      this.video.removeAttribute("src");
    }

    if (this.snapshotCard) {
      this.snapshotCard.style.display = "flex";

      if (this.snapshotImg) {
        const rawThumb =
          eventItem.snapshot_url ||
          eventItem.snapshot_uri ||
          eventItem.gif_url ||
          (eventItem.camera_id
            ? `/media/${eventItem.camera_id}/${eventItem.id}.jpg`
            : `/media/events/${eventItem.id}.jpg`);
        this.snapshotImg.src = resolveUrl(rawThumb);
      }

      if (this.snapshotMeta) {
        // Primary metadata time follows the configured display zone; the
        // browser-local time is kept as a secondary label ("show both").
        const timeInfo = eventTimeWithLocalHint(eventItem.timestamp, {
          year: "numeric",
          month: "short",
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
          second: "2-digit",
        });
        const localLabel = timeInfo.local
          ? `<span class="meta-time-local" title="Browser local time (${getDisplayTimezone()}): ${timeInfo.local}">Local: ${timeInfo.local}</span>`
          : "";
        const timeStr = timeInfo.primary || formatInDisplayZone(new Date(eventItem.timestamp));
        const categoryStr = humanizeCategory(eventItem.category || "Motion");
        const entities = (eventItem.matched_entities || []).join(", ");
        this.snapshotMeta.innerHTML = `
          <span class="snapshot-badge"><span aria-hidden="true">📸</span> Snapshot</span>
          <div class="snapshot-info-overlay">
            <span class="meta-camera">${eventItem.camera_id}</span>
            <span class="meta-time">${timeStr}</span>
            ${localLabel}
            <span class="meta-category">${categoryStr}</span>
            ${entities ? `<span class="meta-entities">Entities: ${entities}</span>` : ""}
          </div>
        `;
      }
    }

    // Controls Bar Adaptation: Hide video controls, display snapshot actions
    if (this.videoControls) {
      this.videoControls.style.display = "none";
    }
    const videoDownloadWrap = document.getElementById("video-download-wrap");
    if (videoDownloadWrap) {
      videoDownloadWrap.style.display = "none";
    }
    if (this.snapshotControls) {
      this.snapshotControls.style.display = "flex";
    }
  }

  loadEvent(eventItem) {
    this.currentEvent = eventItem;
    if (this.reviewActions) this.reviewActions.hidden = false;
    if (this.identifyButton) this.identifyButton.hidden = false;
    if (this.falsePositiveButton) this.falsePositiveButton.hidden = false;
    this._populateReviewBboxOptions(eventItem);
    this.setReviewOpen(false);
    this._announceAssign("");
    this._announceFalsePositive("");
    this.renderStory(eventItem);
    this.updateAiDetailsCard(eventItem);

    const isPurged = Boolean(eventItem.metadata && eventItem.metadata.media_purged);
    const hasExplicitVideo = Boolean(
      eventItem.media_uri ||
      eventItem.clip_url ||
      eventItem.video_url ||
      (eventItem.media_type === "video" && `/media/events/${eventItem.id}.mp4`)
    );
    const videoUrl = (!isPurged && hasExplicitVideo)
      ? (eventItem.media_uri ||
         eventItem.clip_url ||
         eventItem.video_url ||
         `/media/events/${eventItem.id}.mp4`)
      : null;

    if (!videoUrl || isPurged) {
      this.renderSnapshotCard(eventItem);
      return;
    }

    // Event has playable MP4 media
    if (this.videoContainer) {
      this.videoContainer.classList.remove("snapshot-only");
    }
    if (this.snapshotCard) {
      this.snapshotCard.style.display = "none";
    }
    if (this.snapshotControls) {
      this.snapshotControls.style.display = "none";
    }
    if (this.videoControls) {
      this.videoControls.style.display = "flex";
    }
    const videoDownloadWrap = document.getElementById("video-download-wrap");
    if (videoDownloadWrap) {
      videoDownloadWrap.style.display = "block";
    }

    if (!this.video) return;
    this.video.style.display = "block";

    const posterUrl =
      eventItem.snapshot_url ||
      eventItem.snapshot_uri ||
      eventItem.gif_url ||
      "";
    if (posterUrl) {
      this.video.poster = resolveUrl(posterUrl);
    }

    this.video.src = resolveUrl(videoUrl);
    this.video.playbackRate = this.currentSpeed;
    this.video.loop = this.isLooping;
    if (this.controller) {
      this.controller.setDownloadTarget(resolveUrl(videoUrl), downloadFilename(eventItem));
      this.controller.bindRecorded({ durationSeconds: eventItem.duration_seconds });
    }

    this.video.onerror = () => {
      console.warn("Video failed to load/decode, falling back to snapshot card");
      this.renderSnapshotCard(eventItem);
    };

    this.video.load();
    const playPromise = this.video.play();
    if (playPromise !== undefined) {
      playPromise.catch(() => {
        this.video.muted = true;
        this.video.play().catch(() => {});
      });
    }
  }

  setSpeed(speed) {
    this.currentSpeed = speed;
    this.controller.setSpeed(speed);
  }

  setPaused(paused) {
    this.controller.setPaused(paused);
  }

  setMuted(muted) {
    this.controller.setMuted(muted);
  }

  isSnapshotOnly() {
    const event = this.currentEvent;
    if (!event) return false;
    const purged = Boolean(event.metadata && event.metadata.media_purged);
    const hasMedia = Boolean(
      event.media_uri ||
        event.clip_url ||
        event.video_url ||
        (event.media_type === "video" && `/media/events/${event.id}.mp4`)
    );
    return purged || !hasMedia;
  }

  toggleLoop() {
    this.isLooping = this.controller.toggleLoop() || false;
    return this.isLooping;
  }

  downloadCurrent() {
    this.controller.download();
  }

  downloadSnapshot() {
    if (!this.currentEvent) return;
    const rawThumb =
      this.currentEvent.snapshot_url ||
      this.currentEvent.snapshot_uri ||
      this.currentEvent.gif_url ||
      (this.currentEvent.camera_id
        ? `/media/${this.currentEvent.camera_id}/${this.currentEvent.id}.jpg`
        : `/media/events/${this.currentEvent.id}.jpg`);
    const a = document.createElement("a");
    a.href = resolveUrl(rawThumb);
    a.download = `${this.currentEvent.camera_id}_${this.currentEvent.id}_snapshot.jpg`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  }

  initLightbox() {
    this.lightboxModal = document.getElementById("snapshot-lightbox-modal");
    this.lightboxImg = document.getElementById("lightbox-img");
    this.lightboxFilename = document.getElementById("lightbox-filename");
    this.lightboxDownload = document.getElementById("lightbox-download");
    this.lightboxZoomLevel = document.getElementById("lightbox-zoom-level");
    this.lightboxViewport = document.getElementById("lightbox-viewport");

    if (!this.lightboxModal || !this.lightboxViewport || !this.lightboxImg) return;

    this.lightboxZoom = new ZoomController(this.lightboxViewport, {
      customTargetEl: this.lightboxImg,
      showHud: false,
      onZoomChange: (zoom) => {
        if (this.lightboxZoomLevel) {
          this.lightboxZoomLevel.textContent = `${zoom.toFixed(1)}x`;
        }
      },
    });

    const closeBtn = document.getElementById("lightbox-close-btn");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => this.closeLightbox());
    }

    this.lightboxModal.addEventListener("click", (e) => {
      if (e.target === this.lightboxModal) {
        this.closeLightbox();
      }
    });

    const zoomInBtn = document.getElementById("lightbox-zoom-in");
    if (zoomInBtn) {
      zoomInBtn.addEventListener("click", () => this.lightboxZoom.zoomIn(0.5));
    }

    const zoomOutBtn = document.getElementById("lightbox-zoom-out");
    if (zoomOutBtn) {
      zoomOutBtn.addEventListener("click", () => this.lightboxZoom.zoomOut(0.5));
    }

    const resetBtn = document.getElementById("lightbox-reset");
    if (resetBtn) {
      resetBtn.addEventListener("click", () => this.lightboxZoom.resetZoom(true));
    }

    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && this.lightboxModal && this.lightboxModal.style.display !== "none") {
        this.closeLightbox();
      }
    });
  }

  openLightbox(url, title = "") {
    if (!this.lightboxModal || !this.lightboxImg) return;
    this.lightboxImg.src = url;
    if (this.lightboxFilename) this.lightboxFilename.textContent = title;
    if (this.lightboxDownload) {
      this.lightboxDownload.href = url;
      this.lightboxDownload.download = title || "snapshot.jpg";
    }
    this.lightboxModal.style.display = "flex";
    if (this.lightboxZoom) {
      this.lightboxZoom.resetZoom(false);
    }
  }

  closeLightbox() {
    if (!this.lightboxModal) return;
    this.lightboxModal.style.display = "none";
    if (this.lightboxZoom) {
      this.lightboxZoom.resetZoom(false);
    }
  }

  inspectFrame() {
    if (!this.currentEvent) return;
    const rawThumb =
      this.currentEvent.snapshot_url ||
      this.currentEvent.snapshot_uri ||
      this.currentEvent.gif_url ||
      (this.currentEvent.camera_id
        ? `/media/${this.currentEvent.camera_id}/${this.currentEvent.id}.jpg`
        : `/media/events/${this.currentEvent.id}.jpg`);
    const dateStr = this.currentEvent.timestamp
      ? formatInDisplayZone(new Date(this.currentEvent.timestamp), {
          hour: "numeric",
          minute: "2-digit",
          second: "2-digit",
        })
      : "";
    const title = `${this.currentEvent.camera_id || "Camera"} - ${dateStr}`;
    this.openLightbox(resolveUrl(rawThumb), title);
  }

  updateAiDetailsCard(eventItem) {
    updateAiDetailsCard(eventItem, this._explanationOptions(eventItem));
  }
}

/**
 * Lazily fetch a computed detail payload when the event item came from SSE or
 * manual capture and therefore lacks ``matched_references``/``match_explanation``.
 * A computed empty array/value never triggers a fetch, so this cannot loop.
 */
export function refreshMatchedReferences(eventItem, options = {}) {
  if (!eventItem) {
    return Promise.resolve(eventItem);
  }
  const needsReferences = matchedReferenceState(eventItem) === "unknown";
  const needsExplanation = matchExplanationState(eventItem) === "absent";
  if (!needsReferences && !needsExplanation) {
    return Promise.resolve(eventItem);
  }
  if (typeof fetch !== "function" || !eventItem.id) {
    return Promise.resolve(eventItem);
  }
  const url = resolveUrl(`/api/events/${encodeURIComponent(eventItem.id)}`);
  return fetch(url)
    .then((response) => (response && response.ok ? response.json() : null))
    .then((detail) => {
      if (!detail) return eventItem;
      if (Array.isArray(detail.matched_references)) {
        eventItem.matched_references = detail.matched_references;
      }
      if ("match_explanation" in detail) {
        eventItem.match_explanation = detail.match_explanation;
      }
      const aiReference = document.getElementById("ai-details-reference");
      if (aiReference) renderMatchedReferences(aiReference, eventItem);
      const storyReference = document.getElementById("player-story-reference");
      if (storyReference) renderMatchedReferences(storyReference, eventItem);
      const aiExplanation = document.getElementById("ai-details-match-explanation");
      if (aiExplanation) renderMatchExplanation(aiExplanation, eventItem, options);
      const storyExplanation = document.getElementById("player-story-match-explanation");
      if (storyExplanation) renderMatchExplanation(storyExplanation, eventItem, options);
      return eventItem;
    })
    .catch(() => eventItem);
}

export function updateAiDetailsCard(eventItem, options = {}) {
  const card = document.getElementById("focus-ai-details-card");
  if (!card) return;
  if (!eventItem) {
    card.style.display = "none";
    return;
  }
  card.style.display = "block";

  // 1. Model provenance badge
  const modelBadge = document.getElementById("ai-model-badge");
  if (modelBadge) {
    let provText = "Local (moondream)";
    if (eventItem.provenance && eventItem.provenance.length > 0) {
      const p = eventItem.provenance[eventItem.provenance.length - 1];
      const prov = (p.provider || "").toLowerCase();
      const model = p.model_name || "";
      if (prov.includes("gemini")) {
        provText = model ? `Gemini (${model})` : "Gemini Flash";
      } else if (prov.includes("opencode")) {
        provText = `OpenCode (${model || "deepseek"})`;
      } else if (prov.includes("tpu") || prov.includes("edge")) {
        provText = "Edge TPU";
      } else if (prov.includes("npu") || prov.includes("hailo")) {
        provText = "Edge NPU";
      } else if (prov.includes("ollama") || prov.includes("local")) {
        provText = `Local (${model || "moondream"})`;
      } else {
        provText = `${p.provider} (${model})`;
      }
    } else if (eventItem.metadata && eventItem.metadata.legacy && eventItem.metadata.legacy.inference_provider) {
      provText = String(eventItem.metadata.legacy.inference_provider);
    }
    modelBadge.textContent = provText;
  }

  // 2. Threat tier badge: NONE, LOW, ELEVATED, HIGH
  const threatBadge = document.getElementById("ai-threat-badge");
  if (threatBadge) {
    let rawTier = eventItem.threat_level;
    let label = "NONE";
    let cssTier = "none";
    if (typeof rawTier === "string") {
      const s = rawTier.toLowerCase();
      if (s === "high" || s === "critical" || s === "3" || s === "4") {
        label = "HIGH";
        cssTier = "high";
      } else if (s === "elevated" || s === "medium" || s === "2") {
        label = "ELEVATED";
        cssTier = "elevated";
      } else if (s === "low" || s === "1") {
        label = "LOW";
        cssTier = "low";
      } else {
        label = "NONE";
        cssTier = "none";
      }
    } else if (typeof rawTier === "number") {
      if (rawTier >= 3) {
        label = "HIGH";
        cssTier = "high";
      } else if (rawTier === 2) {
        label = "ELEVATED";
        cssTier = "elevated";
      } else if (rawTier === 1) {
        label = "LOW";
        cssTier = "low";
      } else {
        label = "NONE";
        cssTier = "none";
      }
    }
    threatBadge.textContent = label;
    threatBadge.className = `ai-threat-badge tier-${cssTier}`;
  }

  // 3. Processing metrics
  const infEl = document.getElementById("metric-inference-ms");
  const clipEl = document.getElementById("metric-clip-ms");
  const gifEl = document.getElementById("metric-gif-ms");
  const totalEl = document.getElementById("metric-total-ms");

  const metrics = eventItem.metrics || {};
  const legacy = (eventItem.metadata && eventItem.metadata.legacy) || {};
  const meta = eventItem.metadata || {};

  // Inference ms
  let infMs = null;
  if (eventItem.provenance && eventItem.provenance.length > 0) {
    infMs = eventItem.provenance[0].latency_ms;
  } else if (metrics.inference_latency_ms !== undefined) {
    infMs = metrics.inference_latency_ms;
  } else if (legacy.inference_time_ms !== undefined) {
    infMs = legacy.inference_time_ms;
  }
  if (infEl) {
    infEl.textContent = infMs != null && !isNaN(infMs) ? Math.round(infMs) : "--";
  }

  // Clip ms
  let clipMs = meta.clip_ms || legacy.clip_duration_ms || metrics.clip_generation_ms || null;
  if (clipEl) {
    clipEl.textContent = clipMs != null && !isNaN(clipMs) ? Math.round(clipMs) : "--";
  }

  // GIF ms
  let gifMs = meta.gif_ms || legacy.gif_duration_ms || metrics.gif_generation_ms || null;
  if (gifEl) {
    gifEl.textContent = gifMs != null && !isNaN(gifMs) ? Math.round(gifMs) : "--";
  }

  // Total ms
  let totalMs = metrics.total_latency_ms || null;
  if ((totalMs == null || isNaN(totalMs) || totalMs === 0) && infMs != null) {
    totalMs = infMs + (clipMs || 0) + (gifMs || 0);
  }
  if (totalEl) {
    totalEl.textContent = totalMs != null && !isNaN(totalMs) && totalMs > 0 ? Math.round(totalMs) : (infMs != null && !isNaN(infMs) ? Math.round(infMs) : "--");
  }

  // 4. Taxonomy chips row: detected objects / matched entities
  const chipsEl = document.getElementById("ai-details-chips");
  if (chipsEl) {
    chipsEl.innerHTML = "";
    const chipItems = [];

    // Matched entities, typed by catalog evidence (never a brand-name guess).
    const entityTypes = eventItem.matched_entity_types || {};
    if (eventItem.matched_entities && Array.isArray(eventItem.matched_entities)) {
      eventItem.matched_entities.forEach((entity) => {
        const entityType = entityTypes[entity];
        let icon = "🏷️";
        let label = entity;
        if (entityType === "pet") {
          icon = "🐾";
        } else if (entityType === "courier") {
          icon = "📦";
          label = label.toLowerCase().includes("package") ? label : `${label} Package`;
        } else if (entityType === "resident") {
          icon = "👤";
        } else if (entityType === "vehicle") {
          icon = "🚗";
        }
        chipItems.push({ icon, label });
      });
    }

    // Category fallback if no matched entities
    if (chipItems.length === 0 && eventItem.category) {
      const cat = eventItem.category.toLowerCase();
      if (cat.includes("courier") || cat.includes("package")) {
        chipItems.push({ icon: "📦", label: "Courier Package" });
      } else if (cat.includes("resident")) {
        chipItems.push({ icon: "👤", label: "Person" });
      } else if (cat.includes("pet") || cat.includes("dog")) {
        chipItems.push({ icon: "🐾", label: "Pet" });
      } else if (cat.includes("vehicle") || cat.includes("car")) {
        chipItems.push({ icon: "🚗", label: "Vehicle" });
      } else {
        chipItems.push({ icon: "👁️", label: humanizeCategory(eventItem.category) });
      }
    }

    // Bounding boxes if available
    if (metrics.bounding_boxes && Array.isArray(metrics.bounding_boxes)) {
      metrics.bounding_boxes.forEach((box) => {
        if (box.label && !chipItems.some(c => c.label.toLowerCase().includes(box.label.toLowerCase()))) {
          let icon = "🎯";
          if (box.label.toLowerCase().includes("person")) icon = "👤";
          else if (box.label.toLowerCase().includes("dog")) icon = "🐾";
          else if (box.label.toLowerCase().includes("package")) icon = "📦";
          chipItems.push({ icon, label: `${box.label}` });
        }
      });
    }

    chipItems.forEach((c) => {
      const chipSpan = document.createElement("span");
      chipSpan.className = "ai-chip";
      chipSpan.textContent = `${c.icon} ${c.label}`;
      chipsEl.appendChild(chipSpan);
    });
  }

  // 5. Description summary
  const summaryEl = document.getElementById("ai-summary-text");
  if (summaryEl) {
    summaryEl.textContent = eventItem.summary || "Event detected and cataloged.";
  }

  // 6. Structured Pass 2 story ("What happened")
  const storyBlock = document.getElementById("ai-story-block");
  renderStoryInto(storyBlock, storyFromEvent(eventItem));

  // 7. Matched reference photo (or an explicit unknown/no-reference state)
  const referenceEl = document.getElementById("ai-details-reference");
  if (referenceEl) {
    renderMatchedReferences(referenceEl, eventItem);
  }

  // 8. Read-only match explanation ("Why this match")
  const explanationEl = document.getElementById("ai-details-match-explanation");
  if (explanationEl) {
    renderMatchExplanation(explanationEl, eventItem, options);
  }
  void refreshMatchedReferences(eventItem, options);
}
