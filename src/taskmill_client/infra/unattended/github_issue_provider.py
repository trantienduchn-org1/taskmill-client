import json
import os
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from taskmill_client.core.domain.unattended import (
    ExternalIssue,
    format_github_source_ref,
    parse_github_source_ref,
    parse_iso_timestamp,
)
from taskmill_client.core.port.unattended import IssueProvider

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]

QUEUE_LABEL: str = "unattended-run"
RUNNING_LABEL: str = "unattended-running"
PARKED_LABEL: str = "unattended-parked"
COMMENT_PREFIX: str = "[Taskmill Unattended]"
DEFAULT_LIST_LIMIT: int = 100


class GitHubIssueProvider(IssueProvider):
    """GitHub Issues adapter backed by the local `gh` CLI (ADR 0044)."""

    def __init__(
        self,
        repos: Sequence[str],
        *,
        gh_binary: str = "gh",
        gh_token: str | None = None,
        run_cmd: SubprocessRunner | None = None,
    ) -> None:
        self._repos: tuple[str, ...] = tuple(r.strip() for r in repos if r.strip())
        self._gh_binary = gh_binary
        self._gh_token = gh_token
        self._run_cmd: SubprocessRunner = run_cmd if run_cmd is not None else subprocess.run

    def list_queued(self) -> list[ExternalIssue]:
        """List open issues with `unattended-run`, excluding PRs and `unattended-running`, FIFO."""
        issues: list[ExternalIssue] = []
        running_lower: str = RUNNING_LABEL.lower()

        for repo in self._repos:
            raw_output: str = self._run_gh(
                [
                    "issue",
                    "list",
                    "--repo",
                    repo,
                    "--state",
                    "open",
                    "--label",
                    QUEUE_LABEL,
                    "--limit",
                    str(DEFAULT_LIST_LIMIT),
                    "--json",
                    "number,title,url,createdAt,labels",
                ]
            )
            items: Any = json.loads(raw_output) if raw_output.strip() else []
            if not isinstance(items, list):
                raise RuntimeError(f"gh issue list returned unexpected JSON for {repo}")

            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("pullRequest") is not None:
                    continue
                url: str = str(item.get("url", ""))
                if "/pull/" in url:
                    continue
                if self._has_label(item.get("labels"), running_lower):
                    continue
                number = item.get("number")
                if not isinstance(number, int) or isinstance(number, bool):
                    continue
                issues.append(
                    ExternalIssue(
                        source_ref=format_github_source_ref(repo, number),
                        title=str(item.get("title", "")),
                        source_url=url,
                        created_at=str(item.get("createdAt", "")),
                    )
                )

        issues.sort(key=lambda issue: (parse_iso_timestamp(issue.created_at), issue.source_ref))
        return issues

    def dequeue(self, source_ref: str) -> None:
        repo, number = parse_github_source_ref(source_ref)
        self._run_gh(
            [
                "issue",
                "edit",
                str(number),
                "--repo",
                repo,
                "--remove-label",
                QUEUE_LABEL,
            ]
        )

    def mark_running(self, source_ref: str) -> None:
        repo, number = parse_github_source_ref(source_ref)
        self._run_gh(
            [
                "issue",
                "edit",
                str(number),
                "--repo",
                repo,
                "--add-label",
                RUNNING_LABEL,
            ]
        )
        self._run_gh_best_effort(
            [
                "issue",
                "edit",
                str(number),
                "--repo",
                repo,
                "--remove-label",
                PARKED_LABEL,
            ]
        )

    def mark_needs_owner(self, source_ref: str, summary: str) -> None:
        repo, number = parse_github_source_ref(source_ref)
        self._run_gh_best_effort(
            [
                "issue",
                "edit",
                str(number),
                "--repo",
                repo,
                "--remove-label",
                RUNNING_LABEL,
            ]
        )
        self._run_gh(
            [
                "issue",
                "edit",
                str(number),
                "--repo",
                repo,
                "--add-label",
                PARKED_LABEL,
            ]
        )
        body: str = self._format_comment(summary)
        self._run_gh(
            [
                "issue",
                "comment",
                str(number),
                "--repo",
                repo,
                "--body",
                body,
            ]
        )

    @staticmethod
    def _format_comment(summary: str) -> str:
        text: str = summary.strip()
        if not text.startswith(COMMENT_PREFIX):
            return f"{COMMENT_PREFIX} {text}"
        return text

    @staticmethod
    def _has_label(labels: Any, target_lower: str) -> bool:
        if not isinstance(labels, list):
            return False
        for label in labels:
            if isinstance(label, dict):
                name = label.get("name")
                if isinstance(name, str) and name.lower() == target_lower:
                    return True
            elif isinstance(label, str) and label.lower() == target_lower:
                return True
        return False

    def _gh_env(self) -> dict[str, str] | None:
        if self._gh_token is None:
            return None
        return {**os.environ, "GH_TOKEN": self._gh_token}

    def _run_gh(self, args: list[str]) -> str:
        env = self._gh_env()
        kwargs: dict[str, Any] = {"capture_output": True, "text": True, "check": False}
        if env is not None:
            kwargs["env"] = env
        result: subprocess.CompletedProcess[str] = self._run_cmd(
            [self._gh_binary, *args],
            **kwargs,
        )
        if result.returncode != 0:
            stderr: str = (result.stderr or "").strip()
            raise RuntimeError(
                f"gh {' '.join(args[:3])} failed (exit {result.returncode}): {stderr}"
            )
        return result.stdout

    def _run_gh_best_effort(self, args: list[str]) -> None:
        env = self._gh_env()
        kwargs: dict[str, Any] = {"capture_output": True, "text": True, "check": False}
        if env is not None:
            kwargs["env"] = env
        self._run_cmd(
            [self._gh_binary, *args],
            **kwargs,
        )
