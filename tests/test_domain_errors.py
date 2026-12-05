"""Unit tests for adapter-neutral domain errors and their web mapping."""

from lookout.adapters.web.errors import http_exception_from
from lookout.domain.errors import (
    DomainError,
    ForbiddenError,
    InvalidRequestError,
    NotFoundError,
    UnsupportedCapabilityError,
)


def test_domain_error_kinds_are_transport_neutral() -> None:
    assert DomainError.kind == "domain_error"
    assert NotFoundError.kind == "not_found"
    assert ForbiddenError.kind == "forbidden"
    assert UnsupportedCapabilityError.kind == "unsupported"
    assert InvalidRequestError.kind == "invalid_request"
    for error in (NotFoundError, ForbiddenError, UnsupportedCapabilityError, InvalidRequestError):
        assert issubclass(error, DomainError)


def test_web_maps_domain_error_kinds_to_http_status() -> None:
    """TR-209: the web adapter owns the DomainError -> HTTP status mapping."""
    mapped = http_exception_from(NotFoundError("missing camera"))
    assert mapped.status_code == 404
    assert http_exception_from(ForbiddenError("disabled")).status_code == 403
    assert http_exception_from(UnsupportedCapabilityError("unsupported")).status_code == 501
    assert http_exception_from(InvalidRequestError("bad payload")).status_code == 400
    assert http_exception_from(DomainError("unknown kind")).status_code == 500


def test_web_maps_adapter_status_code_and_httpx_response() -> None:
    class StatusError(Exception):
        status_code = 502

    assert http_exception_from(StatusError("bad gateway")).status_code == 502

    class Response:
        status_code = 429

    class HTTPStatusError(Exception):
        response = Response()

    assert http_exception_from(HTTPStatusError("rate limited")).status_code == 429


def test_web_falls_back_to_500_for_untyped_errors() -> None:
    mapped = http_exception_from(RuntimeError("boom"))
    assert mapped.status_code == 500
    assert mapped.detail == "boom"
