import pytest

from taskmill_client.pkg.runtime_args import agy_has_permission_mode


@pytest.mark.parametrize(
    ("agy_args", "expected"),
    [
        ([], False),
        (["--sandbox"], False),
        (["--mode", "plan"], False),
        (["--mode", "accept-edits"], False),
        (["--mode", "auto"], False),
        (["--mode=auto"], False),
        (["--dangerously-skip-permissions"], True),
        (["--sandbox", "--dangerously-skip-permissions"], True),
    ],
)
def test_agy_has_permission_mode_should_allow_only_proven_unattended_flags(
    agy_args: list[str], expected: bool
) -> None:
    assert agy_has_permission_mode(agy_args) is expected
