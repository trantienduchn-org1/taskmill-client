import asyncio
import contextlib
import logging
import webbrowser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from taskmill_client.pkg.client_protocol import (
    UPGRADE_REQUIRED,
    protocol_headers,
    upgrade_message,
)
from taskmill_client.pkg.server_url import is_loopback_host

logger = logging.getLogger(__name__)

_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}

DEVICE_PATH: str = "/api/auth/device"
TOKEN_PATH: str = "/api/auth/device/token"
# What RFC 8628 says a client adds to its polling interval each time the server says slow_down.
SLOW_DOWN_SECONDS: float = 5.0
REQUEST_TIMEOUT_SECONDS: float = 30.0


class DeviceLoginError(Exception):
    """The login could not finish: the board refused it, the code expired or it was unreachable.
    The message says what to do next."""


@dataclass(frozen=True)
class DeviceToken:
    token: str
    expires_at: str
    username: str


def _open_in_browser(url: str) -> None:
    webbrowser.open(url)


def _print_line(text: str) -> None:
    print(text, flush=True)


def _url_origin(raw: str) -> tuple[str, str, int] | None:
    # Reject backslashes, control/whitespace chars, and userinfo so Python urlparse and browser
    # WHATWG URL parsing cannot disagree on the host or scheme.
    if any(ch == "\\" or ord(ch) <= 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        return None
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if not host or scheme not in _DEFAULT_PORTS:
        return None
    effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
    return (scheme, host.lower(), effective_port)


def _is_safe_browser_url(url: object, base_url: httpx.URL) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    url_origin = _url_origin(url)
    base_origin = _url_origin(str(base_url))
    if url_origin is None or base_origin is None:
        return False
    scheme, host, _ = url_origin
    if scheme == "http" and not is_loopback_host(host):
        return False
    return url_origin == base_origin


@dataclass(frozen=True)
class DeviceLoginEffects:
    """What the login does to the outside world, so a test can replace each of them."""

    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    open_url: Callable[[str], None] = _open_in_browser
    say: Callable[[str], None] = _print_line


class DeviceLogin:
    """CLI login by browser approval (RFC 8628 style): ask the board for a code, show it, and poll
    until a person has approved it in the browser. The caller keeps the token."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        scope: str,
        effects: DeviceLoginEffects | None = None,
        *,
        open_browser: bool = False,
    ) -> None:
        self._http = http
        self._scope = scope
        self._effects = effects or DeviceLoginEffects()
        self._open_browser = open_browser

    async def run(self) -> DeviceToken:
        authorization: dict[str, Any] = await self._start()
        self._show(authorization)
        return await self._poll(authorization)

    async def _start(self) -> dict[str, Any]:
        response: httpx.Response = await self._post(DEVICE_PATH, {"scope": self._scope})
        if response.status_code != 200:
            raise DeviceLoginError(
                f"could not start the login ({response.status_code}): {response.text}"
            )
        authorization: dict[str, Any] = response.json()
        return authorization

    def _show(self, authorization: dict[str, Any]) -> None:
        verification_uri_complete = authorization["verification_uri_complete"]
        self._effects.say(f"Open {authorization['verification_uri']} and enter the code:")
        self._effects.say(f"    {authorization['user_code']}")
        self._effects.say(f"or open {verification_uri_complete}")
        self._effects.say("Waiting for approval in the browser...")
        if not self._open_browser:
            return
        if not _is_safe_browser_url(verification_uri_complete, self._http.base_url):
            logger.warning(
                "Refusing to open unsafe or mismatched device-login URL %r (expected origin %r)",
                verification_uri_complete,
                str(self._http.base_url),
            )
            self._effects.say(
                "Warning: skipped opening browser automatically because the URL scheme or origin "
                "is unsafe or does not match the configured server."
            )
            return
        # No browser on this machine is no failure: the person has the URL and the code.
        with contextlib.suppress(Exception):
            self._effects.open_url(verification_uri_complete)

    async def _poll(self, authorization: dict[str, Any]) -> DeviceToken:
        interval: float = float(authorization["interval"])
        waited: float = 0.0
        while waited < authorization["expires_in"]:
            await self._effects.sleep(interval)
            waited += interval
            response: httpx.Response = await self._post(
                TOKEN_PATH, {"device_code": authorization["device_code"]}
            )
            if response.status_code == 200:
                body: dict[str, Any] = response.json()
                return DeviceToken(body["token"], body["expires_at"], body["username"])
            if self._error_code(response) == "slow_down":
                interval += SLOW_DOWN_SECONDS
            elif self._error_code(response) != "authorization_pending":
                raise DeviceLoginError(self._refusal(response))
        raise DeviceLoginError("the code expired before it was approved; run the login again")

    async def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            response: httpx.Response = await self._http.post(
                path, json=body, headers=protocol_headers(), timeout=REQUEST_TIMEOUT_SECONDS
            )
        except httpx.HTTPError as error:
            raise DeviceLoginError(
                f"cannot reach the board at {self._http.base_url}: {error}"
            ) from error
        if response.status_code == UPGRADE_REQUIRED:
            raise DeviceLoginError(upgrade_message(response))
        return response

    @staticmethod
    def _error_code(response: httpx.Response) -> str:
        try:
            return str(response.json().get("error"))
        except (ValueError, AttributeError):
            return ""

    @staticmethod
    def _refusal(response: httpx.Response) -> str:
        if DeviceLogin._error_code(response) == "expired_token":
            return "the code expired before it was approved; run the login again"
        return f"the board refused the login ({response.status_code}): {response.text}"
