import pytest

from taskmill_client.pkg.server_url import (
    is_loopback_host,
    is_loopback_url,
    validate_server_url,
)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("LOCALHOST", True),
        ("127.0.0.1", True),
        ("::1", True),
        (None, False),
        ("", False),
        ("localhost.evil.example", False),
        ("taskmill.dev", False),
        ("192.168.1.10", False),
    ],
)
def test_is_loopback_host_should_match_only_loopback_hosts(
    host: str | None, expected: bool
) -> None:
    # Execute
    result = is_loopback_host(host)

    # Assert
    assert result is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:4000", True),
        ("https://LOCALHOST:8443", True),
        ("http://127.0.0.1:8000", True),
        ("http://[::1]:8000", True),
        ("https://taskmill.dev", False),
        ("http://localhost.evil.example", False),
        ("not-a-url", False),
    ],
)
def test_is_loopback_url_should_classify_url_host(url: str, expected: bool) -> None:
    # Execute
    result = is_loopback_url(url)

    # Assert
    assert result is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://taskmill.dev", "https://taskmill.dev"),
        (" https://taskmill.dev/ ", "https://taskmill.dev"),
        ("https://taskmill.dev///", "https://taskmill.dev"),
        ("https://board.example:8443", "https://board.example:8443"),
        ("http://localhost", "http://localhost"),
        ("http://localhost:4000", "http://localhost:4000"),
        ("http://LOCALHOST:8000/", "http://LOCALHOST:8000"),
        ("http://127.0.0.1", "http://127.0.0.1"),
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("http://[::1]", "http://[::1]"),
        ("http://[::1]:8000", "http://[::1]:8000"),
    ],
)
def test_validate_server_url_should_accept_and_normalize_valid_urls(
    raw: str, expected: str
) -> None:
    # Execute
    result = validate_server_url(raw)

    # Assert
    assert result == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://taskmill.dev",
        "http://localhost.evil.example",
        "http://192.168.1.10:4000",
        "http://10.0.0.5:4000",
    ],
)
def test_validate_server_url_should_reject_remote_http_urls(raw: str) -> None:
    # Execute & Assert
    with pytest.raises(ValueError, match=r"https://"):
        validate_server_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://taskmill.dev",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "board.example",
        "http://",
        "https://",
        "http://localhost:99999",
        "http://localhost:abc",
    ],
)
def test_validate_server_url_should_reject_disallowed_or_malformed_urls(raw: str) -> None:
    # Execute & Assert
    with pytest.raises(ValueError, match="Invalid server URL"):
        validate_server_url(raw)
