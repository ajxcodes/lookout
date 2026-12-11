"""Adapter-neutral domain failures.

The domain raises these types instead of importing a transport library. Each
error carries a machine-readable ``kind``; the web adapter (or any other
transport) maps that kind to its own representation. No HTTP type lives here.
"""

from __future__ import annotations


class DomainError(Exception):
    """Base class for transport-neutral domain failures; translated by adapters."""

    kind: str = "domain_error"


class NotFoundError(DomainError):
    """A requested domain entity (camera, event, ...) does not exist; maps to 404."""

    kind = "not_found"


class ForbiddenError(DomainError):
    """The entity exists but the operation is disabled or not permitted; maps to 403."""

    kind = "forbidden"


class UnsupportedCapabilityError(DomainError):
    """The device or configuration does not support the requested capability; maps to 501."""

    kind = "unsupported"


class InvalidRequestError(DomainError):
    """The request payload violates a domain invariant; maps to 400."""

    kind = "invalid_request"


class CaptureFailedError(DomainError):
    """A manual snapshot/clip could not be produced; maps to 502."""

    kind = "capture_failed"
