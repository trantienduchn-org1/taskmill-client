import pytest

from taskmill_client.core.domain.actor import is_safe_username


@pytest.mark.parametrize(
    "username",
    [
        "bad\nuser",
        "bad\ruser",
        "bad\r\nuser",
        "user\n",
    ],
)
def test_is_safe_username_should_return_false_when_containing_newlines(username: str) -> None:
    # Setup & Execute
    result = is_safe_username(username)

    # Assert
    assert result is False


@pytest.mark.parametrize(
    "username",
    [
        "bad\x00user",
        "bad\tuser",
        "bad\x1fuser",
        "bad\x7fuser",
        "bad\x85user",
    ],
)
def test_is_safe_username_should_return_false_when_containing_control_chars(
    username: str,
) -> None:
    # Setup & Execute
    result = is_safe_username(username)

    # Assert
    assert result is False


@pytest.mark.parametrize(
    "username",
    [
        "valid-dev",
        "agent_1",
        "alice.smith",
    ],
)
def test_is_safe_username_should_return_true_when_valid(username: str) -> None:
    # Setup & Execute
    result = is_safe_username(username)

    # Assert
    assert result is True


@pytest.mark.parametrize(
    "username",
    [
        "",
        ".",
        "..",
        "../outside",
        "sub/dir",
        "sub\\dir",
    ],
)
def test_is_safe_username_should_return_false_when_empty_or_path_traversal(
    username: str,
) -> None:
    # Setup & Execute
    result = is_safe_username(username)

    # Assert
    assert result is False
