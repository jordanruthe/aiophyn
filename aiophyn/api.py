"""Define a base client for interacting with Phyn."""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

import boto3
from aiohttp import ClientSession, ClientTimeout
from aiohttp.client_exceptions import ClientError, ClientResponseError
from botocore.exceptions import BotoCoreError, ClientError as BotocoreClientError
from pycognito.aws_srp import AWSSRP

from .alert import Alert
from .mqtt import MQTTClient
from .device import Device
from .errors import AuthenticationError, RequestError
from .home import Home


_LOGGER = logging.getLogger(__name__)

# Upper bound on a single blocking Cognito call (refresh or SRP login).
AUTH_TIMEOUT: float = 30.0

# Refresh tokens this many seconds before nominal expiry to avoid clock-skew
# or in-flight expiration 401s.
TOKEN_REFRESH_LEEWAY: float = 120.0

# Delay before retrying an HTTP 401/403 after re-authenticating.
AUTH_RETRY_DELAY: float = 1.0

# Cognito ClientError codes that indicate invalid or unusable credentials
# (as opposed to transient throttling or service errors such as
# TooManyRequestsException or InternalErrorException).
_COGNITO_AUTH_ERROR_CODES = frozenset(
    {
        "NotAuthorizedException",
        "UserNotFoundException",
        "PasswordResetRequiredException",
        "UserNotConfirmedException",
    }
)


def _botocore_error_code(err: BotocoreClientError) -> str:
    """Extract the AWS error code from a botocore ClientError."""
    return err.response.get("Error", {}).get("Code", "")

DEFAULT_HEADER_CONTENT_TYPE: str = "application/json"
DEFAULT_HEADER_USER_AGENT: str = "phyn/18 CFNetwork/1331.0.7 Darwin/21.4.0"
DEFAULT_HEADER_CONNECTION: str = "keep-alive"
DEFAULT_HEADER_API_KEY: str = "E7nfOgW6VI64fYpifiZSr6Me5w1Upe155zbu4lq8"
DEFAULT_HEADER_ACCEPT: str = "application/json"
DEFAULT_HEADER_ACCEPT_ENCODING: str = "gzip, deflate, br"

COGNITO_REGION: str = "us-east-1"
COGNITO_POOL_ID: str = "us-east-1_UAv6IUsyh"
COGNITO_CLIENT_ID: str = "5q2m8ti0urmepg4lup8q0ptldq"

DEFAULT_TIMEOUT: int = 10


class API:
    """Define the API object."""

    def __init__(
        self, username: str, password: str, *, phyn_brand: str = "phyn", session: Optional[ClientSession] = None,
        client_id: Optional[str] = None, verify_ssl: bool = True, proxy: Optional[str] = None,
        proxy_port: Optional[int] = None
    ) -> None:
        """Initialize."""
        self._username: str = username
        self._password: str = password
        self._cognito: dict[str] = {
            "app_client_id": COGNITO_CLIENT_ID,
            "pool_id": COGNITO_POOL_ID,
            "region": COGNITO_REGION,
        }

        self._session: ClientSession = session
        self._iot_id = None
        self._iot_credentials = None
        self.mqtt = None
        self._id_token = None
        self._refresh_token = None

        self.verify_ssl = verify_ssl
        self.proxy = proxy
        self.proxy_port = proxy_port
        self.proxy_url: Optional[str] = None
        if self.proxy is not None and self.proxy_port is not None:
            self.proxy_url = f"https://{proxy}:{proxy_port}"

        self._token: Optional[str] = None
        self._token_expiration: Optional[datetime] = None
        self._auth_lock: Optional[asyncio.Lock] = None

        self.alert: Alert = Alert(self._request)
        self.home: Home = Home(self._request)
        self.device: Device = Device(self._request)
        self.mqtt = MQTTClient(self, client_id=client_id, verify_ssl=verify_ssl, proxy=proxy, proxy_port=proxy_port)

    @property
    def username(self) -> Optional[str]:
        """Get the API username"""
        return self._username

    def _get_auth_lock(self) -> asyncio.Lock:
        """Return the lock serializing token refreshes, creating it lazily."""
        lock = getattr(self, "_auth_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._auth_lock = lock
        return lock

    def _token_is_expired(self) -> bool:
        """Return True if the access token has expired or is within refresh leeway."""
        return bool(
            self._token_expiration
            and datetime.now()
            >= self._token_expiration - timedelta(seconds=TOKEN_REFRESH_LEEWAY)
        )

    def _current_token(self, token_type: str) -> Optional[str]:
        """Return the current token string for *token_type*."""
        if token_type == "access":
            return self._token
        if token_type == "id":
            return self._id_token
        return None

    async def _async_refresh_if_expired(self) -> None:
        """Refresh the token if expired, serialized across concurrent callers."""
        async with self._get_auth_lock():
            if self._token_is_expired():
                _LOGGER.info("Requesting new access token to replace expired one")
                await self._async_authenticate_unlocked()

    async def _async_reauthenticate_after_unauthorized(
        self,
        failed_token: Optional[str],
        token_type: str,
        *,
        allow_refresh: bool,
    ) -> str:
        """Re-authenticate after a 401/403 unless another task already rotated the token.

        Returns ``"reused"`` when a concurrent task already replaced *failed_token*,
        ``"refresh"`` when REFRESH_TOKEN_AUTH succeeded, or ``"srp"`` when full SRP
        authentication succeeded.
        """
        async with self._get_auth_lock():
            current = self._current_token(token_type)
            if failed_token is not None and current != failed_token:
                return "reused"
            return await self._async_authenticate_unlocked(allow_refresh=allow_refresh)

    async def _request(
        self,
        method: str,
        url: str,
        token_type: str = "access",
        _auth_retry: bool = True,
        **kwargs,
    ) -> dict:
        """Make a request against the API.

        :param method: GET or POST request
        :type method: str
        :param url: API URL
        :type url: str
        :param token_type: ID or Access token, defaults to "access"
        :type token_type: str, optional
        :raises RequestError: Error if issue accessing URL
        :raises AuthenticationError: Error if Cognito rejects credentials
        :return: JSON response
        :rtype: dict
        """
        if self._token_is_expired():
            await self._async_refresh_if_expired()

        base_headers = dict(kwargs.get("headers") or {})
        base_headers.update(
            {
                "Content-Type": DEFAULT_HEADER_CONTENT_TYPE,
                "User-Agent": DEFAULT_HEADER_USER_AGENT,
                "Connection": DEFAULT_HEADER_CONNECTION,
                "x-api-key": DEFAULT_HEADER_API_KEY,
                "Accept": DEFAULT_HEADER_ACCEPT,
                "Accept-Encoding": DEFAULT_HEADER_ACCEPT_ENCODING,
            }
        )

        request_kwargs = dict(kwargs)
        if self.proxy_url is not None:
            request_kwargs["proxy"] = self.proxy_url

        if not self.verify_ssl:
            request_kwargs["ssl"] = False

        use_running_session = self._session and not self._session.closed

        if use_running_session:
            session = self._session
        else:
            session = ClientSession(timeout=ClientTimeout(total=DEFAULT_TIMEOUT))

        # Auth recovery stages for HTTP 401/403:
        #   1. Refresh token (or reuse a token freshly rotated by a peer task).
        #   2. Full SRP login (allow_refresh=False) to verify stored credentials
        #      and establish a brand-new Cognito session.
        # If Cognito rejects the credentials during either stage, AuthenticationError
        # propagates. If fresh SRP succeeds yet the endpoint still returns 401/403,
        # the credentials are valid and the failure is a transient API/gateway error.
        tried_refresh = False
        tried_srp = False

        try:
            while True:
                headers = dict(base_headers)
                used_token = self._current_token(token_type)
                if used_token:
                    headers["Authorization"] = used_token
                request_kwargs["headers"] = headers

                try:
                    async with session.request(method, url, **request_kwargs) as resp:
                        resp.raise_for_status()
                        data: dict = await resp.json(content_type=None)
                        return data
                except ClientResponseError as err:
                    if err.status in (401, 403) and _auth_retry:
                        if not tried_refresh:
                            tried_refresh = True
                            _LOGGER.info(
                                "Got HTTP %s requesting %s; re-authenticating and retrying",
                                err.status,
                                url,
                            )
                            if err.status == 403 and AUTH_RETRY_DELAY > 0:
                                await asyncio.sleep(AUTH_RETRY_DELAY)
                            outcome = await self._async_reauthenticate_after_unauthorized(
                                used_token, token_type, allow_refresh=True
                            )
                            if outcome == "srp":
                                tried_srp = True
                            continue

                        if not tried_srp:
                            tried_srp = True
                            _LOGGER.warning(
                                "Got HTTP %s requesting %s after token refresh; "
                                "retrying with fresh SRP login",
                                err.status,
                                url,
                            )
                            if AUTH_RETRY_DELAY > 0:
                                await asyncio.sleep(AUTH_RETRY_DELAY)
                            await self._async_reauthenticate_after_unauthorized(
                                used_token, token_type, allow_refresh=False
                            )
                            continue

                    if err.status in (401, 403):
                        error_type = (err.headers or {}).get("x-amzn-ErrorType", "unknown")
                        if _auth_retry:
                            _LOGGER.warning(
                                "HTTP %s (%s) requesting %s persisted after re-authentication; "
                                "treating as transient RequestError",
                                err.status,
                                error_type,
                                url,
                            )
                            raise RequestError(
                                f"HTTP {err.status} ({error_type}) requesting {url} after re-authentication"
                            ) from err
                        raise RequestError(
                            f"HTTP {err.status} ({error_type}) requesting {url}"
                        ) from err
                    raise RequestError(
                        f"There was an error while requesting {url}"
                    ) from err
                except ClientError as err:
                    raise RequestError(
                        f"There was an error while requesting {url}"
                    ) from err
        finally:
            if not use_running_session:
                await session.close()

    async def _run_blocking(self, fn):
        """Run a blocking Cognito call on the loop's default executor, bounded.

        Previously each call spun up its own ThreadPoolExecutor and awaited
        it with no timeout. If the worker never completed (issue #4) the
        awaiting coroutine hung forever and the caller's config entry was
        stuck with no error. The wait is now bounded and a timeout surfaces
        as RequestError so callers treat it as transient and retry.
        """
        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(None, fn), timeout=AUTH_TIMEOUT
            )
        except asyncio.TimeoutError as err:
            raise RequestError(
                f"Timed out after {AUTH_TIMEOUT}s waiting for the Phyn authentication service"
            ) from err

    def _apply_auth_result(self, auth_response: dict) -> None:
        """Apply an AuthenticationResult dict to the instance token state."""
        res = auth_response["AuthenticationResult"]
        self._token = res["AccessToken"]
        self._token_expiration = datetime.now() + timedelta(seconds=res["ExpiresIn"])
        self._id_token = res["IdToken"]
        # REFRESH_TOKEN_AUTH does not return a new RefreshToken; keep the existing one.
        if "RefreshToken" in res:
            self._refresh_token = res["RefreshToken"]

    async def async_authenticate(self, *, allow_refresh: bool = True) -> None:
        """Authenticate the user and set the access token with its expiration.

        Prefers the Cognito REFRESH_TOKEN_AUTH flow when a refresh token is available,
        falling back to the full SRP login if the refresh token is expired or missing.
        """
        async with self._get_auth_lock():
            await self._async_authenticate_unlocked(allow_refresh=allow_refresh)

    async def _async_authenticate_unlocked(self, *, allow_refresh: bool = True) -> str:
        """Run Cognito authentication while the caller holds ``_auth_lock``.

        Returns ``"refresh"`` when REFRESH_TOKEN_AUTH succeeded, or ``"srp"``
        when full SRP authentication succeeded.
        """
        if allow_refresh and self._refresh_token:
            try:
                _LOGGER.info("Refreshing access token via refresh token")
                self._apply_auth_result(await self._run_blocking(self._refresh_token_auth))
                return "refresh"
            except BotocoreClientError as err:
                code = _botocore_error_code(err)
                if code in _COGNITO_AUTH_ERROR_CODES:
                    _LOGGER.warning(
                        "Refresh-token auth failed (%s); falling back to SRP login",
                        code,
                    )
                    self._refresh_token = None
                else:
                    # Transient Cognito service error (e.g. TooManyRequestsException,
                    # InternalErrorException): keep the refresh token and let the
                    # caller retry later rather than immediately hitting SRP.
                    _LOGGER.warning(
                        "Transient Cognito error during token refresh (%s)",
                        code or err,
                    )
                    raise RequestError(
                        f"Transient Cognito error during token refresh: {code or err}"
                    ) from err
            except BotoCoreError as err:
                # Transport failure rather than a token problem: Cognito was
                # never reached, so falling through to the full SRP login
                # would only fail the same way. Keep the refresh token.
                raise RequestError(
                    "Could not reach the Phyn authentication service"
                ) from err

        try:
            _LOGGER.info("Requesting token from AWS via SRP")
            self._apply_auth_result(await self._run_blocking(self._authenticate))
            return "srp"
        except BotocoreClientError as err:
            code = _botocore_error_code(err)
            if code in _COGNITO_AUTH_ERROR_CODES:
                raise AuthenticationError(
                    f"Unable to authenticate with Phyn ({code})"
                ) from err
            _LOGGER.warning(
                "Transient Cognito error during SRP authentication (%s)",
                code or err,
            )
            raise RequestError(
                f"Transient Cognito error during authentication: {code or err}"
            ) from err
        except BotoCoreError as err:
            # botocore splits its exceptions into two unrelated hierarchies:
            # ClientError means the service answered with an error, BotoCoreError
            # means it was never reached (DNS failure, refused connection,
            # timeout). Surface transport failures as RequestError so callers
            # can distinguish them from genuine credential rejections.
            raise RequestError(
                "Could not reach the Phyn authentication service"
            ) from err

    def _refresh_token_auth(self) -> dict:
        """Use a Cognito refresh token to obtain a new access token (synchronous)."""
        client = boto3.client("cognito-idp", region_name=self._cognito['region'])
        return client.initiate_auth(
            ClientId=self._cognito['app_client_id'],
            AuthFlow="REFRESH_TOKEN_AUTH",
            AuthParameters={"REFRESH_TOKEN": self._refresh_token},
        )

    def _authenticate(self) -> dict:
        """Full SRP authentication (synchronous, runs in a thread pool executor)."""
        client = boto3.client("cognito-idp", region_name=self._cognito['region'])
        aws = AWSSRP(
            username=self._username,
            password=self._password,
            pool_id=self._cognito['pool_id'],
            client_id=self._cognito['app_client_id'],
            client=client,
        )
        return aws.authenticate_user()


async def async_get_api(
    username: str, password: str, *, phyn_brand: str = "phyn", session: Optional[ClientSession] = None,
    client_id: Optional[str] = None, verify_ssl: bool = True, proxy: Optional[str] = None,
    proxy_port: Optional[int] = None
) -> API:
    """Instantiate an authenticated API object.

    :param session: An ``aiohttp`` ``ClientSession``
    :type session: ``aiohttp.client.ClientSession``
    :param email: A Phyn email address
    :type email: ``str``
    :param password: A Phyn password
    :type password: ``str``
    :param phyn_brand: Deprecated; accepted for backward compatibility but ignored.
    :type phyn_brand: ``str``
    :param client_id: A MQTT client id name
    :type client_id: ``str``
    :param verify_ssl: Should SSL certificates be verified
    :type verify_ssl: ``bool``
    :param proxy: HTTP proxy hostname/IP
    :type proxy: ``str``
    :param proxy_port: Port for HTTP proxy
    :type proxy_port: ``int``
    :rtype: :meth:`aiophyn.api.API`
    """
    api = API(username, password, phyn_brand=phyn_brand, session=session, client_id=client_id,
              verify_ssl=verify_ssl, proxy=proxy, proxy_port=proxy_port)
    await api.async_authenticate()
    return api
