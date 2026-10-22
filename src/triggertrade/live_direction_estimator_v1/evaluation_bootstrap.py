"""Registered paired non-circular moving-block uncertainty, with fixed production settings."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, isfinite, sqrt
from typing import Callable, Mapping
from pathlib import Path
from hashlib import sha256
from itertools import chain
from json import dumps, loads
import os
import stat
import time
from uuid import uuid4

import numpy as np

from .evaluation_stage import (StageEvidence, compute_stage, index_registered_vector,
                               registered_vector_only)
from .evaluation_auc_cache import index_auc_vector

SEED = 20261017
PRIMARY_BLOCK = 2016
SENSITIVITY_BLOCK = 4032
REPLICATES = 10000
RNG = "NumPy 2.2.5 PCG64.random_raw"
UINT64 = 1 << 64


def _pcg64():
    if np.__version__ != "2.2.5":
        raise RuntimeError("registered bootstrap requires NumPy 2.2.5 PCG64")
    return np.random.PCG64(SEED)


def randint_raw(raw: Callable[[], int], m: int) -> int:
    """Exact rejection-sampled RandInt(m), never a floating conversion."""
    if not isinstance(m, int) or not 1 <= m <= UINT64:
        raise ValueError("RandInt bound must be in [1,2^64]")
    limit = (UINT64 // m) * m
    while True:
        value = int(raw())
        if not 0 <= value < UINT64:
            raise ValueError("raw RNG output is not uint64")
        if value < limit:
            return value % m


def moving_block_indices(n: int, length: int, random_index: Callable[[int], int]
                         ) -> tuple[int, ...] | None:
    if n < 0 or length <= 0:
        raise ValueError("invalid nominal grid/block length")
    if n < length:
        return None
    result: list[int] = []
    for _ in range(ceil(n / length)):
        start = random_index(n - length + 1)
        if not 0 <= start <= n - length:
            raise ValueError("invalid block start")
        result.extend(range(start, start + length))
    return tuple(result[:n])


@dataclass(frozen=True)
class Band:
    observed: float | None
    lower: float | None
    upper: float | None
    sample_sd: float | None
    status: str


@dataclass(frozen=True)
class SimultaneousBands:
    critical_value: float | None
    bands: dict[str, Band]
    replicate_count: int


def empirical_quantile_95(values: tuple[float, ...]) -> float:
    if not values:
        raise ValueError("nonempty empirical distribution required")
    return sorted(values)[ceil(0.95 * len(values)) - 1]


def simultaneous_bands(observed: Mapping[str, float | None],
                       replicates: tuple[Mapping[str, float | None], ...]) -> SimultaneousBands:
    """Undefined components are removed only from the max, never redrawn."""
    if len(replicates) < 2:
        raise ValueError("at least two replicates required")
    standard_deviations: dict[str, float] = {}
    for name, point in observed.items():
        samples = tuple(rep.get(name) for rep in replicates)
        if (point is None or not isfinite(point) or
                any(value is None or not isfinite(value) for value in samples)):
            continue
        if all(value == samples[0] for value in samples):
            standard_deviations[name] = 0.0
        else:
            sample_mean = sum(samples) / len(samples)
            standard_deviations[name] = sqrt(sum((value - sample_mean) ** 2 for value in samples)
                                              / (len(samples) - 1))
    maxima = []
    if standard_deviations:
        for rep in replicates:
            maxima.append(max((abs((rep[name] - observed[name]) / sd)
                               for name, sd in standard_deviations.items() if sd > 0), default=0.0))
        critical = empirical_quantile_95(tuple(maxima))
    else:
        critical = None
    bands = {}
    for name, point in observed.items():
        if name not in standard_deviations:
            bands[name] = Band(point, None, None, None, "NOT_ESTIMABLE")
        else:
            sd = standard_deviations[name]
            bands[name] = Band(point, point - critical * sd, point + critical * sd,
                               sd, "ESTIMABLE")
    return SimultaneousBands(critical, bands, len(replicates))


def conservative_envelope(primary: SimultaneousBands, sensitivity: SimultaneousBands
                          ) -> dict[str, Band]:
    if primary.bands.keys() != sensitivity.bands.keys():
        raise ValueError("7d/14d statistic families differ")
    return {name: (Band(first.observed, min(first.lower, second.lower),
                        max(first.upper, second.upper), None, "ESTIMABLE")
                   if first.status == second.status == "ESTIMABLE" else
                   Band(first.observed, None, None, None, "NOT_ESTIMABLE"))
            for name, first in primary.bands.items()
            for second in (sensitivity.bands[name],)}


@dataclass(frozen=True)
class BootstrapResult:
    horizon_minutes: int
    stage: str
    observed: dict[str, float | None]
    by_block: dict[int, SimultaneousBands]
    envelope: dict[str, Band]
    replicate_vectors: dict[int, tuple[dict[str, float | None], ...]]
    draw_index_sha256: dict[int, str]
    evidence_mode: str = "SYNTHETIC_FIXTURE"


CHECKPOINT_INTERVAL = 250
CHECKPOINT_SCHEMA = 1


def _guard_checkpoint_path(path: Path) -> None:
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if (component.is_symlink() or getattr(info, "st_file_attributes", 0) &
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError(f"redirected checkpoint path: {component}")


def _checkpoint_payload(path: Path, identity: Mapping[str, str]) -> dict | None:
    _guard_checkpoint_path(path)
    files = sorted(path.glob("checkpoint-*.json"))
    if not files:
        return None
    valid_payloads = []
    for file in files:
        _guard_checkpoint_path(file)
        try:
            wrapper = loads(file.read_bytes())
            payload = wrapper["payload"]
            valid = (wrapper["sha256"] == sha256(dumps(payload, sort_keys=True,
                    separators=(",", ":")).encode()).hexdigest() and
                    payload["schema"] == CHECKPOINT_SCHEMA and
                    payload["identity"] == identity and
                    isinstance(payload["length_index"], int) and
                    isinstance(payload["completed"], int) and
                    isinstance(payload["vectors"], list) and
                    isinstance(payload["lengths"], list) and
                    0 <= payload["length_index"] < len(payload["lengths"]) and
                    payload["lengths"][payload["length_index"]] == payload["length"] and
                    isinstance(payload["replicate_count"], int) and
                    0 <= payload["completed"] <= payload["replicate_count"] and
                    len(payload["vectors"]) == payload["completed"] and
                    isinstance(payload["completed_schemes"], dict) and
                    isinstance(payload["draw_hashes"], dict) and
                    all(isinstance(vector, dict) and all(
                        value is None or isinstance(value, (int, float)) and isfinite(value)
                        for value in vector.values()) for vector in payload["vectors"]))
        except (KeyError, TypeError, IndexError, ValueError):
            valid = False
        if not valid:
            raise ValueError(f"invalid or incompatible bootstrap checkpoint: {file}")
        valid_payloads.append(payload)
    return max(valid_payloads, key=lambda item: (item["length_index"], item["completed"]))


def _publish_checkpoint(path: Path, payload: dict) -> None:
    _guard_checkpoint_path(path)
    path.mkdir(parents=True, exist_ok=True)
    encoded = dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    wrapper = dumps({"payload": payload, "sha256": sha256(encoded).hexdigest()},
                    sort_keys=True, separators=(",", ":")).encode()
    target = path / (f"checkpoint-{payload['length_index']:02d}-"
                     f"{payload['completed']:05d}.json")
    if target.exists():
        if target.read_bytes() != wrapper:
            raise ValueError("checkpoint successor conflicts with committed checkpoint")
        return
    temporary = path / (".checkpoint-incomplete-" + uuid4().hex)
    _guard_checkpoint_path(target)
    _guard_checkpoint_path(temporary)
    try:
        with temporary.open("xb") as stream:
            stream.write(wrapper)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                temporary.rename(target)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (2 ** attempt))
        # Retain the predecessor until the successor is fully durable, then
        # bound checkpoint storage to the newest two committed generations.
        generations = sorted(path.glob("checkpoint-*.json"))
        for old in generations[:-2]:
            try:
                old.unlink()
            except OSError:
                # The new generation is durable; a sharing conflict may leave
                # an extra predecessor for a later checkpoint to rotate.
                pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _draw(stage: StageEvidence, length: int, generator, index_hash):
    draws = {}
    for phase in stage.phases:
        selected = moving_block_indices(len(phase.positions), length,
            lambda m: randint_raw(generator.random_raw, m))
        if selected is None:
            raise ValueError("NOT_ESTIMABLE: nominal phase shorter than registered block")
        draws[phase.phase_id] = selected
        index_hash.update(dumps((phase.phase_id, selected), separators=(",", ":")).encode())
    return draws


def _bootstrap(stage: StageEvidence, *, lengths: tuple[int, int],
               replicate_count: int, checkpoint_dir: Path | None = None,
               identity: Mapping[str, str] | None = None,
               progress: Callable[[int, int, int], None] | None = None,
               checkpoint_interval: int = CHECKPOINT_INTERVAL,
               cache_auc: bool = True) -> BootstrapResult:
    """Private small-fixture seam; production wrapper below freezes all settings."""
    observed = compute_stage(stage).registered_vector
    indexed = index_registered_vector(stage)
    auc_index = index_auc_vector(indexed) if cache_auc else None
    if checkpoint_dir is not None and (not identity or checkpoint_interval < 1):
        raise ValueError("checkpoint requires identity and positive interval")
    saved = _checkpoint_payload(checkpoint_dir, identity) if checkpoint_dir else None
    if saved and (saved["lengths"] != list(lengths) or
                  saved["replicate_count"] != replicate_count):
        raise ValueError("checkpoint sampling contract mismatch")
    if saved and any(vector.keys() != observed.keys() for vector in chain(
            saved["vectors"], chain.from_iterable(saved["completed_schemes"].values()))):
        raise ValueError("checkpoint registered statistic family mismatch")
    by_block = {}
    raw_vectors = {}
    draw_hashes = {}
    for length_index, length in enumerate(lengths):
        if any(len(phase.positions) < length for phase in stage.phases):
            raw_vectors[length] = ()
            by_block[length] = SimultaneousBands(None, {
                name: Band(point, None, None, None, "NOT_ESTIMABLE")
                for name, point in observed.items()}, 0)
            draw_hashes[length] = sha256(b"").hexdigest()
            continue
        generator = _pcg64()  # Fresh stream for each (H,stage,length).
        vectors = []
        index_hash = sha256()
        start = 0
        if saved and length_index < saved["length_index"]:
            # Completed earlier scheme is retained in the successor checkpoint.
            vectors = saved["completed_schemes"][str(length)]
            raw_vectors[length] = tuple(vectors)
            by_block[length] = simultaneous_bands(observed, raw_vectors[length])
            draw_hashes[length] = saved["draw_hashes"][str(length)]
            continue
        if saved and length_index == saved["length_index"]:
            start = saved["completed"]
            if not 0 <= start <= replicate_count or len(saved["vectors"]) != start:
                raise ValueError("checkpoint replicate count mismatch")
            vectors = saved["vectors"]
            # hashlib state is deliberately reconstructed from the exact draw stream.
            for _ in range(start):
                _draw(stage, length, generator, index_hash)
            if (index_hash.hexdigest() != saved["draw_sha256"] or
                    generator.state != saved["rng_state"]):
                raise ValueError("checkpoint RNG or draw continuity mismatch")
        for replicate in range(start, replicate_count):
            draws = _draw(stage, length, generator, index_hash)
            vectors.append(registered_vector_only(indexed, draws, auc_index=auc_index))
            completed = replicate + 1
            if checkpoint_dir and (completed % checkpoint_interval == 0 or
                                   completed == replicate_count):
                _publish_checkpoint(checkpoint_dir, {
                    "schema": CHECKPOINT_SCHEMA, "identity": dict(identity),
                    "lengths": list(lengths), "replicate_count": replicate_count,
                    "length_index": length_index, "length": length,
                    "completed": completed, "rng_state": generator.state,
                    "vectors": vectors, "draw_sha256": index_hash.hexdigest(),
                    "completed_schemes": {str(key): value for key, value in raw_vectors.items()},
                    "draw_hashes": {str(key): value for key, value in draw_hashes.items()},
                })
            if progress:
                progress(length, completed, (completed // checkpoint_interval * checkpoint_interval
                                             if checkpoint_dir else 0))
        raw_vectors[length] = tuple(vectors)
        by_block[length] = simultaneous_bands(observed, raw_vectors[length])
        draw_hashes[length] = index_hash.hexdigest()
    return BootstrapResult(stage.horizon_minutes, stage.stage, observed, by_block,
                           conservative_envelope(by_block[lengths[0]], by_block[lengths[1]]),
                           raw_vectors, draw_hashes)


def registered_bootstrap(stage: StageEvidence, *, checkpoint_dir: Path | None = None,
                         identity: Mapping[str, str] | None = None,
                         progress: Callable[[int, int, int], None] | None = None) -> BootstrapResult:
    """Production contract has no caller-configurable seed, lengths or replicate count."""
    from dataclasses import replace
    if not stage.registered_grid_complete:
        raise ValueError("registered bootstrap requires complete scheduled stage grid")
    return replace(_bootstrap(stage, lengths=(PRIMARY_BLOCK, SENSITIVITY_BLOCK),
                              replicate_count=REPLICATES, checkpoint_dir=checkpoint_dir,
                              identity=identity, progress=progress), evidence_mode="REGISTERED")
