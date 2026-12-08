class TmsError(Exception):
    """Base of every error the TMS core raises on purpose."""


class NotFoundError(TmsError):
    pass


class InvalidInputError(TmsError):
    pass


class ConflictError(TmsError):
    """The write is based on stale data, or clashes with the current state."""


class RuleViolationError(TmsError):
    """A workflow or lifecycle rule forbids the change for this actor."""


class UnauthorizedError(TmsError):
    """No valid session: log in first, or the username and password don't match."""


class TransientControlPlaneError(TmsError):
    """A transient network or server failure talking to the board; safe to retry."""
