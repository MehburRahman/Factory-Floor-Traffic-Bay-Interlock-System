"""Codec: state <-> JSON. (Every fuzz state is also round-tripped inside test_fuzz.Sim.)"""
import json

from app.domain.enums import Direction as D
from app.domain.messages import ManualGreenRequest
from app.domain.models import JunctionConfig
from app.infrastructure.codec import config_from_json, config_to_json, state_from_json, state_to_json

from .helpers import CFG, arrive, at, boot_to_green, step


def _roundtrip(state):
    return state_from_json(json.loads(json.dumps(state_to_json(state))), state.config)


def test_state_with_everything_filled_roundtrips():
    st = boot_to_green()
    st = arrive(st, "F1", D.NORTH, at(3.0))
    st = step(st, ManualGreenRequest(D.NORTH, "op1", 30, "r1"), at(4.0)).state    # manual + pending command
    assert st.manual is not None and st.pending is not None and st.last_seq
    assert _roundtrip(st) == st


def test_config_roundtrip_and_forward_compatibility():
    cfg = JunctionConfig(phase_groups={"NS": ("NORTH", "SOUTH"), "EW": ("EAST", "WEST")}, yellow_s=4)
    assert config_from_json(json.loads(json.dumps(config_to_json(cfg)))) == cfg
    # an older row lacks newer fields -> defaults; a newer row has unknown fields -> ignored
    old = {"phase_groups": {"NS": ["NORTH", "SOUTH"], "EW": ["EAST", "WEST"]}, "future_field": 1}
    assert config_from_json(old) == JunctionConfig(phase_groups=CFG.phase_groups)
