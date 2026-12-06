"""Shared authentication errors used by HR and staff login routing."""


class HRAuthenticationError(Exception):
    """Generic authentication failure with a fixed, non-revealing message."""

    def __init__(self) -> None:
        super().__init__("Invalid authentication credentials")
