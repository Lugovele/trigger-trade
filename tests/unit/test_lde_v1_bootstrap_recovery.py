"""Bounded synthetic equivalence and checkpoint recovery for LDE V1."""

from dataclasses import replace
from pathlib import Path
from hashlib import sha256
from json import dumps, loads
from math import isfinite
from random import Random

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


def _original_exact_auc(scores):
    """c95a5e7 AUC loop, retained as an independent arithmetic oracle."""
    ordered = sorted(scores, key=lambda pair: pair[0])
    if any(not isfinite(score) for score, _ in ordered):
        raise ValueError("finite retained log scores required")
    positives = sum(label for _, label in ordered)
    negatives = len(ordered) - positives
    if positives == 0 or negatives == 0:
        return None
    wins = 0.0
    lower_negatives = 0
    at = 0
    while at < len(ordered):
        end = at + 1
        while end < len(ordered) and ordered[end][0] == ordered[at][0]:
            end += 1
        group_positive = sum(label for _, label in ordered[at:end])
        group_negative = end - at - group_positive
        wins += group_positive * (lower_negatives + 0.5 * group_negative)
        lower_negatives += group_negative
        at = end
    return wins / (positives * negatives)


def _hexify(value):
    if isinstance(value, float):
        return value.hex()
    if isinstance(value, dict):
        return {key: _hexify(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return tuple(_hexify(item) for item in value)
    if hasattr(value, "__dataclass_fields__"):
        return {name: _hexify(getattr(value, name)) for name in value.__dataclass_fields__}
    return value


def test_auc_streamed_tie_counts_bitwise_match_original():
    from triggertrade.live_direction_estimator_v1.evaluation_metrics import exact_auc

    rng = Random(20261022)
    for count in (0, 1, 2, 7, 31, 257, 1024):
        for tie_width in (1, 3, 17):
            scores = [(float(rng.randrange(max(1, count // tie_width))), bool(rng.getrandbits(1)))
                      for _ in range(count)]
            expected, actual = _original_exact_auc(scores), exact_auc(scores)
            assert (None if expected is None else expected.hex()) == (
                None if actual is None else actual.hex())
    for labels in ((True,) * 17, (False,) * 17):
        assert exact_auc(zip(range(17), labels)) is None


def test_bootstrap_auc_optimization_bitwise_matches_original(monkeypatch):
    import triggertrade.live_direction_estimator_v1.evaluation_metrics as metrics

    stage = _development()
    optimized = _bootstrap(stage, lengths=(2, 3), replicate_count=5)
    monkeypatch.setattr(metrics, "exact_auc", _original_exact_auc)
    original = _bootstrap(stage, lengths=(2, 3), replicate_count=5)
    assert _hexify(optimized) == _hexify(original)


def test_development_registered_family_includes_all_fold_statistics():
    from triggertrade.live_direction_estimator_v1.evaluation_stage import _registered

    stage = _development()
    metrics = compute_stage(stage)
    observed = metrics.registered_vector
    drawn = registered_vector_only(index_registered_vector(stage),
                                    {phase.phase_id: (0, 1, 2) for phase in stage.phases})
    assert len(observed) == len(drawn) == 69
    assert observed.keys() == drawn.keys()
    assert all(f"fold.F{i}.delta_ll.B1" in observed for i in range(1, 6))
    old_family = _registered(metrics.aggregate, metrics.by_phase, metrics.by_symbol, stage)
    assert len(old_family) == 49
    assert _bits(old_family) == _bits({key: observed[key] for key in old_family})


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


def test_resume_rejects_checkpoint_missing_registered_fold_statistics(tmp_path: Path):
    stage = _development()
    identity = {"run": "synthetic", "revision": "fixture", "spec": "fixture"}
    _bootstrap(stage, lengths=(2, 3), replicate_count=2,
               checkpoint_dir=tmp_path, identity=identity, checkpoint_interval=2)
    for file in tmp_path.glob("checkpoint-*.json"):
        wrapper = loads(file.read_bytes())
        payload = wrapper["payload"]
        payload["vectors"] = [{key: value for key, value in vector.items()
                               if not key.startswith("fold.")} for vector in payload["vectors"]]
        payload["completed_schemes"] = {key: [{name: value for name, value in vector.items()
                                               if not name.startswith("fold.")} for vector in vectors]
                                        for key, vectors in payload["completed_schemes"].items()}
        wrapper["sha256"] = sha256(dumps(payload, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()
        file.write_text(dumps(wrapper), encoding="utf-8")
    with pytest.raises(ValueError, match="registered statistic family mismatch"):
        _bootstrap(stage, lengths=(2, 3), replicate_count=2,
                   checkpoint_dir=tmp_path, identity=identity, checkpoint_interval=2)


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
