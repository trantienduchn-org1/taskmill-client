from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import PROTOCOL_SKILL_NAME
from taskmill_client.core.domain.harness import (
    Agent,
    AgentQuery,
    AgentRunError,
    GithubApp,
    TurnFailure,
)
from taskmill_client.pkg.agent_tokens import AgentToken, AgentTokenError, AgentTokens
from taskmill_client.pkg.github_app import GithubAppTokens, GithubCredentials
from taskmill_client.pkg.skills import SKILL_FILE, SkillFolder


class AgentEnvironment:
    """What an agent has on a turn: the reference folders it may read and its GitHub access, both
    from the client's config. In impersonate mode (`impersonate_mode=True`), each role acts as its
    configured GitHub App (a token minted from the role's key, the App's git identity, and git
    configured to use that token only), and any role missing from `github_apps` fails fast with
    `TurnFailure.AUTH_ERROR`. In personal mode (`impersonate_mode=False`), agents use the host's
    `gh`. It also signs the agent in to the board's tools from the agent's key file."""

    def __init__(
        self,
        read_dirs: list[Path],
        github_apps: Mapping[str, GithubApp],
        tokens: GithubAppTokens,
        agent_tokens: AgentTokens,
        agent_keys_dir: Path,
        skills: SkillFolder,
        *,
        impersonate_mode: bool,
    ) -> None:
        self._skills = skills
        self._read_dirs = read_dirs
        self._github_apps = github_apps
        self._tokens = tokens
        self._agent_tokens = agent_tokens
        self._agent_keys_dir = agent_keys_dir
        self._impersonate_mode: bool = impersonate_mode

    @property
    def personal_mode(self) -> bool:
        """True when `vsc_impersonate_mode` is disabled: agents use the host's `gh`, and no
        GitHub App reviewer login exists to check an approval against."""
        return not self._impersonate_mode

    def _app_for_role(self, role: Role) -> GithubApp | None:
        if not self._impersonate_mode:
            return None
        app: GithubApp | None = self._github_apps.get(role.value)
        if app is None:
            raise AgentRunError(
                f"vsc_impersonate_mode is true, but role {role.value!r} has no configured"
                " GitHub App",
                TurnFailure.AUTH_ERROR,
            )
        return app

    async def board_token(self, agent: Agent) -> str:
        """The access token for the agent's board tools, from `<agent_keys_dir>/<username>.pem`.
        Raises AgentTokenError, naming that file, when the key is missing or the board refuses
        it."""
        username: str = agent.actor.username
        key_path: Path = (self._agent_keys_dir / f"{username}.pem").resolve()
        try:
            token: AgentToken = await self._agent_tokens.token(username, str(key_path))
        except AgentTokenError as error:
            raise AgentTokenError(
                f"{error}. Run `taskmill admin key rotate {username}` to create the key at"
                f" {key_path}"
            ) from error
        return token.token

    async def for_turn(self, agent: Agent) -> Agent:
        agent = replace(agent, read_dirs=list(self._read_dirs))
        app: GithubApp | None = self._app_for_role(agent.role)
        if app is None:
            return agent
        credentials: GithubCredentials = await self._tokens.credentials(app.app_id, app.key_path)
        env: dict[str, str] = {
            **agent.env,
            "GH_TOKEN": credentials.token,
            "GITHUB_TOKEN": credentials.token,
            "GIT_AUTHOR_NAME": credentials.git_name,
            "GIT_AUTHOR_EMAIL": credentials.git_email,
            "GIT_COMMITTER_NAME": credentials.git_name,
            "GIT_COMMITTER_EMAIL": credentials.git_email,
            # git over https asks gh for the token (from GH_TOKEN), and only gh: the empty value
            # first drops every helper from the machine's own config, such as a keychain that
            # holds a person's GitHub login. Set through the environment, so no config file
            # changes.
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
        }
        return replace(agent, env=env)

    def require_skills(self, username: str, query: AgentQuery) -> None:
        """The server stores skill names only; user skill folders live in `skill_path`, while
        the reserved `taskmill-protocol` skill is synced directly into the agent's sandbox."""
        opening: list[str] = query.opening_skills()
        if PROTOCOL_SKILL_NAME in opening:
            protocol_file: Path = (
                query.agent.cwd / ".agents" / "skills" / PROTOCOL_SKILL_NAME / SKILL_FILE
            )
            if not protocol_file.is_file():
                raise AgentRunError(
                    f"{username} can't load server-synced skill {PROTOCOL_SKILL_NAME!r}:"
                    f" missing at {protocol_file}",
                    TurnFailure.MISSING_SKILL,
                )
        user_skills: list[str] = [name for name in opening if name != PROTOCOL_SKILL_NAME]
        missing: list[str] = self._skills.missing(user_skills)
        if missing:
            raise AgentRunError(
                f"{username} can't load skills missing from this runner's skill path:"
                f" {', '.join(missing)}",
                TurnFailure.MISSING_SKILL,
            )

    async def env_for_role(self, role: Role) -> dict[str, str]:
        """GitHub token environment for `role` when `vsc_impersonate_mode` is enabled, or `{}`
        in personal mode (using the host's `gh` credentials). Raises `AgentRunError(AUTH_ERROR)`
        in impersonate mode if `role` has no configured GitHub App."""
        app: GithubApp | None = self._app_for_role(role)
        if app is None:
            return {}
        credentials: GithubCredentials = await self._tokens.credentials(app.app_id, app.key_path)
        return {
            "GH_TOKEN": credentials.token,
            "GITHUB_TOKEN": credentials.token,
        }

    async def logins(self, roles: list[Role]) -> list[str]:
        """The GitHub logins that review as these roles: each App's bare slug, which is how GitHub
        names a review's author. Raises `AgentRunError(AUTH_ERROR)` in impersonate mode if any
        role has no configured GitHub App."""
        logins: list[str] = []
        for role in roles:
            app: GithubApp | None = self._app_for_role(role)
            if app is not None:
                credentials: GithubCredentials = await self._tokens.credentials(
                    app.app_id, app.key_path
                )
                logins.append(credentials.git_name.removesuffix("[bot]"))
        return logins
