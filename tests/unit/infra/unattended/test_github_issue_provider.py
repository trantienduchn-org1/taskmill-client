import json
import subprocess

import pytest

from taskmill_client.infra.unattended.github_issue_provider import GitHubIssueProvider


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_list_queued_filters_prs_and_running_keeps_needs_owner_and_sorts_fifo() -> None:
    calls: list[list[str]] = []

    repo_a_payload = [
        {
            "number": 20,
            "title": "Newer issue in A",
            "url": "https://github.com/acme/alpha/issues/20",
            "createdAt": "2026-11-28T11:00:00Z",
            "labels": [{"name": "unattended-run"}, {"name": "unattended-parked"}],
        },
        {
            "number": 21,
            "title": "Already running",
            "url": "https://github.com/acme/alpha/issues/21",
            "createdAt": "2026-11-28T09:00:00Z",
            "labels": [{"name": "unattended-run"}, {"name": "Unattended-Running"}],
        },
        {
            "number": 22,
            "title": "A PR",
            "url": "https://github.com/acme/alpha/pull/22",
            "createdAt": "2026-11-28T08:00:00Z",
            "labels": [{"name": "unattended-run"}],
        },
    ]
    repo_b_payload = [
        {
            "number": 5,
            "title": "Oldest issue in B",
            "url": "https://github.com/acme/beta/issues/5",
            "createdAt": "2026-11-28T10:00:00Z",
            "labels": [{"name": "unattended-run"}],
        },
    ]

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "acme/Alpha" in cmd:
            return _completed(stdout=json.dumps(repo_a_payload))
        return _completed(stdout=json.dumps(repo_b_payload))

    provider = GitHubIssueProvider(["acme/Alpha", "acme/Beta"], run_cmd=fake_run)
    issues = provider.list_queued()

    assert len(calls) == 2
    assert [i.source_ref for i in issues] == ["github:acme/beta#5", "github:acme/alpha#20"]
    assert issues[0].title == "Oldest issue in B"
    assert issues[1].title == "Newer issue in A"


def test_dequeue_removes_queue_label() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed()

    provider = GitHubIssueProvider(["acme/widget"], run_cmd=fake_run)
    provider.dequeue("github:acme/widget#15")

    assert calls == [
        ["gh", "issue", "edit", "15", "--repo", "acme/widget", "--remove-label", "unattended-run"]
    ]


def test_mark_running_adds_running_and_best_effort_removes_needs_owner() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "--remove-label" in cmd:
            return _completed(returncode=1, stderr="label not present")
        return _completed()

    provider = GitHubIssueProvider(["acme/widget"], run_cmd=fake_run)
    provider.mark_running("github:acme/widget#15")

    assert calls == [
        [
            "gh",
            "issue",
            "edit",
            "15",
            "--repo",
            "acme/widget",
            "--add-label",
            "unattended-running",
        ],
        [
            "gh",
            "issue",
            "edit",
            "15",
            "--repo",
            "acme/widget",
            "--remove-label",
            "unattended-parked",
        ],
    ]


def test_mark_needs_owner_swaps_labels_and_posts_prefixed_comment() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed()

    provider = GitHubIssueProvider(["acme/widget"], run_cmd=fake_run)
    provider.mark_needs_owner("github:acme/widget#15", "Run crashed after 120m")

    assert calls == [
        [
            "gh",
            "issue",
            "edit",
            "15",
            "--repo",
            "acme/widget",
            "--remove-label",
            "unattended-running",
        ],
        [
            "gh",
            "issue",
            "edit",
            "15",
            "--repo",
            "acme/widget",
            "--add-label",
            "unattended-parked",
        ],
        [
            "gh",
            "issue",
            "comment",
            "15",
            "--repo",
            "acme/widget",
            "--body",
            "[Taskmill Unattended] Run crashed after 120m",
        ],
    ]


def test_gh_failure_raises_runtime_error() -> None:
    def fake_run(_cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return _completed(returncode=1, stderr="not authenticated")

    provider = GitHubIssueProvider(["acme/widget"], run_cmd=fake_run)
    with pytest.raises(RuntimeError, match="not authenticated"):
        provider.dequeue("github:acme/widget#15")
