"""Offline tests for the Ring OAuth wire layer, issuer, and rotation invariant.

No test in this module touches the network: every request is served by an
``httpx.MockTransport`` handler or fails inside the handler on purpose.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from lookout.adapters.ring_auth import (
    DEFAULT_USER_AGENT,
    RING_CLIENT_ID,
    PkcePair,
    RingAuthClient,
    RingOAuthError,
    RingOAuthTokens,
    RingSignalingHeaders,
    RingTwoFactorRequired,
    create_pkce_pair,
    merge_ring_token,
)
from lookout.adapters.ring_native import RingAuthError, decode_ring_token, encode_ring_token
from lookout.config.schema import LookoutConfig, RingConfig
from lookout.providers import auth_service
from lookout.providers.auth_service import sanitize_auth_result
from lookout.providers.ring.authenticator import RingAuthCliIssuer, RingOAuthIssuer
from lookout.providers.ring.driver import RingProviderDriver

_FIXTURES = Path(__file__).parent / "fixtures" / "ring_oauth"
_TOKEN_KEYS = {
    "access_token",
    "refresh_token",
    "id_token",
    "code",
    "code_verifier",
    "password",
}


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
    return data


def _mock_client(
    handler: Any,
) -> tuple[RingAuthClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return RingAuthClient(client=http), http


def _headers(request: httpx.Request) -> httpx.Headers:
    return httpx.Headers(request.headers)


def _json_body(request: httpx.Request) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(request.content)
    return value


async def test_password_grant_matches_synthetic_golden_fixture() -> None:
    """TR-8: the password grant wire shape matches the synthetic golden fixture."""
    fixture = _fixture("password_success.json")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(fixture["status"], json=fixture["response"])

    client, http = _mock_client(handler)
    try:
        tokens = await client.password_grant(
            fixture["request"]["email"],
            fixture["request"]["password"],
            code=fixture["request"]["code"],
            hardware_id=fixture["request"]["hardware_id"],
            scope=fixture["request"]["scope"],
        )
    finally:
        await http.aclose()

    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert request.url.path == "/oauth/token"
    assert _json_body(request) == {
        "client_id": RING_CLIENT_ID,
        "grant_type": "PASSWORD",
        "username": fixture["request"]["email"],
        "password": fixture["request"]["password"],
        "scope": fixture["request"]["scope"],
    }

    headers = _headers(request)
    assert headers["content-type"] == "application/json"
    assert headers["accept"] == "application/json"
    assert headers["user-agent"] == fixture["request"]["user_agent"]
    assert headers["hardware_id"] == fixture["request"]["hardware_id"]
    assert headers["2fa-support"] == "true"
    assert headers["2fa-code"] == fixture["request"]["code"]

    assert tokens == RingOAuthTokens(
        access_token=fixture["response"]["access_token"],
        refresh_token=fixture["response"]["refresh_token"],
        token_type=fixture["response"]["token_type"],
        expires_in=fixture["response"]["expires_in"],
        created_at=datetime.fromtimestamp(fixture["response"]["created_at"], tz=UTC),
        scope=fixture["response"]["scope"],
    )


async def test_refresh_grant_matches_synthetic_golden_fixture_and_scope() -> None:
    """TR-9: the refresh grant sends only the inner token/client/scope once."""
    fixture = _fixture("refresh_success.json")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(fixture["status"], json=fixture["response"])

    client, http = _mock_client(handler)
    try:
        tokens = await client.refresh(
            fixture["request"]["refresh_token"],
            scope=fixture["request"]["scope"],
            hardware_id=fixture["request"]["hardware_id"],
        )
    finally:
        await http.aclose()

    assert len(calls) == 1
    sent = _json_body(calls[0])
    assert sent == {
        "client_id": RING_CLIENT_ID,
        "grant_type": "REFRESH_TOKEN",
        "refresh_token": fixture["request"]["refresh_token"],
        "scope": fixture["request"]["scope"],
    }
    assert "username" not in sent
    assert "password" not in sent
    assert "2fa-code" not in _headers(calls[0])

    assert tokens.access_token == fixture["response"]["access_token"]
    assert tokens.refresh_token == fixture["response"]["refresh_token"]
    assert tokens.token_type == fixture["response"]["token_type"]
    assert tokens.expires_in == fixture["response"]["expires_in"]
    assert tokens.created_at == datetime.fromtimestamp(fixture["response"]["created_at"], tz=UTC)
    assert tokens.scope == fixture["response"]["scope"]


@pytest.mark.parametrize(
    ("body", "content"),
    [
        ({"token_type": "Bearer"}, None),
        ({"access_token": "", "token_type": "Bearer"}, None),
        (None, b'["synthetic-body-marker"]'),
        ({"access_token": "synthetic-access-token", "expires_in": True}, None),
        ({"access_token": "synthetic-access-token", "expires_in": "not-a-number"}, None),
        ({"access_token": "synthetic-access-token", "token_type": "MAC"}, None),
    ],
)
async def test_oauth_response_requires_access_token_and_rejects_non_bearer(
    body: dict[str, Any] | None, content: bytes | None
) -> None:
    """TR-10: malformed success payloads map to safe ``invalid_response`` errors."""

    def handler(request: httpx.Request) -> httpx.Response:
        if content is not None:
            return httpx.Response(200, content=content)
        return httpx.Response(200, json=body)

    client, http = _mock_client(handler)
    try:
        with pytest.raises(RingOAuthError) as excinfo:
            await client.refresh("synthetic-refresh-token")
    finally:
        await http.aclose()

    assert excinfo.value.kind == "invalid_response"
    assert "synthetic-body-marker" not in str(excinfo.value)
    assert "none" not in str(excinfo.value).lower()


async def test_two_factor_challenge_and_invalid_code_map_to_safe_errors(caplog: Any) -> None:
    """TR-11: a challenge and a rejected code map to distinct safe errors."""
    challenge = _fixture("two_factor_challenge.json")
    invalid_code = _fixture("two_factor_invalid_code.json")

    def challenge_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(challenge["status"], json=challenge["response"])

    client, http = _mock_client(challenge_handler)
    try:
        with pytest.raises(RingTwoFactorRequired) as excinfo:
            await client.password_grant("ring@example.invalid", "synthetic-password")
    finally:
        await http.aclose()

    assert excinfo.value.kind == "two_factor_required"
    assert excinfo.value.status_code == 412
    assert excinfo.value.tsv_state == "pending"
    assert challenge["response"]["error_description"] not in str(excinfo.value)
    assert "synthetic-refresh-token" not in str(excinfo.value)

    def invalid_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(invalid_code["status"], json=invalid_code["response"])

    client, http = _mock_client(invalid_handler)
    try:
        with pytest.raises(RingOAuthError) as excinfo:
            await client.password_grant(
                "ring@example.invalid",
                "synthetic-password",
                code="synthetic-otp",
            )
    finally:
        await http.aclose()

    assert excinfo.value.kind == "invalid_two_factor_code"
    assert excinfo.value.status_code == 400
    assert invalid_code["response"]["error_description"] not in str(excinfo.value)
    assert "synthetic-unknown-state" not in str(excinfo.value)
    assert "synthetic-otp" not in str(excinfo.value)


async def test_invalid_grant_and_rate_limit_mapping_do_not_retry() -> None:
    """TR-12: 400/401/403/429 map safely and each route is attempted once."""
    invalid_grant = _fixture("invalid_grant.json")
    rate_limited = _fixture("rate_limited.json")

    async def _call(status: int, body: dict[str, Any]) -> tuple[RingOAuthError, int]:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            headers = {"retry-after": str(rate_limited["retry_after"])} if status == 429 else {}
            return httpx.Response(status, json=body, headers=headers)

        client, http = _mock_client(handler)
        try:
            with pytest.raises(RingOAuthError) as excinfo:
                await client.refresh("synthetic-refresh-token")
        finally:
            await http.aclose()
        return excinfo.value, len(calls)

    for status in (400, 401):
        error, attempts = await _call(status, invalid_grant["response"])
        assert error.kind == "invalid_grant"
        assert error.status_code == status
        assert attempts == 1

    denied, attempts = await _call(403, {"error": "access_denied"})
    assert denied.kind == "access_denied"
    assert denied.status_code == 403
    assert attempts == 1

    limited, attempts = await _call(429, rate_limited["response"])
    assert limited.kind == "rate_limited"
    assert limited.retry_after_seconds == rate_limited["retry_after"]
    assert attempts == 1


async def test_transport_and_malformed_response_errors_never_synthesize_tokens() -> None:
    """TR-13: transport and malformed-response failures never return tokens."""
    malformed = _fixture("malformed_response.json")

    for error in (
        httpx.ConnectTimeout("synthetic timeout"),
        httpx.ConnectError("synthetic connect failure"),
    ):

        def transport_handler(request: httpx.Request, failure: Exception = error) -> httpx.Response:
            raise failure

        client, http = _mock_client(transport_handler)
        try:
            with pytest.raises(RingOAuthError) as excinfo:
                await client.password_grant("ring@example.invalid", "synthetic-password")
        finally:
            await http.aclose()

        assert excinfo.value.kind == "network_error"
        assert "synthetic-fabricated-token" not in str(excinfo.value)
        assert "synthetic-password" not in str(excinfo.value)

    def malformed_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(malformed["status"], content=malformed["raw_body"].encode())

    client, http = _mock_client(malformed_handler)
    try:
        with pytest.raises(RingOAuthError) as excinfo:
            await client.password_grant("ring@example.invalid", "synthetic-password")
    finally:
        await http.aclose()

    assert excinfo.value.kind == "invalid_response"
    assert "synthetic-fabricated-token" not in str(excinfo.value)
    assert "synthetic-password" not in str(excinfo.value)


def test_pkce_s256_matches_rfc7636_vector() -> None:
    """TR-14: the RFC 7636 S256 vector is reproduced; the verifier stays hidden."""
    pair = create_pkce_pair(verifier="dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
    assert isinstance(pair, PkcePair)
    assert pair.method == "S256"
    assert pair.challenge == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk" not in repr(pair)

    generated = create_pkce_pair()
    assert len(generated.verifier) == 43
    assert generated.challenge


async def test_scoped_authorize_and_exchange_match_synthetic_fixture(caplog: Any) -> None:
    """TR-15: the scoped flow sends the challenge once and verifier once."""
    fixture = _fixture("scoped_exchange.json")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/oauth/v2/authorize":
            return httpx.Response(302, headers={"location": fixture["authorize_location"]})
        return httpx.Response(fixture["status"], json=fixture["response"])

    client, http = _mock_client(handler)
    try:
        authorization = await client.authorize(
            fixture["scope"], redirect_uri=fixture["redirect_uri"]
        )
        assert len(calls) == 1
        authorize_request = calls[0]
        assert authorize_request.method == "GET"
        assert authorize_request.url.path == "/oauth/v2/authorize"
        params = authorize_request.url.params
        assert params["client_id"] == RING_CLIENT_ID
        assert params["response_type"] == "code"
        assert params["scope"] == fixture["scope"]
        assert params["code_challenge_method"] == "S256"
        assert (
            params["code_challenge"] == create_pkce_pair(verifier=authorization.verifier).challenge
        )
        assert params["redirect_uri"] == fixture["redirect_uri"]
        assert authorization.status_code == 302
        assert authorization.location == fixture["authorize_location"]
        assert authorization.verifier not in repr(authorization)
        assert authorization.location not in repr(authorization)

        tokens = await client.exchange_scoped_code(
            fixture["request"]["code"],
            authorization.verifier,
            scope=fixture["scope"],
            redirect_uri=fixture["redirect_uri"],
        )
    finally:
        await http.aclose()

    assert len(calls) == 2
    sent = _json_body(calls[1])
    assert sent == {
        "client_id": RING_CLIENT_ID,
        "grant_type": "authorization_code",
        "code": fixture["request"]["code"],
        "code_verifier": authorization.verifier,
        "scope": fixture["scope"],
        "redirect_uri": fixture["redirect_uri"],
    }
    assert tokens.access_token == fixture["response"]["access_token"]
    assert tokens.scope == fixture["response"]["scope"]
    assert authorization.verifier not in caplog.text
    assert fixture["request"]["code"] not in caplog.text


async def test_v2_two_factor_headers_and_payload_are_forwarded() -> None:
    """TR-16: caller payload and observed v2 headers pass through unchanged."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"status": "ok", "synthetic": True})

    client, http = _mock_client(handler)
    try:
        payload = {"challenge": "synthetic-challenge", "tsv_state": "synthetic-tsv"}
        result = await client.verify_two_factor(
            "synthetic-otp",
            payload,
            mfa_support_version="synthetic-mfa-version",
            totp_version="synthetic-totp-version",
        )
        assert result["status"] == "ok"
        request = calls[0]
        assert request.url.path == "/oauth/v2/verify"
        assert _json_body(request) == payload
        headers = _headers(request)
        assert headers["2fa-code"] == "synthetic-otp"
        assert headers["2fa-support"] == "true"
        assert headers["mfa-support-version"] == "synthetic-mfa-version"
        assert headers["totp-version"] == "synthetic-totp-version"

        legacy_payload = {"challenge": "synthetic-legacy-challenge"}
        await client.verify_two_factor(
            "synthetic-otp",
            legacy_payload,
            endpoint="/2fa/verify_code",
            mfa_support_version="synthetic-mfa-version",
            totp_version="synthetic-totp-version",
        )
    finally:
        await http.aclose()

    assert calls[1].url.path == "/2fa/verify_code"
    assert _json_body(calls[1]) == legacy_payload


def test_signaling_headers_match_observed_set() -> None:
    """TR-17: exactly the six observed headers are produced from a bearer token."""
    headers = RingSignalingHeaders.from_bearer_token(
        "synthetic-access-token",
        auth_type="synthetic-auth-type",
        client_id="synthetic-client-id",
        correlation_id="synthetic-correlation-id",
        user_agent="synthetic-user-agent",
    ).as_dict()

    assert headers == {
        "Authorization": "Bearer synthetic-access-token",
        "X-Sig-API-Version": "4.1",
        "X-Sig-Auth-Type": "synthetic-auth-type",
        "X-Sig-Client-ID": "synthetic-client-id",
        "X-App-Correlation-ID": "synthetic-correlation-id",
        "User-Agent": "synthetic-user-agent",
    }
    assert set(headers) == {
        "Authorization",
        "X-Sig-API-Version",
        "X-Sig-Auth-Type",
        "X-Sig-Client-ID",
        "X-App-Correlation-ID",
        "User-Agent",
    }

    default = RingSignalingHeaders.from_bearer_token(
        "synthetic-access-token",
        auth_type="synthetic-auth-type",
        client_id="synthetic-client-id",
    ).as_dict()
    assert default["User-Agent"] == DEFAULT_USER_AGENT
    assert uuid.UUID(default["X-App-Correlation-ID"])


@pytest.mark.parametrize(
    "overrides",
    [
        {"access_token": ""},
        {"access_token": "synthetic-token\r\nX-Evil: 1"},
        {"auth_type": ""},
        {"auth_type": "synthetic\r\nX-Evil: 1"},
        {"client_id": ""},
        {"client_id": "synthetic\nX-Evil: 1"},
        {"correlation_id": ""},
        {"correlation_id": "synthetic\rX-Evil: 1"},
    ],
)
def test_signaling_headers_reject_empty_or_injection_values(
    overrides: dict[str, str],
) -> None:
    """TR-18: empty or CR/LF-bearing values raise before a header dict exists."""
    values = {
        "access_token": "synthetic-access-token",
        "auth_type": "synthetic-auth-type",
        "client_id": "synthetic-client-id",
        "correlation_id": "synthetic-correlation-id",
    }
    values.update(overrides)
    with pytest.raises(ValueError):
        RingSignalingHeaders.from_bearer_token(
            values["access_token"],
            auth_type=values["auth_type"],
            client_id=values["client_id"],
            correlation_id=values["correlation_id"],
        )


def test_merge_ring_token_preserves_pnc_and_unknown_fields() -> None:
    """TR-19: nested pnc and unknown keys survive; rt and hid are replaced."""
    pnc = {"token": "synthetic-push-token", "machines": [{"id": "synthetic-machine"}]}
    existing = encode_ring_token(
        {"rt": "synthetic-old-refresh", "hid": "synthetic-old-hid", "pnc": pnc, "extra": {"a": 1}}
    )
    issued = encode_ring_token({"rt": "synthetic-new-refresh", "hid": "synthetic-new-hid"})

    merged = decode_ring_token(merge_ring_token(existing, issued))

    assert merged["pnc"] == pnc
    assert merged["extra"] == {"a": 1}
    assert merged["rt"] == "synthetic-new-refresh"
    assert merged["hid"] == "synthetic-new-hid"


def test_merge_ring_token_keeps_hid_when_issuer_omits_it() -> None:
    """TR-20: omission and empty ``hid`` never erase or fabricate a hardware id."""
    existing = encode_ring_token({"rt": "synthetic-old-refresh", "hid": "synthetic-old-hid"})
    issued_without_hid = encode_ring_token({"rt": "synthetic-new-refresh"})
    retained = decode_ring_token(merge_ring_token(existing, issued_without_hid))
    assert retained["hid"] == "synthetic-old-hid"

    existing_without_hid = encode_ring_token({"rt": "synthetic-old-refresh"})
    absent = decode_ring_token(merge_ring_token(existing_without_hid, issued_without_hid))
    assert "hid" not in absent

    empty_hid = encode_ring_token({"rt": "synthetic-new-refresh", "hid": ""})
    still_retained = decode_ring_token(merge_ring_token(existing, empty_hid))
    assert still_retained["hid"] == "synthetic-old-hid"
    still_absent = decode_ring_token(merge_ring_token(existing_without_hid, empty_hid))
    assert "hid" not in still_absent


async def test_ring_oauth_issuer_uses_async_client_and_disposes_session() -> None:
    """TR-21: the injected client handles the grant and the session is dropped."""
    fixture = _fixture("password_success.json")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(fixture["status"], json=fixture["response"])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    issuer = RingOAuthIssuer(
        lambda: RingAuthClient(client=http),
        hardware_id="synthetic-hardware-id",
    )
    try:
        session_id = issuer.begin_login(fixture["request"]["email"], fixture["request"]["password"])
        raw = issuer.complete(session_id, fixture["request"]["code"])
    finally:
        await http.aclose()

    inner = decode_ring_token(raw)
    assert inner["rt"] == fixture["response"]["refresh_token"]
    assert inner["hid"] == "synthetic-hardware-id"
    assert session_id not in issuer._sessions
    assert len(calls) == 1
    assert calls[0].url.path == "/oauth/token"


async def test_ring_oauth_issuer_complete_works_from_running_event_loop() -> None:
    """TR-22: synchronous ``complete`` works inside a running event loop."""
    fixture = _fixture("password_success.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(fixture["status"], json=fixture["response"])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    issuer = RingOAuthIssuer(lambda: RingAuthClient(client=http))
    try:
        session_id = issuer.begin_login(fixture["request"]["email"], fixture["request"]["password"])
        raw = issuer.complete(session_id, fixture["request"]["code"])
    finally:
        await http.aclose()

    assert decode_ring_token(raw)["rt"] == fixture["response"]["refresh_token"]


async def test_ring_oauth_issuer_failure_disposes_without_returning_token() -> None:
    """TR-23: every failure path raises safely and drops the credential session."""
    fixture = _fixture("invalid_grant.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(fixture["status"], json=fixture["response"])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    issuer = RingOAuthIssuer(lambda: RingAuthClient(client=http))
    try:
        with pytest.raises(RingAuthError):
            issuer.complete("missing-session", "synthetic-otp")
        assert issuer._sessions == {}

        session_id = issuer.begin_login("ring@example.invalid", "synthetic-password")
        with pytest.raises(RingAuthError) as excinfo:
            issuer.complete(session_id, "synthetic-otp")
    finally:
        await http.aclose()

    message = f"{excinfo.value!s} {excinfo.value!r}"
    assert "synthetic-password" not in message
    assert "synthetic-otp" not in message
    assert "synthetic-access-token" not in message
    assert issuer._sessions == {}


async def test_python_issuer_rotation_preserves_existing_pnc(tmp_path: Path) -> None:
    """TR-24: Python issuance through the driver keeps the original pnc block."""
    fixture = _fixture("password_success.json")
    pnc = {"token": "synthetic-push-token", "machines": [{"id": "synthetic-machine"}]}
    original = encode_ring_token(
        {"rt": "synthetic-old-refresh", "hid": "synthetic-old-hid", "pnc": pnc}
    )
    config = LookoutConfig(
        ring=RingConfig(
            email="ring@example.invalid",
            refresh_token=original,
            auth_token=original,
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(fixture["status"], json=fixture["response"])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    issuer = RingOAuthIssuer(
        lambda: RingAuthClient(client=http),
        hardware_id="synthetic-new-hid",
    )
    driver = RingProviderDriver(token_issuer=issuer)
    try:
        login = await auth_service.login(
            "ring",
            {"email": "ring@example.invalid", "password": "synthetic-password"},
            config,
            driver=driver,
            force=True,
            sidecar_dir=tmp_path / "sidecars",
        )
        assert login.status == "2fa_required"
        result = await auth_service.verify(
            "ring",
            str(login.session_id),
            "synthetic-otp",
            config,
            driver=driver,
            sidecar_dir=tmp_path / "sidecars",
        )
    finally:
        await http.aclose()

    assert result.status == "authenticated"
    written = decode_ring_token(config.ring.refresh_token or "")
    assert written["pnc"] == pnc
    assert written["rt"] == fixture["response"]["refresh_token"]
    assert written["hid"] == "synthetic-new-hid"

    sanitized = sanitize_auth_result(result)
    assert "refresh_token" not in sanitized
    assert "auth_token" not in sanitized
    assert fixture["response"]["refresh_token"] not in json.dumps(sanitized)


def test_default_driver_keeps_node_issuer_fallback() -> None:
    """TR-25: discovery constructs the Node issuer, not the Python spike issuer."""
    driver = RingProviderDriver()
    assert isinstance(driver.token_issuer, RingAuthCliIssuer)
    assert not isinstance(driver.token_issuer, RingOAuthIssuer)


def test_token_models_repr_and_errors_omit_secrets() -> None:
    """TR-26: dataclass reprs and error strings never expose token material."""
    tokens = RingOAuthTokens(
        access_token="synthetic-access-token",
        refresh_token="synthetic-refresh-token",
    )
    headers = RingSignalingHeaders.from_bearer_token(
        "synthetic-access-token",
        auth_type="synthetic-auth-type",
        client_id="synthetic-client-id",
    )
    error = RingOAuthError("Ring rejected the credentials", kind="invalid_grant")

    for text in (repr(tokens), repr(headers), str(error), repr(error)):
        assert "synthetic-access-token" not in text
        assert "synthetic-refresh-token" not in text
        assert "synthetic-password" not in text
        assert "synthetic-otp" not in text
        assert "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk" not in text


def test_committed_oauth_fixtures_are_synthetic_and_cover_primary_grants() -> None:
    """TR-27: committed fixtures are synthetic and cover both primary grants."""
    fixtures = sorted(_FIXTURES.glob("*.json"))
    assert fixtures

    grant_types: set[str] = set()

    def _check_tokens(node: Any, name: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _TOKEN_KEYS:
                    assert isinstance(value, str) and value.startswith("synthetic-"), (
                        f"{name}:{key} is not a synthetic placeholder"
                    )
                _check_tokens(value, name)
        elif isinstance(node, list):
            for item in node:
                _check_tokens(item, name)

    for path in fixtures:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data.get("synthetic") is True, f"{path.name} is missing synthetic=true"
        assert "example.invalid" in json.dumps(data), f"{path.name} lacks example.invalid"
        _check_tokens(data, path.name)
        request = data.get("request")
        if isinstance(request, dict):
            grant_type = request.get("grant_type")
            if isinstance(grant_type, str):
                grant_types.add(grant_type)

    assert {"PASSWORD", "REFRESH_TOKEN"} <= grant_types
    for name in ("password_success.json", "refresh_success.json"):
        response = _fixture(name)["response"]
        assert response["access_token"].startswith("synthetic-")
        assert response["refresh_token"].startswith("synthetic-")
