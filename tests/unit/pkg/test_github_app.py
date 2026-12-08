import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from github import Auth, Github

from taskmill_client.pkg import github_app
from taskmill_client.pkg.github_app import GithubAppError, GithubAppTokens, GithubCredentials


@pytest.mark.asyncio
async def test_credentials_fetches_bot_id_with_installation_token_and_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: list[dict[str, Any]] = []
    closed: list[bool] = []
    queried_users: list[str] = []

    class FakeGithub:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.append(kwargs)

        def get_user(self, login: str) -> Any:
            queried_users.append(login)
            return SimpleNamespace(id=331321245)

        def close(self) -> None:
            closed.append(True)

    expires_at = time.time() + 3600.0
    monkeypatch.setattr(
        github_app,
        "mint_installation_token",
        lambda app_id, key_path: ("ghs_install_token", "dev-bot", expires_at),
    )
    monkeypatch.setattr(github_app, "Github", FakeGithub)

    tokens = GithubAppTokens()
    creds = await tokens.credentials(5001879, "/keys/dev.pem")

    assert creds == GithubCredentials(
        token="ghs_install_token",
        git_name="dev-bot[bot]",
        git_email="331321245+dev-bot[bot]@users.noreply.github.com",
        expires_at=expires_at,
    )
    assert len(captured_kwargs) == 1
    assert isinstance(captured_kwargs[0]["auth"], Auth.Token)
    assert captured_kwargs[0]["auth"].token == "ghs_install_token"
    assert captured_kwargs[0]["retry"] is None
    assert queried_users == ["dev-bot[bot]"]
    assert closed == [True]


@pytest.mark.asyncio
async def test_credentials_caches_bot_id_across_token_renewals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mint_calls = 0
    bot_id_calls = 0

    def fake_mint(app_id: int, key_path: str) -> tuple[str, str, float]:
        nonlocal mint_calls
        mint_calls += 1
        # First token is already within the renewal window so the second call re-mints.
        ttl = 60.0 if mint_calls == 1 else 3600.0
        return (f"ghs_tok_{mint_calls}", "dev-bot", time.time() + ttl)

    def fake_fetch_bot_id(token: str, bot: str) -> int:
        nonlocal bot_id_calls
        bot_id_calls += 1
        return 42

    monkeypatch.setattr(github_app, "mint_installation_token", fake_mint)
    monkeypatch.setattr(github_app, "_fetch_bot_id", fake_fetch_bot_id)

    tokens = GithubAppTokens()
    first = await tokens.credentials(101, "/keys/dev.pem")
    second = await tokens.credentials(101, "/keys/dev.pem")

    assert first.token == "ghs_tok_1"
    assert second.token == "ghs_tok_2"
    assert second.git_email == "42+dev-bot[bot]@users.noreply.github.com"
    assert mint_calls == 2
    assert bot_id_calls == 1


@pytest.mark.asyncio
async def test_credentials_locks_per_app_so_slow_mint_does_not_block_other_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_started = threading.Event()
    release_slow = threading.Event()
    mint_counts: dict[int, int] = {101: 0, 202: 0}

    def fake_mint(app_id: int, key_path: str) -> tuple[str, str, float]:
        mint_counts[app_id] += 1
        if app_id == 101:
            slow_started.set()
            assert release_slow.wait(timeout=5.0)
        return (f"ghs_{app_id}", f"app-{app_id}", time.time() + 3600.0)

    monkeypatch.setattr(github_app, "mint_installation_token", fake_mint)
    monkeypatch.setattr(github_app, "_fetch_bot_id", lambda token, bot: 7)

    tokens = GithubAppTokens()
    slow_a = asyncio.create_task(tokens.credentials(101, "/keys/a.pem"))
    slow_b = asyncio.create_task(tokens.credentials(101, "/keys/a.pem"))
    await asyncio.to_thread(slow_started.wait, 5.0)

    # A different app completes immediately without waiting for app 101's lock.
    other = await asyncio.wait_for(tokens.credentials(202, "/keys/b.pem"), timeout=2.0)
    assert other.token == "ghs_202"

    release_slow.set()
    res_a, res_b = await asyncio.gather(slow_a, slow_b)
    assert res_a == res_b
    assert res_a.token == "ghs_101"
    # Concurrent callers for the same app coalesce onto a single mint.
    assert mint_counts == {101: 1, 202: 1}


@pytest.mark.asyncio
async def test_credentials_closes_client_and_raises_github_app_error_on_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[bool] = []

    class FailingGithub:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def get_user(self, login: str) -> Any:
            raise RuntimeError("403 rate limit exceeded")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        github_app,
        "mint_installation_token",
        lambda app_id, key_path: ("ghs_tok", "dev-bot", time.time() + 3600.0),
    )
    monkeypatch.setattr(github_app, "Github", FailingGithub)

    tokens = GithubAppTokens()
    with pytest.raises(GithubAppError, match="403 rate limit exceeded"):
        await tokens.credentials(101, "/keys/dev.pem")
    assert closed == [True]


@pytest.mark.asyncio
async def test_credentials_fails_fast_against_real_pygithub_403_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_at = int(time.time()) + 3600
    body = json.dumps({"message": "API rate limit exceeded"}).encode("utf-8")
    requests_seen: list[str | None] = []

    class RateLimitHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests_seen.append(self.headers.get("Authorization"))
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Remaining", "0")
            self.send_header("X-RateLimit-Reset", str(reset_at))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), RateLimitHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        real_github = Github
        monkeypatch.setattr(
            github_app,
            "mint_installation_token",
            lambda app_id, key_path: ("ghs_install_tok", "dev-bot", time.time() + 3600.0),
        )
        monkeypatch.setattr(
            github_app,
            "Github",
            lambda **kwargs: real_github(base_url=f"http://127.0.0.1:{port}", **kwargs),
        )

        tokens = GithubAppTokens()
        started = time.monotonic()
        with pytest.raises(GithubAppError, match="RateLimitExceededException|rate limit"):
            await tokens.credentials(101, "/keys/dev.pem")
        elapsed = time.monotonic() - started

        assert elapsed < 2.0
        assert requests_seen == ["token ghs_install_tok"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
