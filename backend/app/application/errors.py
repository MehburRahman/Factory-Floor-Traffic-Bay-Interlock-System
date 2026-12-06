"""Application-level errors. They reuse DomainError (code + message + details), so the API maps
every error the same way: InvalidInput -> 400, NotFound -> 404, CommandRejected -> 409, Unavailable -> 503."""
from app.domain.errors import CommandRejected, DomainError


class NotFound(DomainError):
    """-> 404"""


class Unavailable(DomainError):
    """-> 503. The junction did not answer in time / the database is unreachable. The OUTCOME IS
    UNKNOWN (the command may still be applied), which is why commands carry event_id / request_id:
    retrying with the same key is always safe."""


def junction_not_found(junction_id: str) -> NotFound:
    return NotFound("JUNCTION_NOT_FOUND", f"Junction {junction_id!r} does not exist.")


def junction_exists(junction_id: str) -> CommandRejected:
    return CommandRejected("JUNCTION_EXISTS", f"Junction {junction_id!r} already exists.")


def event_id_conflict(event_id: str) -> CommandRejected:
    return CommandRejected("EVENT_ID_CONFLICT",
                           f"event_id {event_id!r} was already used for a DIFFERENT event.")
