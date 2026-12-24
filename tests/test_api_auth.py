"""Tests for aiophyn authentication logic (issues #56 / #60).

Verifies that:
- async_authenticate prefers the REFRESH_TOKEN_AUTH flow when a refresh token
  is available, avoiding unnecessary SRP round-trips.
- It falls back to full SRP when the refresh token is expired / invalid, and
  clears the stale token so the next call goes straight to SRP.
- _apply_auth_result preserves an existing refresh token when the Cognito
  response does not include a new one (REFRESH_TOKEN_AUTH never returns one).
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aiophyn.api import API
from botocore.exceptions import ClientError as BotocoreClientError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_api(refresh_token: str | None = "rt-existing") -> API:
    """Return an API instance with a minimal fake session and pre-set tokens."""
    api = API.__new__(API)
    api._username = "test@example.com"
    api._password = "password"
    api._cognito = {
        "app_client_id": "client-id",
        "pool_id": "pool-id",
        "region": "us-east-1",
    }
    api._session = None
    api._iot_id = None
    api._iot_credentials = None
    api.mqtt = None
    api._id_token = None
    api._refresh_token = refresh_token
    api.verify_ssl = True
    api.proxy = None
    api.proxy_port = None
    api.proxy_url = None
    api._token = None
    api._token_expiration = None
    return api


def _auth_result(*, include_refresh: bool = True) -> dict:
    """Fake Cognito AuthenticationResult response."""
    res: dict = {
        "AccessToken": "new-access-token",
        "ExpiresIn": 3600,
        "IdToken": "new-id-token",
        "TokenType": "Bearer",
    }
    if include_refresh:
        res["RefreshToken"] = "new-refresh-token"
    return {"AuthenticationResult": res}


# ---------------------------------------------------------------------------
# _apply_auth_result
# ---------------------------------------------------------------------------

class TestApplyAuthResult:
    def test_stores_tokens(self):
        api = _make_api(refresh_token=None)
        api._apply_auth_result(_auth_result(include_refresh=True))
        assert api._token == "new-access-token"
        assert api._id_token == "new-id-token"
        assert api._refresh_token == "new-refresh-token"
        assert api._token_expiration is not None

    def test_preserves_existing_refresh_token_when_absent(self):
        """REFRESH_TOKEN_AUTH never returns a RefreshToken — must keep the old one."""
        api = _make_api(refresh_token="rt-existing")
        api._apply_auth_result(_auth_result(include_refresh=False))
        assert api._refresh_token == "rt-existing"

    def test_overwrites_refresh_token_when_present(self):
        api = _make_api(refresh_token="rt-old")
        api._apply_auth_result(_auth_result(include_refresh=True))
        assert api._refresh_token == "new-refresh-token"


# ---------------------------------------------------------------------------
# async_authenticate — refresh-first, SRP fallback
# ---------------------------------------------------------------------------

class TestAsyncAuthenticate:
    def test_uses_refresh_token_when_available(self):
        """With a valid refresh token, no SRP call should be made."""
        api = _make_api(refresh_token="rt-existing")
        refresh_result = _auth_result(include_refresh=False)
        srp_called = []

        async def fake_run_blocking(fn):
            if fn == api._authenticate:
                srp_called.append(True)
            return refresh_result

        api._run_blocking = fake_run_blocking

        asyncio.run(api.async_authenticate())

        assert not srp_called, "SRP should not be called when refresh token is available"
        assert api._refresh_token == "rt-existing"  # preserved (no new one returned)
        assert api._token == "new-access-token"

    def test_falls_back_to_srp_when_refresh_fails(self):
        """Expired refresh token → clears it, then falls back to SRP."""
        api = _make_api(refresh_token="rt-expired")
        srp_result = _auth_result(include_refresh=True)

        botocore_err = BotocoreClientError(
            {"Error": {"Code": "NotAuthorizedException", "Message": "Expired"}},
            "InitiateAuth",
        )

        async def fake_run_blocking(fn):
            if fn == api._refresh_token_auth:
                raise botocore_err
            return srp_result

        api._run_blocking = fake_run_blocking

        asyncio.run(api.async_authenticate())

        # Stale refresh token must be cleared; SRP result applied (includes new rt)
        assert api._refresh_token == "new-refresh-token"
        assert api._token == "new-access-token"

    def test_skips_refresh_when_no_refresh_token(self):
        """No refresh token → straight to SRP, no attempt at REFRESH_TOKEN_AUTH."""
        api = _make_api(refresh_token=None)
        srp_result = _auth_result(include_refresh=True)
        called = []

        async def fake_run_blocking(fn):
            called.append(getattr(fn, "__name__", repr(fn)))
            return srp_result

        api._run_blocking = fake_run_blocking

        asyncio.run(api.async_authenticate())

        assert api._token == "new-access-token"
        assert "_refresh_token_auth" not in called

    def test_allow_refresh_false_skips_refresh(self):
        """allow_refresh=False must bypass the refresh flow even if token exists."""
        api = _make_api(refresh_token="rt-existing")
        srp_result = _auth_result(include_refresh=True)
        called = []

        async def fake_run_blocking(fn):
            called.append(getattr(fn, "__name__", repr(fn)))
            return srp_result

        api._run_blocking = fake_run_blocking

        asyncio.run(api.async_authenticate(allow_refresh=False))

        assert "_refresh_token_auth" not in called
        assert api._token == "new-access-token"


# ---------------------------------------------------------------------------
# async_authenticate — transport failures (aiophyn PR #7)
# ---------------------------------------------------------------------------

from botocore.exceptions import EndpointConnectionError

from aiophyn.errors import AuthenticationError, RequestError


class TestAuthenticateTransportErrors:
    def test_srp_transport_failure_becomes_request_error(self):
        """A network outage during SRP login must surface as RequestError so
        callers can treat it as transient (ConfigEntryNotReady in HA)."""
        api = _make_api(refresh_token=None)

        async def fake_run_blocking(fn):
            raise EndpointConnectionError(endpoint_url="https://cognito")

        api._run_blocking = fake_run_blocking

        with pytest.raises(RequestError):
            asyncio.run(api.async_authenticate())

    def test_refresh_transport_failure_becomes_request_error_and_keeps_token(self):
        """Transport failure on the refresh path must not fall through to SRP
        and must keep the refresh token for the next attempt."""
        api = _make_api(refresh_token="rt-existing")
        srp_called = []

        async def fake_run_blocking(fn):
            if fn == api._authenticate:
                srp_called.append(True)
            raise EndpointConnectionError(endpoint_url="https://cognito")

        api._run_blocking = fake_run_blocking

        with pytest.raises(RequestError):
            asyncio.run(api.async_authenticate())

        assert not srp_called
        assert api._refresh_token == "rt-existing"

    def test_bad_credentials_still_authentication_error(self):
        api = _make_api(refresh_token=None)
        err = BotocoreClientError(
            {"Error": {"Code": "NotAuthorizedException", "Message": "bad"}},
            "InitiateAuth",
        )

        async def fake_run_blocking(fn):
            raise err

        api._run_blocking = fake_run_blocking

        with pytest.raises(AuthenticationError):
            asyncio.run(api.async_authenticate())


# ---------------------------------------------------------------------------
# _run_blocking — bounded wait (aiophyn #4)
# ---------------------------------------------------------------------------

import aiophyn.api as api_module


class TestRunBlockingTimeout:
    def test_hung_blocking_call_raises_request_error(self, monkeypatch):
        """A Cognito call that never returns must not hang the caller forever."""
        monkeypatch.setattr(api_module, "AUTH_TIMEOUT", 0.05)
        api = _make_api(refresh_token=None)

        import threading
        release = threading.Event()

        def hung_authenticate():
            release.wait(2)
            return _auth_result()

        api._authenticate = hung_authenticate
        try:
            with pytest.raises(RequestError):
                asyncio.run(asyncio.wait_for(api.async_authenticate(), timeout=1))
        finally:
            release.set()

    def test_fast_blocking_call_returns_result(self):
        api = _make_api(refresh_token=None)
        api._authenticate = lambda: _auth_result()

        asyncio.run(api.async_authenticate())

        assert api._token == "new-access-token"


# ---------------------------------------------------------------------------
# Cognito ClientError classification (aiophyn #10)
# ---------------------------------------------------------------------------

class TestCognitoErrorClassification:
    @pytest.mark.parametrize(
        "code",
        [
            "TooManyRequestsException",
            "LimitExceededException",
            "InternalErrorException",
        ],
    )
    def test_transient_cognito_error_during_srp_becomes_request_error(self, code):
        """Cognito throttling / 5xx ClientErrors are transient, not bad credentials."""
        api = _make_api(refresh_token=None)
        err = BotocoreClientError(
            {"Error": {"Code": code, "Message": "try later"}},
            "InitiateAuth",
        )

        async def fake_run_blocking(fn):
            raise err

        api._run_blocking = fake_run_blocking

        with pytest.raises(RequestError):
            asyncio.run(api.async_authenticate())

    @pytest.mark.parametrize(
        "code",
        [
            "TooManyRequestsException",
            "InternalErrorException",
        ],
    )
    def test_transient_cognito_error_during_refresh_keeps_token_and_raises_request_error(
        self, code
    ):
        """Transient Cognito errors during refresh must not clear the refresh token or hammer SRP."""
        api = _make_api(refresh_token="rt-existing")
        srp_called = []
        err = BotocoreClientError(
            {"Error": {"Code": code, "Message": "throttled"}},
            "InitiateAuth",
        )

        async def fake_run_blocking(fn):
            if fn == api._authenticate:
                srp_called.append(True)
            raise err

        api._run_blocking = fake_run_blocking

        with pytest.raises(RequestError):
            asyncio.run(api.async_authenticate())

        assert not srp_called
        assert api._refresh_token == "rt-existing"

    @pytest.mark.parametrize(
        "code",
        [
            "NotAuthorizedException",
            "UserNotFoundException",
            "PasswordResetRequiredException",
            "UserNotConfirmedException",
        ],
    )
    def test_credential_cognito_errors_raise_authentication_error(self, code):
        """Genuine Cognito credential errors must still raise AuthenticationError."""
        api = _make_api(refresh_token=None)
        err = BotocoreClientError(
            {"Error": {"Code": code, "Message": "denied"}},
            "InitiateAuth",
        )

        async def fake_run_blocking(fn):
            raise err

        api._run_blocking = fake_run_blocking

        with pytest.raises(AuthenticationError, match=code):
            asyncio.run(api.async_authenticate())


# ---------------------------------------------------------------------------
# _request() — 401/403 recovery, SRP fallback, leeway & concurrency (aiophyn #10)
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta
from aiohttp.client_exceptions import ClientResponseError


class _FakeResponse:
    """Minimal async context manager emulating an aiohttp response."""

    def __init__(self, status: int, payload: dict | None = None) -> None:
        self.status = status
        self._payload = payload if payload is not None else {"ok": True}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=self.status,
                message=f"HTTP {self.status}",
            )

    async def json(self, content_type=None) -> dict:
        return self._payload


class _FakeSession:
    """Fake aiohttp.ClientSession returning scripted responses and recording headers."""

    def __init__(self, handler) -> None:
        self.closed = False
        self._handler = handler
        self.calls: list[dict] = []

    def request(self, method: str, url: str, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        self.calls.append({"method": method, "url": url, "headers": headers})
        return self._handler(method, url, headers)


class TestRequestAuthRecovery:
    def test_401_recovers_via_refresh_without_srp(self, monkeypatch):
        monkeypatch.setattr(api_module, "AUTH_RETRY_DELAY", 0.0)
        api = _make_api(refresh_token="rt-existing")
        api._token = "stale-token"
        api._token_expiration = datetime.now() + timedelta(seconds=3600)

        auth_calls: list[str] = []

        async def fake_run_blocking(fn):
            auth_calls.append(fn.__name__)
            return {
                "AuthenticationResult": {
                    "AccessToken": "refreshed-token",
                    "ExpiresIn": 3600,
                    "IdToken": "refreshed-id",
                }
            }

        api._run_blocking = fake_run_blocking

        statuses = iter([401, 200])
        session = _FakeSession(lambda m, u, h: _FakeResponse(next(statuses)))
        api._session = session

        result = asyncio.run(api._request("get", "https://api.phyn.com/test"))

        assert result == {"ok": True}
        assert auth_calls == ["_refresh_token_auth"]
        assert session.calls[0]["headers"]["Authorization"] == "stale-token"
        assert session.calls[1]["headers"]["Authorization"] == "refreshed-token"

    def test_401_persisting_after_refresh_falls_back_to_srp_and_recovers(self, monkeypatch):
        """If REFRESH_TOKEN_AUTH does not clear 401, retry with fresh SRP login."""
        monkeypatch.setattr(api_module, "AUTH_RETRY_DELAY", 0.0)
        api = _make_api(refresh_token="rt-existing")
        api._token = "stale-token"
        api._token_expiration = datetime.now() + timedelta(seconds=3600)

        auth_calls: list[str] = []

        async def fake_run_blocking(fn):
            auth_calls.append(fn.__name__)
            if fn == api._refresh_token_auth:
                return {
                    "AuthenticationResult": {
                        "AccessToken": "refreshed-token",
                        "ExpiresIn": 3600,
                        "IdToken": "refreshed-id",
                    }
                }
            return {
                "AuthenticationResult": {
                    "AccessToken": "srp-token",
                    "ExpiresIn": 3600,
                    "IdToken": "srp-id",
                    "RefreshToken": "rt-fresh",
                }
            }

        api._run_blocking = fake_run_blocking

        statuses = iter([401, 401, 200])
        session = _FakeSession(lambda m, u, h: _FakeResponse(next(statuses)))
        api._session = session

        result = asyncio.run(api._request("get", "https://api.phyn.com/test"))

        assert result == {"ok": True}
        assert auth_calls == ["_refresh_token_auth", "_authenticate"]
        assert api._refresh_token == "rt-fresh"
        assert session.calls[2]["headers"]["Authorization"] == "srp-token"

    @pytest.mark.parametrize("status", [401, 403])
    def test_persistent_401_or_403_after_valid_srp_raises_request_error(
        self, status, monkeypatch, caplog
    ):
        """If Cognito SRP succeeds yet the endpoint still returns 401/403,
        credentials are valid and the failure must surface as transient RequestError."""
        monkeypatch.setattr(api_module, "AUTH_RETRY_DELAY", 0.0)
        api = _make_api(refresh_token="rt-existing")
        api._token = "initial-token"
        api._token_expiration = datetime.now() + timedelta(seconds=3600)

        auth_calls: list[str] = []

        async def fake_run_blocking(fn):
            auth_calls.append(fn.__name__)
            token = f"token-{len(auth_calls)}"
            return {
                "AuthenticationResult": {
                    "AccessToken": token,
                    "ExpiresIn": 3600,
                    "IdToken": f"id-{len(auth_calls)}",
                    **({"RefreshToken": "rt-new"} if fn == api._authenticate else {}),
                }
            }

        api._run_blocking = fake_run_blocking
        session = _FakeSession(lambda m, u, h: _FakeResponse(status))
        api._session = session

        with caplog.at_level("WARNING", logger="aiophyn.api"):
            with pytest.raises(RequestError, match=str(status)):
                asyncio.run(api._request("get", "https://api.phyn.com/devices/1/state"))

        assert auth_calls == ["_refresh_token_auth", "_authenticate"]
        assert len(session.calls) == 3
        assert any(str(status) in rec.message for rec in caplog.records)

    def test_401_when_srp_rejects_credentials_raises_authentication_error(self, monkeypatch):
        """If credentials truly changed, the SRP fallback raises AuthenticationError."""
        monkeypatch.setattr(api_module, "AUTH_RETRY_DELAY", 0.0)
        api = _make_api(refresh_token="rt-existing")
        api._token = "old-token"
        api._token_expiration = datetime.now() + timedelta(seconds=3600)

        bad_creds = BotocoreClientError(
            {"Error": {"Code": "NotAuthorizedException", "Message": "Incorrect password"}},
            "InitiateAuth",
        )

        async def fake_run_blocking(fn):
            if fn == api._refresh_token_auth:
                return {
                    "AuthenticationResult": {
                        "AccessToken": "refreshed-token",
                        "ExpiresIn": 3600,
                        "IdToken": "refreshed-id",
                    }
                }
            raise bad_creds

        api._run_blocking = fake_run_blocking
        session = _FakeSession(lambda m, u, h: _FakeResponse(401))
        api._session = session

        with pytest.raises(AuthenticationError):
            asyncio.run(api._request("get", "https://api.phyn.com/test"))

    def test_no_redundant_second_srp_when_no_refresh_token(self, monkeypatch):
        """When no refresh token exists, the first retry already uses SRP."""
        monkeypatch.setattr(api_module, "AUTH_RETRY_DELAY", 0.0)
        api = _make_api(refresh_token=None)
        api._token = "old-token"
        api._token_expiration = datetime.now() + timedelta(seconds=3600)

        auth_calls: list[str] = []

        async def fake_run_blocking(fn):
            auth_calls.append(fn.__name__)
            return _auth_result(include_refresh=True)

        api._run_blocking = fake_run_blocking
        session = _FakeSession(lambda m, u, h: _FakeResponse(403))
        api._session = session

        with pytest.raises(RequestError):
            asyncio.run(api._request("get", "https://api.phyn.com/test"))

        assert auth_calls == ["_authenticate"]
        assert len(session.calls) == 2

    def test_proactive_refresh_within_leeway(self, monkeypatch):
        """A token within TOKEN_REFRESH_LEEWAY of expiry refreshes proactively."""
        monkeypatch.setattr(api_module, "TOKEN_REFRESH_LEEWAY", 120.0)
        api = _make_api(refresh_token="rt-existing")
        api._token = "expiring-soon"
        api._token_expiration = datetime.now() + timedelta(seconds=60)

        auth_calls: list[str] = []

        async def fake_run_blocking(fn):
            auth_calls.append(fn.__name__)
            return _auth_result(include_refresh=False)

        api._run_blocking = fake_run_blocking
        session = _FakeSession(lambda m, u, h: _FakeResponse(200))
        api._session = session

        asyncio.run(api._request("get", "https://api.phyn.com/test"))

        assert auth_calls == ["_refresh_token_auth"]
        assert session.calls[0]["headers"]["Authorization"] == "new-access-token"

    def test_concurrent_expired_requests_serialize_refresh_and_never_omit_auth_header(self):
        """Concurrent _request() calls on an expired token must run only one
        Cognito refresh and never send a request without Authorization."""
        api = _make_api(refresh_token="rt-existing")
        api._token = "old-token"
        api._token_expiration = datetime.now() - timedelta(seconds=1)

        auth_calls = 0

        async def fake_run_blocking(fn):
            nonlocal auth_calls
            auth_calls += 1
            await asyncio.sleep(0.05)
            return _auth_result(include_refresh=False)

        api._run_blocking = fake_run_blocking
        session = _FakeSession(lambda m, u, h: _FakeResponse(200))
        api._session = session

        async def run_concurrent():
            return await asyncio.gather(
                api._request("get", "https://api.phyn.com/a"),
                api._request("get", "https://api.phyn.com/b"),
                api._request("get", "https://api.phyn.com/c"),
            )

        results = asyncio.run(run_concurrent())

        assert len(results) == 3
        assert auth_calls == 1
        assert all(
            call["headers"].get("Authorization") == "new-access-token"
            for call in session.calls
        )

    def test_concurrent_401_requests_deduplicate_reauth(self, monkeypatch):
        """Two concurrent requests hitting 401 with the same stale token should
        trigger only a single Cognito refresh."""
        monkeypatch.setattr(api_module, "AUTH_RETRY_DELAY", 0.0)
        api = _make_api(refresh_token="rt-existing")
        api._token = "stale-token"
        api._token_expiration = datetime.now() + timedelta(seconds=3600)

        auth_calls = 0

        async def fake_run_blocking(fn):
            nonlocal auth_calls
            auth_calls += 1
            await asyncio.sleep(0.05)
            return _auth_result(include_refresh=False)

        api._run_blocking = fake_run_blocking

        def handler(method, url, headers):
            if headers.get("Authorization") == "stale-token":
                return _FakeResponse(401)
            return _FakeResponse(200)

        session = _FakeSession(handler)
        api._session = session

        async def run_concurrent():
            return await asyncio.gather(
                api._request("get", "https://api.phyn.com/a"),
                api._request("get", "https://api.phyn.com/b"),
            )

        results = asyncio.run(run_concurrent())

        assert results == [{"ok": True}, {"ok": True}]
        assert auth_calls == 1
