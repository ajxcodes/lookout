/**
 * Pure helpers for the Settings -> Audio provisioning surface.
 *
 * Keeping request construction and formatting here makes the security-relevant
 * rule directly testable: uploads always travel as FormData file parts and the
 * browser never sends a filesystem path. Server strings are rendered by the
 * caller with textContent.
 */

export const AUDIO_MODEL_ACCEPT = ".onnx,application/octet-stream";
export const AUDIO_CLASS_MAP_ACCEPT = ".csv,text/csv";

export function audioProvisioningView(payload) {
  const data = payload && typeof payload === "object" ? payload : {};
  const config = data.config && typeof data.config === "object" ? data.config : {};
  const status = data.status && typeof data.status === "object" ? data.status : {};
  const provisioning =
    data.provisioning && typeof data.provisioning === "object" ? data.provisioning : {};
  const last = provisioning.last_validation;
  const enabled = config.enabled !== undefined ? config.enabled : status.enabled;
  return {
    available: Boolean(status.available),
    enabled: enabled === undefined ? true : Boolean(enabled),
    reason: status.reason || null,
    modelPath: config.model_path || status.model_path || "",
    classMapPath: config.class_map_path || status.class_map_path || "",
    classCount: status.class_count === undefined ? null : status.class_count,
    confidenceThreshold:
      config.confidence_threshold === undefined ? null : config.confidence_threshold,
    soundLabelCategories:
      config.sound_label_categories && typeof config.sound_label_categories === "object"
        ? config.sound_label_categories
        : {},
    modelExists: Boolean(provisioning.model_exists),
    classMapExists: Boolean(provisioning.class_map_exists),
    lastValidation:
      last && typeof last === "object"
        ? {
            valid: Boolean(last.valid),
            reason: last.reason || null,
            detail: last.detail || "",
            checkedAt: last.checked_at || null,
            classCount: last.class_count === undefined ? null : last.class_count,
            smokeLabel: last.smoke_label || null,
            smokeConfidence:
              last.smoke_confidence === undefined ? null : last.smoke_confidence,
          }
        : null,
  };
}

export function buildAudioUploadForm({ modelFile, classMapFile, FormDataImpl } = {}) {
  const Impl = FormDataImpl || (typeof FormData !== "undefined" ? FormData : null);
  if (!Impl) throw new Error("This browser cannot build a multipart upload");
  if (!modelFile) throw new Error("Choose an ONNX model file first");
  if (!classMapFile) throw new Error("Choose an AudioSet class map CSV first");
  const form = new Impl();
  form.append("model", modelFile, modelFile.name || "model.onnx");
  form.append("class_map", classMapFile, classMapFile.name || "class_map.csv");
  return form;
}

export function audioValidationMessage(payload) {
  const data = payload && typeof payload === "object" ? payload : {};
  const classCount = data.class_count !== undefined ? data.class_count : data.classCount;
  const smokeLabel = data.smoke_label || data.smokeLabel || null;
  const smokeConfidence =
    data.smoke_confidence !== undefined ? data.smoke_confidence : data.smokeConfidence;
  if (data.valid) {
    const count =
      classCount === null || classCount === undefined
        ? "validated"
        : `validated ${classCount} classes`;
    const smoke = smokeLabel
      ? `smoke label ${smokeLabel}${
          smokeConfidence === null || smokeConfidence === undefined
            ? ""
            : ` (${Number(smokeConfidence).toFixed(2)})`
        }`
      : "validated";
    return `Valid: ${count}; ${smoke}`;
  }
  const reason = data.reason || "invalid";
  const detail = data.detail ? `: ${data.detail}` : "";
  return `Invalid (${reason})${detail}`;
}
