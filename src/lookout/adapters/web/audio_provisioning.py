"""Filesystem policy for provisioning the YAMNet model and class map.

This module is the untrusted-input boundary for Settings -> Audio. It owns the
size/type allow-list, the safe-basename rule, staging/install/select behaviour,
and the validation sidecar; it deliberately imports no FastAPI types so the
policy is independently testable. Only content-addressed file names ever reach
the model directory, and every mutation re-checks containment under that root.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.audio_classifier import YamnetValidation, validate_yamnet_pair
from lookout.model_paths import resolve_model_path
from lookout.storage_paths import resolve_data_root

__all__ = [
    "ALLOWED_CLASS_MAP_SUFFIXES",
    "ALLOWED_MODEL_SUFFIXES",
    "AudioModelProvisioner",
    "AudioProvisioningError",
    "MAX_CLASS_MAP_BYTES",
    "MAX_MODEL_BYTES",
    "UPLOAD_CHUNK_SIZE",
    "VALIDATION_RECORD_NAME",
    "file_sha256",
    "resolve_model_directory",
    "safe_basename",
]

MAX_MODEL_BYTES = 64 * 1024 * 1024
MAX_CLASS_MAP_BYTES = 4 * 1024 * 1024
UPLOAD_CHUNK_SIZE = 64 * 1024
ALLOWED_MODEL_SUFFIXES = (".onnx",)
ALLOWED_CLASS_MAP_SUFFIXES = (".csv",)
VALIDATION_RECORD_NAME = ".audio-validation.json"

MODEL_DIR_ENV = "LOOKOUT_MODEL_DIR"
_BASENAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class AudioProvisioningError(Exception):
    """One named, user-reportable provisioning failure."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


def resolve_model_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Return the operator-controlled model directory as an absolute path.

    ``LOOKOUT_MODEL_DIR`` wins; otherwise ``<data root>/models`` is used. The
    directory is created lazily by :meth:`AudioModelProvisioner.new_staging`, so
    constructing the app never writes to disk.
    """
    env = os.environ if environ is None else environ
    override = (env.get(MODEL_DIR_ENV) or "").strip()
    root = Path(override).expanduser() if override else resolve_data_root(env) / "models"
    return root.expanduser().resolve(strict=False)


def safe_basename(raw: str | None) -> str:
    """Validate a client-supplied file name and return it unchanged.

    Only a single, non-hidden file name is accepted: no directory separators,
    backslashes, NUL bytes, ``.``/``..``, or characters outside the documented
    allow-list. The result is never used as a path prefix for uploads.
    """
    name = (raw or "").strip()
    if not name or name in (".", ".."):
        raise AudioProvisioningError("invalid_filename", "A file name is required")
    if "/" in name or "\\" in name or "\x00" in name:
        raise AudioProvisioningError(
            "invalid_filename", "File names must not contain a path separator"
        )
    if not _BASENAME_PATTERN.fullmatch(name):
        raise AudioProvisioningError(
            "invalid_filename", "File name contains unsupported characters"
        )
    return name


def file_sha256(path: Path, *, chunk_size: int = UPLOAD_CHUNK_SIZE) -> str:
    """Return the SHA-256 hex digest of one file without loading it into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


class AudioModelProvisioner:
    """Staging/install/select policy for one operator-controlled model root."""

    def __init__(
        self,
        model_dir: Path | None = None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.model_dir = (model_dir or resolve_model_directory(environ)).resolve(strict=False)

    @classmethod
    def from_environment(cls) -> AudioModelProvisioner:
        """Build a provisioner rooted at the deployment's model directory."""
        return cls(resolve_model_directory())

    # -- containment -----------------------------------------------------

    def _resolved(self, path: Path) -> Path:
        return path.expanduser().resolve(strict=False)

    def _within_model_dir(self, path: Path) -> bool:
        try:
            return self._resolved(path).is_relative_to(self.model_dir)
        except (OSError, RuntimeError):
            return False

    def _require_containment(self, path: Path) -> Path:
        resolved = self._resolved(path)
        if not resolved.is_relative_to(self.model_dir):
            raise AudioProvisioningError(
                "path_outside_model_dir",
                "Refusing to write outside the model directory",
            )
        return resolved

    # -- staging ---------------------------------------------------------

    def new_staging(self) -> Path:
        """Create one unique staging directory inside the model root."""
        try:
            self.model_dir.mkdir(parents=True, exist_ok=True)
            return Path(tempfile.mkdtemp(prefix=".staging-", dir=self.model_dir))
        except OSError as exc:
            raise AudioProvisioningError(
                "model_directory_unavailable",
                f"Could not create the model directory at {self.model_dir}: {exc}",
            ) from exc

    def cleanup(self, staging: Path | None) -> None:
        """Remove a staging directory; never touch a path outside the root."""
        if staging is None:
            return
        resolved = self._resolved(staging)
        if not self._within_model_dir(resolved):
            return
        shutil.rmtree(resolved, ignore_errors=True)

    # -- validation ------------------------------------------------------

    def validate(
        self,
        model_path: Path | str,
        class_map_path: Path | str,
        *,
        sample_rate: int = 16000,
        model_factory: Callable[[str, str, int], Any] | None = None,
    ) -> YamnetValidation:
        """Validate a staged or selectable pair through the adapter primitives."""
        return validate_yamnet_pair(
            str(model_path),
            str(class_map_path),
            sample_rate=sample_rate,
            model_factory=model_factory,
        )

    # -- install ---------------------------------------------------------

    def install(
        self,
        staged_model: Path,
        staged_class_map: Path,
        hashes: Mapping[str, str],
    ) -> tuple[str, str]:
        """Install a validated pair under content-addressed relative names."""
        model_hash = hashes.get("model", "")
        class_map_hash = hashes.get("class_map", "")
        if len(model_hash) < 16 or len(class_map_hash) < 16:
            raise AudioProvisioningError("invalid_hash", "Content hashes are required")
        model_name = f"yamnet-{model_hash[:16]}.onnx"
        class_map_name = f"yamnet-class-map-{class_map_hash[:16]}.csv"
        self._install_file(staged_model, self.model_dir / model_name)
        self._install_file(staged_class_map, self.model_dir / class_map_name)
        return self.config_value(model_name), self.config_value(class_map_name)

    def _install_file(self, source: Path, target: Path) -> None:
        destination = self._require_containment(target)
        if not source.is_file():
            raise AudioProvisioningError("staged_file_missing", "Staged upload is missing")
        try:
            os.replace(source, destination)
            os.chmod(destination, 0o600)
        except OSError as exc:
            raise AudioProvisioningError(
                "install_failed", f"Could not install the provisioned file: {exc}"
            ) from exc

    # -- select ----------------------------------------------------------

    def select(self, model_name: str, class_map_name: str) -> tuple[Path, Path]:
        """Resolve a pair of existing basenames from inside the model directory."""
        model = self._existing_file(model_name, missing_reason="model_not_found")
        class_map = self._existing_file(class_map_name, missing_reason="class_map_not_found")
        if model.suffix.lower() not in ALLOWED_MODEL_SUFFIXES:
            raise AudioProvisioningError(
                "model_format_unsupported", "Only .onnx YAMNet models are supported"
            )
        if class_map.suffix.lower() not in ALLOWED_CLASS_MAP_SUFFIXES:
            raise AudioProvisioningError("class_map_invalid", "Class maps must be .csv files")
        self._check_size(model, MAX_MODEL_BYTES, "model_too_large")
        self._check_size(class_map, MAX_CLASS_MAP_BYTES, "class_map_too_large")
        return model, class_map

    def _existing_file(self, raw: str, *, missing_reason: str) -> Path:
        name = safe_basename(raw)
        candidate = self.model_dir / name
        if candidate.is_symlink():
            raise AudioProvisioningError(
                "invalid_filename", "Symlinks are not accepted in the model directory"
            )
        resolved = self._resolved(candidate)
        if resolved.parent != self.model_dir:
            raise AudioProvisioningError(
                "path_outside_model_dir", "The file is outside the model directory"
            )
        if not resolved.is_file():
            raise AudioProvisioningError(missing_reason, f"'{name}' was not found")
        return resolved

    @staticmethod
    def _check_size(path: Path, limit: int, reason: str) -> None:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise AudioProvisioningError("model_not_found", str(exc)) from exc
        if size > limit:
            raise AudioProvisioningError(reason, f"File exceeds the {limit}-byte limit")

    # -- sidecar ---------------------------------------------------------

    @property
    def validation_record_path(self) -> Path:
        return self.model_dir / VALIDATION_RECORD_NAME

    def read_last_validation(self) -> dict[str, Any] | None:
        """Read the best-effort validation sidecar, tolerating every failure."""
        try:
            raw = self.validation_record_path.read_text(encoding="utf-8")
            record = json.loads(raw)
        except (OSError, ValueError, UnicodeError):
            return None
        return record if isinstance(record, dict) else None

    def write_last_validation(self, record: Mapping[str, Any]) -> None:
        """Persist the validation record atomically inside the model directory."""
        target = self._require_containment(self.validation_record_path)
        payload = dict(record)
        if "checked_at" not in payload:
            payload["checked_at"] = datetime.now(UTC).isoformat()
        try:
            self.model_dir.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=".audio-validation-", suffix=".tmp", dir=self.model_dir
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, sort_keys=True)
                os.replace(temp_name, target)
                os.chmod(target, 0o600)
            finally:
                Path(temp_name).unlink(missing_ok=True)
        except OSError:
            # The sidecar is telemetry only; a read-only model dir must not fail
            # an otherwise valid activation.
            return

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def config_value(name: str) -> str:
        """Return the portable config value for one installed basename."""
        return f"models/{Path(name).name}"

    def resolved_path(self, config_value: str) -> Path:
        """Resolve one configured path through the shared model-path rules."""
        return resolve_model_path(config_value)
