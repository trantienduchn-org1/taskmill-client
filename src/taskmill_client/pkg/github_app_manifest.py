import html
import json
import secrets
import time
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

GITHUB_API_URL = "https://api.github.com"
DEFAULT_APP_URL = "https://github.com/trantienduchn-org1/taskmill-client"
DEFAULT_CALLBACK_TIMEOUT_SECONDS = 300.0

SUPPORTED_APP_ROLES: tuple[str, ...] = (
    "dev",
    "reviewer",
    "qa",
    "squad_lead",
    "plan_critic",
    "front_agent",
)

ROLE_PERMISSIONS: Mapping[str, dict[str, str]] = {
    "dev": {
        "contents": "write",
        "pull_requests": "write",
        "workflows": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    },
    "reviewer": {
        "contents": "read",
        "pull_requests": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    },
    "qa": {
        "contents": "write",
        "pull_requests": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    },
    "squad_lead": {
        "contents": "write",
        "issues": "read",
        "pull_requests": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    },
    "plan_critic": {
        "contents": "read",
        "issues": "read",
        "pull_requests": "read",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    },
    "front_agent": {
        "contents": "write",
        "issues": "write",
        "pull_requests": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    },
}

_DONE_HTML: bytes = (
    b"<!doctype html><html><body>"
    b"<h2>GitHub App created!</h2>"
    b"<p>You can close this tab and return to your terminal.</p>"
    b"</body></html>"
)


class ManifestFlowError(Exception):
    """GitHub App Manifest Flow failed or timed out."""


@dataclass(frozen=True)
class ManifestConversionResult:
    app_id: int
    slug: str
    pem: str
    html_url: str


def build_manifest(role: str, redirect_url: str, app_name: str | None = None) -> dict[str, Any]:
    """Construct the minimal GitHub App manifest payload for a Taskmill role."""
    permissions = ROLE_PERMISSIONS.get(role)
    if permissions is None:
        supported = ", ".join(SUPPORTED_APP_ROLES)
        raise ManifestFlowError(f"unsupported role {role!r}; choose one of: {supported}")
    name = app_name or f"taskmill-{role.replace('_', '-')}-{secrets.token_hex(3)}"
    return {
        "name": name,
        "url": DEFAULT_APP_URL,
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(permissions),
        "default_events": [],
    }


def manifest_post_url(org: str | None = None) -> str:
    if org:
        return f"https://github.com/organizations/{org}/settings/apps/new"
    return "https://github.com/settings/apps/new"


def installation_url(slug: str) -> str:
    return f"https://github.com/apps/{slug}/installations/new"


def build_auto_submit_html(post_url: str, manifest: Mapping[str, Any], state: str) -> str:
    """HTML page that POSTs the manifest JSON to GitHub's App creation endpoint."""
    escaped_url = html.escape(post_url, quote=True)
    escaped_manifest = html.escape(json.dumps(manifest), quote=True)
    escaped_state = html.escape(state, quote=True)
    return (
        "<!doctype html><html><body>"
        "<p>Redirecting to GitHub to create your Taskmill App...</p>"
        f'<form id="manifest-form" method="post" action="{escaped_url}">'
        f'<input type="hidden" name="manifest" value="{escaped_manifest}">'
        f'<input type="hidden" name="state" value="{escaped_state}">'
        '<noscript><button type="submit">Continue to GitHub</button></noscript>'
        "</form>"
        "<script>document.getElementById('manifest-form').submit();</script>"
        "</body></html>"
    )


def exchange_manifest_code(
    code: str, client: httpx.Client | None = None
) -> ManifestConversionResult:
    """Exchange the temporary manifest `code` for the new GitHub App's ID, slug, and PEM."""
    url = f"{GITHUB_API_URL}/app-manifests/{code}/conversions"
    headers = {"Accept": "application/vnd.github+json"}
    if client is not None:
        resp = client.post(url, headers=headers)
    else:
        with httpx.Client(timeout=30.0) as owned:
            resp = owned.post(url, headers=headers)
    if resp.status_code not in (200, 201):
        raise ManifestFlowError(
            f"GitHub manifest conversion failed ({resp.status_code}): {resp.text}"
        )
    data = resp.json()
    return ManifestConversionResult(
        app_id=int(data["id"]),
        slug=str(data["slug"]),
        pem=str(data["pem"]),
        html_url=str(data.get("html_url", "")),
    )


class _CallbackServer(HTTPServer):
    """Single-use localhost HTTP server capturing the GitHub App manifest callback `code`."""

    def __init__(
        self,
        post_url: str,
        state: str,
        manifest: Mapping[str, Any],
    ) -> None:
        self.post_url = post_url
        self.state = state
        self.manifest = manifest
        self.code: str | None = None
        self.timed_out: bool = False
        super().__init__(("127.0.0.1", 0), _CallbackHandler)

    def handle_timeout(self) -> None:
        self.timed_out = True


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = build_auto_submit_html(
                self.server.post_url, self.server.manifest, self.server.state
            ).encode("utf-8")
            self._send_html(HTTPStatus.OK, body)
        elif parsed.path == "/callback":
            params = parse_qs(parsed.query)
            if params.get("state", [""])[0] != self.server.state:
                self._send_html(HTTPStatus.BAD_REQUEST, b"Invalid state")
                return
            cb_code = params.get("code", [""])[0]
            if not cb_code:
                self._send_html(HTTPStatus.BAD_REQUEST, b"Missing code")
                return
            self.server.code = cb_code
            self._send_html(HTTPStatus.OK, _DONE_HTML)
        else:
            self._send_html(HTTPStatus.NOT_FOUND, b"Not Found")

    def _send_html(self, status: HTTPStatus, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def run_manifest_flow(
    role: str,
    org: str | None = None,
    app_name: str | None = None,
    open_browser: bool = False,
    timeout_seconds: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
    say: Callable[[str], None] | None = None,
) -> ManifestConversionResult:
    """Run a local HTTP callback server, open GitHub's manifest creation form, and return the
    converted App credentials."""
    state = secrets.token_urlsafe(24)
    post_url = manifest_post_url(org)
    # Validate role before binding a local socket.
    build_manifest(role, "http://localhost/callback", app_name=app_name)

    with _CallbackServer(post_url, state, {}) as server:
        port = server.server_address[1]
        redirect_url = f"http://localhost:{port}/callback"
        server.manifest = build_manifest(role, redirect_url, app_name=app_name)
        start_url = f"http://localhost:{port}/"

        if say is not None:
            say(f"Open this URL in your browser to create the '{role}' GitHub App:\n  {start_url}")
        if open_browser:
            webbrowser.open(start_url)

        deadline = time.monotonic() + timeout_seconds
        while server.code is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ManifestFlowError("Timed out waiting for GitHub App manifest callback")
            server.timeout = remaining
            server.timed_out = False
            server.handle_request()
            if server.timed_out and server.code is None:
                raise ManifestFlowError("Timed out waiting for GitHub App manifest callback")
        code = server.code

    return exchange_manifest_code(code)
