"""Translate domain and adapter failures into HTTP responses.

The domain never imports a web framework: it raises ``DomainError`` subclasses
with a neutral ``kind``. This module owns the HTTP mapping and also preserves
the historical pass-through of third-party adapter errors that carry a
``status_code`` or an ``httpx.Response``.
"""

from __future__ import annotations

from fastapi import HTTPException

from lookout.adapters.native_stream_manager import MediaCaptureError
from lookout.domain.errors import DomainError

_DOMAIN_ERROR_STATUS: dict[str, int] = {
    "not_found": 404,
    "forbidden": 403,
    "unsupported": 501,
    "invalid_request": 400,
    "capture_failed": 502,
}


def http_exception_from(exc: Exception) -> HTTPException:
    """Map ``exc`` to the HTTP error the REST layer should surface."""
    if isinstance(exc, DomainError):
        domain_status = _DOMAIN_ERROR_STATUS.get(exc.kind, 500)
        return HTTPException(status_code=domain_status, detail=str(exc))

    if isinstance(exc, MediaCaptureError):
        return HTTPException(status_code=502, detail=str(exc))

    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        return HTTPException(status_code=int(status_code), detail=str(exc))

    response = getattr(exc, "response", None)
    response_status = getattr(response, "status_code", None)
    if response_status is not None:
        return HTTPException(status_code=int(response_status), detail=str(exc))

    return HTTPException(status_code=500, detail=str(exc))
