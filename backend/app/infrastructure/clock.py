"""The only place the application reads the wall clock. The domain never does: `now` is passed in."""
from datetime import UTC, datetime


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)
