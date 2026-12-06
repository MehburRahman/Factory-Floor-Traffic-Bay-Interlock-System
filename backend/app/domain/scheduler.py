"""Scheduler: which phase group deserves green next? Pure functions, no state changes.

    score(group) = W_Q * queue_size(group)
                 + W_P * max_priority(group)          # TRUCK=3, FORKLIFT=2, EMPLOYEE_VEHICLE=1
                 + W_W * oldest_wait_seconds(group)
                 + STARVATION_BONUS  if oldest_wait_seconds(group) > starvation_s

Switch rule (evaluated on every Tick, only in AUTOMATIC mode and only when stable green):
  1. nobody waiting on another group        -> keep green  (rest on green)
  2. green for < min_green_s                -> keep green  (no flapping)
  3. green for >= max_green_s               -> switch to the best waiting group (no endless green)
  4. score(best) > score(current) + HYSTERESIS -> switch
  Ties: higher score, then longest oldest wait, then alphabetical group name (deterministic).

Worked example: NS has 2 forklifts waiting 10s -> 1*2 + 2*2 + 0.2*10 = 8.
                EW has 1 truck waiting 30s     -> 1*1 + 2*3 + 0.2*30 = 13.   13 > 8 + 2 -> switch to EW.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .enums import PRIORITY
from .models import JunctionState

W_Q = 1.0                  # per waiting vehicle
W_P = 2.0                  # per priority point of the most important waiting vehicle
W_W = 0.2                  # per second the oldest vehicle has waited
STARVATION_BONUS = 1000.0  # dwarfs everything else: a starving group always wins (min_green still applies)
HYSTERESIS = 2.0           # challenger must be clearly better, otherwise small changes cause flapping


@dataclass(frozen=True, slots=True)
class GroupScore:
    group: str
    queue: int
    max_priority: int
    oldest_wait_s: float
    starving: bool
    score: float

    def as_audit(self) -> dict:
        return {"score": round(self.score, 2), "queue": self.queue,
                "max_priority": self.max_priority, "oldest_wait_s": round(self.oldest_wait_s, 1)}


@dataclass(frozen=True, slots=True)
class Switch:
    group: str
    reason: str                      # SCORE | STARVATION | MAX_GREEN
    scores: dict[str, GroupScore]


def score_group(state: JunctionState, group: str, now: datetime) -> GroupScore:
    vehicles = [v for d in state.config.phase_groups[group] for v in state.queues.get(d, ())]
    if not vehicles:
        return GroupScore(group, 0, 0, 0.0, False, 0.0)
    queue = len(vehicles)
    max_priority = max(PRIORITY[v.vehicle_type] for v in vehicles)
    oldest_wait = max(0.0, max((now - v.arrived_at).total_seconds() for v in vehicles))
    starving = oldest_wait > state.config.starvation_s
    score = (W_Q * queue + W_P * max_priority + W_W * oldest_wait
             + (STARVATION_BONUS if starving else 0.0))
    return GroupScore(group, queue, max_priority, oldest_wait, starving, score)


def _rank(gs: GroupScore) -> tuple:
    return (-gs.score, -gs.oldest_wait_s, gs.group)          # min() of this = the best group


def all_scores(state: JunctionState, now: datetime) -> dict[str, GroupScore]:
    return {g: score_group(state, g, now) for g in state.config.group_names}


def pick_switch(state: JunctionState, now: datetime) -> Switch | None:
    """Should the current green change? Caller guarantees AUTOMATIC + stable green."""
    cfg, current = state.config, state.actual_group
    scores = all_scores(state, now)
    waiting = [gs for g, gs in scores.items() if g != current and gs.queue > 0]
    if not waiting:
        return None                                                     # rule 1
    green_for = (now - state.stage_started_at).total_seconds() if state.stage_started_at else 0.0
    if green_for < cfg.min_green_s:
        return None                                                     # rule 2
    best = min(waiting, key=_rank)
    if green_for >= cfg.max_green_s:
        return Switch(best.group, "MAX_GREEN", scores)                  # rule 3
    if best.score > scores[current].score + HYSTERESIS:
        return Switch(best.group, "STARVATION" if best.starving else "SCORE", scores)   # rule 4
    return None


def best_group(state: JunctionState, now: datetime) -> str:
    """Best group overall — used when there is no target (e.g. first green after recovery)."""
    return min(all_scores(state, now).values(), key=_rank).group
