import logging
from pathlib import Path

from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PullRequestGateway,
    PullRequestRef,
    PullRequestSnapshot,
)

logger = logging.getLogger(__name__)

NO_COMMIT: str = "0" * 40


class ScriptedPullRequestGateway(PullRequestGateway):
    """Implements PullRequestGateway for QA with no GitHub behind it: every pull request is open,
    mergeable and green, and a merge only logs. It makes no call and reads no credential."""

    async def fetch_pr(
        self,
        pr: PullRequestRef,
        env: dict[str, str],
        cwd: Path,
        *,
        wait_mergeable: bool = False,
    ) -> PullRequestSnapshot:
        return PullRequestSnapshot(
            ref=pr,
            state="OPEN",
            title=f"scripted pull request {pr.label}",
            mergeable="MERGEABLE",
            head_oid=NO_COMMIT,
            reviews=(),
            checks=(PrCheck(name="scripted", status="COMPLETED", conclusion="SUCCESS"),),
        )

    async def merge(
        self,
        pr: PullRequestRef,
        head_oid: str,
        title: str,
        options: MergeOptions,
        env: dict[str, str],
        cwd: Path,
    ) -> None:
        logger.info("Scripted gateway: not merging %s", pr.label)
