"""Domain errors. The API layer maps them to HTTP codes; the domain never knows about HTTP."""
from typing import Any


class DomainError(Exception):
    """Base: carries a stable machine-readable code + human message + details."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class InvalidInput(DomainError):
    """Request is well-formed JSON but semantically invalid (bad config, unknown direction). -> 400"""


class CommandRejected(DomainError):
    """Valid request refused by a business/safety rule (e.g. TRANSITION_IN_PROGRESS). -> 409"""


class InvariantViolation(Exception):
    """A computed state would be UNSAFE. Never persisted: the service forces FAIL_SAFE instead.
    Deliberately NOT a DomainError — it is a bug signal, not a normal rejection."""
