"""Bounded synthetic equivalence and checkpoint recovery for LDE V1."""

from dataclasses import replace
from pathlib import Path
from hashlib import sha256
from json import dumps, loads

import pytest

from tests.unit.test_live_direction_estimator_v1_phase8 import _development, row, L
from triggertrade.live_direction_estimator_v1.evaluation_stage import (
    compute_stage, index_registered_vector, registered_vector_only,
)
from triggertrade.live_direction_estimator_v1.evaluation_bootstrap import (
    _bootstrap, _checkpoint_payload, moving_block_indices, randint_raw, _pcg64,
)


def _bits(vector):
    return {key: None if value is None else value.hex() for key, value in vector.items()}


def test_registered_vector_matches_full_stage_for_duplicate_draws_and_missing():
    stage = _development()
    phase = stage.phases[0]
    unavailable = replace(phase.records[0], prediction=replace(
        phase.records[0].prediction, calibrated=None, raw=None, emitted=False,
        bundle_sha256=None, unavailable_reasons=("MISSING",)))
    stage = replace(stage, phases=(replace(phase, records=(unavailable, *phase.records[1:])),
                                   *stage.phases[1:]))
    indexed = index_registered_vector(stage)
    for seed_offset in (0, 1, 2):
        draws = {phase.phase_id: (seed_offset % 3, 1, 1, 2, 0)
                 for phase in stage.phases}
        assert _bits(registered_vector_only(indexed, draws)) == _bits(
            compute_stage(stage, draws=draws).registered_vector)


def test_checkpoint_interruption_resume_is_identical(tmp_path: Path, monkeypatch):
    import triggertrade.live_direction_estimator_v1.evaluation_bootstrap as module

    stage = _development()
    reference = _bootstrap(stage, lengths=(2, 3), replicate_count=5)
    identity = {"run": "synthetic", "revision": "fixture", "spec": "fixture"}
    original = module._publish_checkpoint
    calls = 0

    def interrupted(path, payload):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic interruption before publication")
        original(path, payload)

    monkeypatch.setattr(module, "_publish_checkpoint", interrupted)
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        _bootstrap(stage, lengths=(2, 3), replicate_count=5,
                   checkpoint_dir=tmp_path, identity=identity, checkpoint_interval=2)
    monkeypatch.setattr(module, "_publish_checkpoint", original)
    resumed = _bootstrap(stage, lengths=(2, 3), replicate_count=5,
                         checkpoint_dir=tmp_path, identity=identity, checkpoint_interval=2)
    repeated = _bootstrap(stage, lengths=(2, 3), replicate_count=5,
                          checkpoint_dir=tmp_path, identity=identity, checkpoint_interval=2)
    assert resumed == repeated == reference
    assert _checkpoint_payload(tmp_path, identity)["completed"] == 5
    with pytest.raises(ValueError, match="incompatible"):
        _checkpoint_payload(tmp_path, {"run": "wrong"})
    newest = sorted(tmp_path.glob("checkpoint-*.json"))[-1]
    newest.write_bytes(newest.read_bytes() + b"corrupt")
    with pytest.raises((ValueError, KeyError)):
        _checkpoint_payload(tmp_path, identity)


def test_checkpoint_rng_progression_matches_oracle():
    stage = _development()
    generator = _pcg64()
    draws = {phase.phase_id: moving_block_indices(len(phase.positions), 2,
        lambda m: randint_raw(generator.random_raw, m)) for phase in stage.phases}
    result = _bootstrap(stage, lengths=(2, 3), replicate_count=2)
    assert _bits(result.replicate_vectors[2][0]) == _bits(
        compute_stage(stage, draws=draws).registered_vector)


def test_registered_vector_exact_with_probability_ties_and_undefined_auc():
    stage = _development()
    phases = []
    for phase in stage.phases:
        tied = tuple(row(symbol=record.prediction.physical_symbol,
                         t=record.prediction.prediction_origin,
                         phase=phase.phase_id, truth=L, p=(0.4, 0.4, 0.2))
                     for record in phase.records)
        phases.append(replace(phase, records=tied))
    stage = replace(stage, phases=tuple(phases))
    draws = {phase.phase_id: (0, 0, 1, 2) for phase in stage.phases}
    assert _bits(registered_vector_only(index_registered_vector(stage), draws)) == _bits(
        compute_stage(stage, draws=draws).registered_vector)


def test_checkpoint_windows_sharing_retry_and_invalid_index(tmp_path: Path, monkeypatch):
    original_rename = Path.rename
    original_unlink = Path.unlink
    attempts = 0

    def transient_rename(path, target):
        nonlocal attempts
        if path.name.startswith(".checkpoint-incomplete-") and attempts < 2:
            attempts += 1
            raise PermissionError(5, "sharing conflict")
        return original_rename(path, target)

    def busy_predecessor(path, *args, **kwargs):
        if path.name.startswith("checkpoint-"):
            raise PermissionError(5, "sharing conflict")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", transient_rename)
    monkeypatch.setattr(Path, "unlink", busy_predecessor)
    identity = {"run": "synthetic"}
    _bootstrap(_development(), lengths=(2, 3), replicate_count=4,
               checkpoint_dir=tmp_path, identity=identity, checkpoint_interval=2)
    assert attempts == 2
    files = sorted(tmp_path.glob("checkpoint-*.json"))
    assert len(files) > 2  # A busy predecessor remains safe and readable.
    newest = files[-1]
    wrapper = loads(newest.read_text())
    wrapper["payload"]["length_index"] = 99
    encoded = dumps(wrapper["payload"], sort_keys=True, separators=(",", ":")).encode()
    wrapper["sha256"] = sha256(encoded).hexdigest()
    newest.write_text(dumps(wrapper), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid or incompatible"):
        _checkpoint_payload(tmp_path, identity)
