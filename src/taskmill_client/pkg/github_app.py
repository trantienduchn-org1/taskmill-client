import asyncio
import time
from dataclasses import dataclass
from pathlib import Path

from github import Auth, Github, GithubIntegration

# A token is renewed when less than this is left of its hour.
RENEW_BEFORE_SECONDS: float = 300.0


class GithubAppError(Exception):
    """A GitHub App's token couldn't be minted."""


@dataclass(frozen=True)
class GithubCredentials:
    """What an agent acting as a GitHub App needs in its environment: a token that expires in
    an hour, and the bot's git identity (so commits show as the App, as `name[bot]`)."""

    token: str
    git_name: str
    git_email: str
    expires_at: float


def mint_installation_token(app_id: int, key_path: str | Path) -> tuple[str, str, float]:
    """Blocking: sign a JWT with `key_path`, find the App's first installation, and return
    `(token, app_slug, expires_at_timestamp)` without making an unauthenticated `get_user` call."""
    auth = Auth.AppAuth(app_id, Path(key_path).read_text(encoding="utf-8"))
    integration = GithubIntegration(auth=auth)
    try:
        installations = list(integration.get_installations())
        if not installations:
            raise GithubAppError(f"GitHub App {app_id} isn't installed anywhere")
        grant = integration.get_access_token(installations[0].id)
        slug: str = integration.get_app().slug
    finally:
        integration.close()
    return str(grant.token), slug, grant.expires_at.timestamp()


def _fetch_bot_id(token: str, bot: str) -> int:
    """Blocking: look up a GitHub App bot's numeric user ID using its installation token.

    `retry=None` disables PyGithub's default `GithubRetry`, which otherwise sleeps synchronously
    until `X-RateLimit-Reset` (up to an hour) on HTTP 403 instead of failing fast.
    """
    client = Github(auth=Auth.Token(token), retry=None)
    try:
        return int(client.get_user(bot).id)
    finally:
        client.close()


class GithubAppTokens:
    """Mints installation tokens for GitHub Apps from their private keys, and keeps each until
    it is close to expiring. The key is read from the path it is given, used to sign, and never
    stored or logged."""

    def __init__(self) -> None:
        self._cache: dict[tuple[int, str], GithubCredentials] = {}
        self._bot_ids: dict[int, int] = {}
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}

    async def credentials(self, app_id: int, key_path: str) -> GithubCredentials:
        key = (app_id, key_path)
        cached: GithubCredentials | None = self._cache.get(key)
        if cached is not None and cached.expires_at - time.time() > RENEW_BEFORE_SECONDS:
            return cached
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if cached is not None and cached.expires_at - time.time() > RENEW_BEFORE_SECONDS:
                return cached
            try:
                fresh, bot_id = await asyncio.to_thread(
                    self._mint, app_id, key_path, self._bot_ids.get(app_id)
                )
            except Exception as error:
                raise GithubAppError(
                    f"couldn't mint a token for GitHub App {app_id} from {key_path}:"
                    f" {type(error).__name__}: {error}"
                ) from error
            self._bot_ids[app_id] = bot_id
            self._cache[key] = fresh
            return fresh

    @staticmethod
    def _mint(
        app_id: int, key_path: str, cached_bot_id: int | None = None
    ) -> tuple[GithubCredentials, int]:
        """Blocking: signs a JWT with the key, finds the App's installation, asks for a token."""
        token, slug, expires_at = mint_installation_token(app_id, key_path)
        bot = f"{slug}[bot]"
        bot_id: int = cached_bot_id if cached_bot_id is not None else _fetch_bot_id(token, bot)
        return (
            GithubCredentials(
                token=token,
                git_name=bot,
                git_email=f"{bot_id}+{bot}@users.noreply.github.com",
                expires_at=expires_at,
            ),
            bot_id,
        )
