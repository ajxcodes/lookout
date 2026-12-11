"""Classify a raw configuration document against the running schema.

The setup wizard must never rewrite a document that a newer Lookout wrote:
pydantic reports those unknown keys as ``extra_forbidden``.  These helpers keep
that classification in one place so startup logging and the finalize guard
agree on what "written by a newer Lookout" means.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from lookout.config.schema import LookoutConfig

NEWER_CONFIG_REASON = "config_from_newer_lookout"
INVALID_CONFIG_REASON = "config_invalid"
PARSE_FAILED_REASON = "config_parse_failed"
CONFIG_LOAD_FAILED_REASON = "config_load_failed"


@dataclass(frozen=True)
class ConfigCompatibility:
    """Secret-free verdict about a raw configuration document."""

    compatible: bool
    reason: str | None
    unknown_fields: tuple[str, ...]
    invalid_fields: tuple[str, ...]
    detail: str

    def as_dict(self) -> dict[str, Any]:
        """Return the JSON-ready shape exposed by the setup routes."""
        return {
            "compatible": self.compatible,
            "reason": self.reason,
            "unknown_fields": list(self.unknown_fields),
            "invalid_fields": list(self.invalid_fields),
            "detail": self.detail,
        }


def _error_locations(exc: ValidationError) -> tuple[tuple[str, ...], tuple[str, ...]]:
    unknown: list[str] = []
    invalid: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        if error.get("type") == "extra_forbidden":
            unknown.append(location)
        else:
            invalid.append(location)
    return tuple(dict.fromkeys(unknown)), tuple(dict.fromkeys(invalid))


def inspect_config_document(document: Any) -> ConfigCompatibility:
    """Validate ``document`` as a ``LookoutConfig`` without echoing input values."""
    if not isinstance(document, Mapping):
        return ConfigCompatibility(
            compatible=False,
            reason=INVALID_CONFIG_REASON,
            unknown_fields=(),
            invalid_fields=(),
            detail="Configuration root is not a mapping",
        )
    try:
        LookoutConfig.model_validate(dict(document))
    except ValidationError as exc:
        unknown, invalid = _error_locations(exc)
        reason = NEWER_CONFIG_REASON if unknown else INVALID_CONFIG_REASON
        detail = f"{len(unknown) + len(invalid)} schema error(s)"
        return ConfigCompatibility(
            compatible=False,
            reason=reason,
            unknown_fields=unknown,
            invalid_fields=invalid,
            detail=detail,
        )
    return ConfigCompatibility(
        compatible=True,
        reason=None,
        unknown_fields=(),
        invalid_fields=(),
        detail="",
    )


def describe_load_error(path: str | Path, exc: BaseException) -> dict[str, Any]:
    """Return a secret-free startup load-failure record naming the file and fields."""
    if isinstance(exc, ValidationError):
        unknown, invalid = _error_locations(exc)
        fields = unknown + tuple(field for field in invalid if field not in unknown)
        cause = NEWER_CONFIG_REASON if unknown else INVALID_CONFIG_REASON
        detail = f"{len(fields)} schema error(s)"
    else:
        fields = ()
        cause = PARSE_FAILED_REASON
        detail = type(exc).__name__
    return {
        "path": str(path),
        "fields": list(fields),
        "reason": CONFIG_LOAD_FAILED_REASON,
        "cause": cause,
        "detail": detail,
    }
