"""Small synthetic durability and monitoring contracts."""

from pathlib import Path
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
import gzip
import json

import pytest

from tools.lde_v1 import run_development_study as runner
from tests.unit.test_live_direction_estimator_v1_phase8 import _development


def test_evaluation_published_and_reused_without_recomputation(tmp_path: Path, monkeypatch):
    stage = _development()
    parents = {"runner": "synthetic", "folds": "synthetic", "spec": "synthetic"}
    first, first_sha = runner._publish_or_reuse_evaluation(
        run_dir=tmp_path, horizon=60, stage=stage, parents=parents)
    assert (tmp_path / "E60_evaluation.json.gz.seal.json").is_file()
    monkeypatch.setattr(runner, "compute_stage", lambda *_: pytest.fail("recomputed evaluation"))
    second, second_sha = runner._publish_or_reuse_evaluation(
        run_dir=tmp_path, horizon=60, stage=stage, parents=parents)
    assert second == first and second_sha == first_sha
    with pytest.raises(runner.DevelopmentInputError):
        runner._publish_or_reuse_evaluation(
            run_dir=tmp_path, horizon=60, stage=stage, parents={"runner": "wrong"})


def test_incomplete_evaluation_publication_is_rejected(tmp_path: Path):
    path = tmp_path / "E60_evaluation.json.gz"
    path.write_bytes(b"partial")
    with pytest.raises(runner.DevelopmentInputError, match="partial stage"):
        runner._publish_or_reuse_evaluation(
            run_dir=tmp_path, horizon=60, stage=_development(), parents={"runner": "fixture"})


def test_progress_replace_retries_and_recovers(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "RUN_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_ACTIVE_PROGRESS", {"run_id": "fixture", "runner_pid": 1})
    (tmp_path / "fixture").mkdir()
    original = runner.os.replace
    calls = 0

    def transient(source, destination):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError(5, "sharing conflict")
        original(source, destination)

    monkeypatch.setattr(runner.os, "replace", transient)
    runner._write_progress_locked()
    assert calls == 3
    assert (tmp_path / "fixture/progress.json").is_file()
    assert runner._ACTIVE_PROGRESS["monitoring_error"] is None


def test_exhausted_progress_retries_do_not_raise_or_mark_computation_failed(tmp_path: Path,
                                                                            monkeypatch):
    monkeypatch.setattr(runner, "RUN_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_ACTIVE_PROGRESS", {"run_id": "fixture", "runner_pid": 1})
    (tmp_path / "fixture").mkdir()
    monkeypatch.setattr(runner.os, "replace", lambda *_: (_ for _ in ()).throw(
        PermissionError(5, "sharing conflict")))
    runner._write_progress_locked()
    assert runner._ACTIVE_PROGRESS["monitoring_error"].startswith("PermissionError")
    assert "failed" not in runner._ACTIVE_PROGRESS
    assert not list((tmp_path / "fixture").glob(".progress-incomplete-*"))


@pytest.mark.parametrize(("complete", "failed", "fresh", "alive", "expected"), [
    (False, False, True, True, "RUNNING"),
    (False, False, False, True, "RUNNING_MONITORING_STALE"),
    (False, False, False, False, "INTERRUPTED_INCOMPLETE"),
    (False, True, False, False, "EXPLICIT_COMPUTATION_FAILURE"),
    (True, False, False, False, "COMPLETED_COMPUTATION"),
])
def test_execution_classification(complete, failed, fresh, alive, expected):
    assert runner._execution_status(complete=complete, failed=failed,
                                    heartbeat_fresh=fresh, process_alive=alive) == expected


def test_synthetic_final_fold_import_authentication_and_tampering(tmp_path: Path, monkeypatch):
    source_dir = tmp_path / runner.INCIDENT_RUN_ID
    source_dir.mkdir()
    spec = tmp_path / "spec.md"
    spec.write_text("frozen fixture", encoding="utf-8")
    monkeypatch.setattr(runner, "RUN_ROOT", tmp_path)
    monkeypatch.setattr(runner, "SPEC", spec)
    monkeypatch.setattr(runner, "_final_fold_code_contract", lambda revision: "same")
    monkeypatch.setattr(runner, "_verify_final_fold_worktree", lambda revision: None)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    purge = runner.PURGE
    fold = SimpleNamespace(fit_id="F1", score=SimpleNamespace(
        nominal_start=start, nominal_end=start + 2 * purge + timedelta(minutes=15)))
    monkeypatch.setattr(runner, "FOLDS", (fold,))
    manifest = {"plan": {"source_revision": runner.INCIDENT_REVISION,
                         "spec_sha256": runner._file_sha256(spec)},
                "historical_source_manifest_sha256": runner.SOURCE_SHA256,
                "canonical_release_manifest_sha256": runner.RELEASE_SHA256}
    (source_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    parents = {"primary_stage": "primary", "comparator_stage": "comparator"}
    records = [{"prediction": {"prediction_origin": str(start + i * timedelta(minutes=5)),
                                "physical_symbol": symbol, "horizon_minutes": 60,
                                "phase_id": "F1"}}
               for i in range(3) for symbol in runner.SYMBOLS]
    output = {"horizon": 60, "fit_id": "F1", "parents": parents, "records": records}
    path = source_dir / "E60_F1.json.gz"
    path.write_bytes(gzip.compress(json.dumps(output).encode(), mtime=0))
    seal = path.with_name(path.name + ".seal.json")
    seal.write_text(json.dumps({"parents": parents}), encoding="utf-8")
    authoritative_sha = sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(runner, "_status", lambda _: {
        "hash_verified_files": {path.name: authoritative_sha}})
    primary = {(60, "F1"): {"producer_artifact_sha256": "primary"}}
    comparator = {(60, "F1"): {"producer_artifact_sha256": "comparator"}}
    authenticated = runner._authenticate_final_fold_import(
        source_run=runner.INCIDENT_RUN_ID, current_revision="new",
        primary_plan=primary, comparator_plan=comparator)
    assert authenticated[(60, "F1")]["producer_artifact_sha256"] == authoritative_sha
    path.write_bytes(path.read_bytes() + b"tamper")
    with pytest.raises(runner.DevelopmentInputError, match="source hash changed"):
        runner._authenticate_final_fold_import(
            source_run=runner.INCIDENT_RUN_ID, current_revision="new",
            primary_plan=primary, comparator_plan=comparator)
    path.write_bytes(path.read_bytes()[:-6])
    seal.write_text(json.dumps({"parents": {**parents, "primary_stage": "wrong"}}),
                    encoding="utf-8")
    with pytest.raises(runner.DevelopmentInputError, match="parent differs"):
        runner._authenticate_final_fold_import(
            source_run=runner.INCIDENT_RUN_ID, current_revision="new",
            primary_plan=primary, comparator_plan=comparator)


def test_small_recovery_sequence_keeps_second_horizon_pending(tmp_path: Path, monkeypatch):
    from triggertrade.live_direction_estimator_v1.evaluation_bootstrap import _bootstrap

    stage = _development()
    parents = {"folds": "synthetic", "revision": "synthetic", "spec": "synthetic"}
    evaluation, evaluation_sha = runner._publish_or_reuse_evaluation(
        run_dir=tmp_path, horizon=60, stage=stage, parents=parents)
    identity = {**parents, "evaluation_sha256": evaluation_sha, "horizon": "60"}
    checkpoint_dir = tmp_path / "E60_bootstrap_checkpoints"
    reference = _bootstrap(stage, lengths=(2, 3), replicate_count=4)
    import triggertrade.live_direction_estimator_v1.evaluation_bootstrap as bootstrap
    original = bootstrap._publish_checkpoint
    calls = 0

    def interrupt_after_first(path, payload):
        nonlocal calls
        calls += 1
        original(path, payload)
        if calls == 1:
            raise RuntimeError("after durable checkpoint")

    monkeypatch.setattr(bootstrap, "_publish_checkpoint", interrupt_after_first)
    with pytest.raises(RuntimeError, match="after durable checkpoint"):
        _bootstrap(stage, lengths=(2, 3), replicate_count=4,
                   checkpoint_dir=checkpoint_dir, identity=identity, checkpoint_interval=2)
    monkeypatch.setattr(bootstrap, "_publish_checkpoint", original)
    recovered = _bootstrap(stage, lengths=(2, 3), replicate_count=4,
                           checkpoint_dir=checkpoint_dir, identity=identity,
                           checkpoint_interval=2)
    assert recovered == reference
    output = {"evaluation_sha256": evaluation_sha,
              "draw_hashes": recovered.draw_index_sha256,
              "replicates": {str(k): v for k, v in recovered.replicate_vectors.items()}}
    final_path = tmp_path / "E60_synthetic_final.json.gz"
    payload = gzip.compress(json.dumps(output, sort_keys=True).encode(), mtime=0)
    runner._sealed_write(final_path, payload, parents=parents)
    assert runner._sealed_read(final_path, parents=parents) == payload
    assert not (tmp_path / "E120_synthetic_final.json.gz").exists()
    assert runner._execution_status(complete=False, failed=False,
                                    heartbeat_fresh=False,
                                    process_alive=False) == "INTERRUPTED_INCOMPLETE"


def test_invalid_checkpoint_status_is_machine_readable(monkeypatch, capsys):
    run_id = "20261022T000000000000Z_12345678"
    monkeypatch.setattr(runner, "_status", lambda _: (_ for _ in ()).throw(
        runner.DevelopmentInputError("checkpoint integrity failure E60: corrupt")))
    assert runner.main(["--status", run_id]) == 2
    assert json.loads(capsys.readouterr().out)["execution_status"] == "ARTIFACT_INTEGRITY_FAILURE"
