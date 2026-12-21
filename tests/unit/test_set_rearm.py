from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from triggertrade.set_engine.formulas import TriggerResult
from triggertrade.set_engine.rearm import SetRearmConflict, SetRearmStore


KEY = {"set_id": "SET-R-001", "set_version": "V1", "symbol": "SOLUSDT"}
MATCH = datetime(2026, 9, 21, 9, 0, tzinfo=UTC)
STEP = timedelta(minutes=5)


class _States:
    def __init__(self) -> None:
        self.records = {}

    def get(self, *, owner, state_type, state_id):
        return self.records.get(state_id)

    def put_if_absent(self, *, owner, state_type, state_id, payload):
        self.records[state_id] = SimpleNamespace(payload=payload, revision=1)
        return self.records[state_id], True

    def compare_and_set(self, *, owner, state_type, state_id, expected_revision, payload):
        assert self.records[state_id].revision == expected_revision
        self.records[state_id] = SimpleNamespace(payload=payload, revision=expected_revision + 1)
        return self.records[state_id]


@pytest.fixture
def rearm():
    store = SetRearmStore(None)
    store._state = _States()
    return store


def _reset(store, cutoff, predicate):
    return store.observe_reset(**KEY, cutoff=cutoff, formation_predicate=predicate, evidence_digest="evidence").armed


def test_used_situation_stays_used_until_the_market_left_it(rearm):
    assert rearm.may_match(**KEY, cutoff=MATCH)
    rearm.consume(**KEY, cutoff=MATCH, decision_cycle_id="cycle-1")

    assert not rearm.may_match(**KEY, cutoff=MATCH + STEP)
    with pytest.raises(SetRearmConflict):
        rearm.consume(**KEY, cutoff=MATCH + STEP, decision_cycle_id="cycle-2")
    assert not _reset(rearm, MATCH + STEP, TriggerResult.TRUE)
    assert not _reset(rearm, MATCH + STEP, TriggerResult.UNAVAILABLE)
    assert not _reset(rearm, MATCH, TriggerResult.FALSE)

    assert _reset(rearm, MATCH + 2 * STEP, TriggerResult.FALSE)
    assert not rearm.may_match(**KEY, cutoff=MATCH + 2 * STEP)
    assert rearm.may_match(**KEY, cutoff=MATCH + 3 * STEP)


def test_replay_of_the_same_match_changes_nothing(rearm):
    first = rearm.consume(**KEY, cutoff=MATCH, decision_cycle_id="cycle-1")
    assert rearm.consume(**KEY, cutoff=MATCH, decision_cycle_id="cycle-1") == first


def test_coins_and_set_versions_do_not_share_a_situation(rearm):
    rearm.consume(**KEY, cutoff=MATCH, decision_cycle_id="cycle-1")
    assert rearm.may_match(**{**KEY, "symbol": "ETHUSDT"}, cutoff=MATCH)
    assert rearm.may_match(**{**KEY, "set_version": "V2"}, cutoff=MATCH)
