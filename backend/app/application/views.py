"""What the outside world (API / SSE / UI) sees of a junction. Built from the actor's cached
snapshot, so reading state never touches the database."""
from __future__ import annotations

from typing import Any

from app.domain.models import JunctionState
from app.infrastructure.codec import config_to_json, state_to_json


def state_view(state: JunctionState, version: int) -> dict[str, Any]:
    view = state_to_json(state)
    del view["last_seq"]              # internal de-dup bookkeeping, not useful to a client
    view["config"] = config_to_json(state.config)
    view["version"] = version
    view["desired_signals"] = {str(d): s for d, s in state.desired_signals.items()}
    view["actual_signals"] = {str(d): s for d, s in state.actual_signals.items()}   # None = UNKNOWN
    view["queue_sizes"] = {str(d): n for d, n in state.queue_sizes().items()}
    return view
