from urllib.parse import urlparse

LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


def is_loopback_host(host: str | None) -> bool:
    """Return True if host is a loopback hostname or IP (localhost, 127.0.0.1, ::1)."""
    return host is not None and host.lower() in LOOPBACK_HOSTS


def is_loopback_url(url: str) -> bool:
    """Return True if url's host is a loopback host."""
    try:
        host = urlparse(url).hostname
    except ValueError:
        # Malformed URLs fail closed as non-loopback.
        return False
    return is_loopback_host(host)


def validate_server_url(raw: str) -> str:
    """Validate and normalize a Taskmill server URL.

    Remote servers require ``https://``; ``http://`` is permitted only for loopback hosts
    (``localhost``, ``127.0.0.1``, ``::1``). Returns ``raw.strip().rstrip("/")``.
    """
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Invalid server URL '': must not be empty")

    parsed = urlparse(stripped)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Invalid server URL '{stripped}': expected http:// or https://")

    try:
        host = parsed.hostname
        _ = parsed.port
    except ValueError as error:
        raise ValueError(f"Invalid server URL '{stripped}': {error}") from error

    if not host:
        raise ValueError(f"Invalid server URL '{stripped}': missing host")

    if scheme == "http" and not is_loopback_host(host):
        raise ValueError(
            f"Invalid server URL '{stripped}': http:// is only allowed for loopback hosts "
            "(localhost, 127.0.0.1, ::1); remote servers require https://"
        )

    return stripped.rstrip("/")
