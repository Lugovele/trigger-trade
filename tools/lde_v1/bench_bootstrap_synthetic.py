"""Short synthetic LDE Bootstrap benchmark; never loads research artifacts."""

from __future__ import annotations

import cProfile
import ctypes
import io
import json
import pstats
import statistics
import time
import tracemalloc
from datetime import timedelta
from hashlib import sha256

from tests.unit.test_live_direction_estimator_v1_phase8 import row
from triggertrade.live_direction_estimator_v1.calendar import FOLDS, PURGE
from triggertrade.live_direction_estimator_v1.evaluation_bootstrap import _draw, _pcg64
from triggertrade.live_direction_estimator_v1.evaluation_stage import (
    PhaseGrid, StageEvidence, index_registered_vector, registered_vector_only,
)
from triggertrade.live_direction_estimator_v1.evaluation_numeric import (
    index_numeric_vector, numeric_vector_only,
)
from triggertrade.live_direction_estimator_v1.evaluation_auc_cache import index_auc_vector
from triggertrade.live_direction_estimator_v1.evaluation_metrics import (
    _bins, _mean, exact_auc, side_values, CLASS_INDEX,
)
from triggertrade.live_direction_estimator_v1.model import CLASSES
from triggertrade.live_direction_estimator_v1.source import SYMBOLS


def fixture(n: int, *, unique_scores: bool = False) -> StageEvidence:
    phases = []
    probabilities = ((0.7, 0.2, 0.1), (0.2, 0.7, 0.1),
                     (0.2, 0.2, 0.6), (0.4, 0.4, 0.2),
                     (0.53, 0.27, 0.20), (0.21, 0.55, 0.24))
    for fold_index, fold in enumerate(FOLDS):
        positions = tuple(fold.score.nominal_start + PURGE + timedelta(minutes=5 * i)
                          for i in range(n))
        records = tuple(row(symbol=symbol, t=t, phase=fold.fit_id,
                            truth=CLASSES[(i + symbol_index + fold_index) % 3],
                            p=((0.25 + i / (20 * n), 0.30,
                                0.45 - i / (20 * n)) if unique_scores else
                               probabilities[(i * 3 + symbol_index + fold_index) % 6]))
                        for i, t in enumerate(positions)
                        for symbol_index, symbol in enumerate(SYMBOLS))
        phases.append(PhaseGrid(fold.fit_id, positions, records))
    return StageEvidence(60, "D", tuple(phases))


def timed(call, repetitions: int = 3) -> dict[str, float]:
    samples = []
    for _ in range(repetitions):
        start = time.perf_counter()
        call()
        samples.append((time.perf_counter() - start) * 1000)
    return {"median_ms": statistics.median(samples), "min_ms": min(samples),
            "max_ms": max(samples)}


def rss_bytes(*, peak: bool = False) -> int | None:
    if not hasattr(ctypes, "windll"):
        return None
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]
    value = Counters()
    value.cb = ctypes.sizeof(value)
    ctypes.windll.kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_ulong)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(value), value.cb):
        return None
    return value.PeakWorkingSetSize if peak else value.WorkingSetSize


def run(n: int, *, unique_scores: bool = False) -> dict:
    stage = fixture(n, unique_scores=unique_scores)
    rss_after_fixture = rss_bytes()
    index_time = timed(lambda: index_registered_vector(stage))
    index = index_registered_vector(stage)
    rss_after_index = rss_bytes()
    generator = _pcg64()
    draws = _draw(stage, max(2, n // 4), generator, sha256())
    result = {"positions_per_fold": n, "records": n * 20,
              "unique_scores": unique_scores,
              "origin_index": index_time,
              "draw_and_hash": timed(lambda: _draw(stage, max(2, n // 4),
                                                    _pcg64(), sha256())),
              "record_selection": timed(lambda: [
                  record for phase, positions in zip(stage.phases, index.rows)
                  for i in draws[phase.phase_id] for bucket in positions[i]
                  for record in bucket]),
              "registered_vector": timed(lambda: registered_vector_only(index, draws))}
    profile = cProfile.Profile()
    profile.enable()
    registered_vector_only(index, draws)
    profile.disable()
    stream = io.StringIO()
    pstats.Stats(profile, stream=stream).sort_stats("cumulative").print_stats(28)
    result["profile"] = stream.getvalue()
    tracemalloc.start()
    registered_vector_only(index, draws)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result["vector_peak_tracemalloc_bytes"] = peak
    tracemalloc.start()
    numeric_index = index_numeric_vector(stage)
    rss_after_numeric = rss_bytes()
    retained, index_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result["numeric_index"] = timed(lambda: index_numeric_vector(stage))
    result["numeric_vector"] = timed(lambda: numeric_vector_only(numeric_index, draws))
    result["numeric_index_tracemalloc_bytes"] = retained
    result["numeric_index_peak_tracemalloc_bytes"] = index_peak
    tracemalloc.start()
    numeric_vector_only(numeric_index, draws)
    _, numeric_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result["numeric_vector_peak_tracemalloc_bytes"] = numeric_peak
    tracemalloc.start()
    auc_index = index_auc_vector(index)
    rss_after_auc = rss_bytes()
    auc_retained, auc_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result["auc_index"] = timed(lambda: index_auc_vector(index))
    result["auc_vector"] = timed(lambda: registered_vector_only(index, draws,
                                                                  auc_index=auc_index))
    result["combined_vector"] = timed(lambda: numeric_vector_only(numeric_index, draws,
                                                                    auc_index=auc_index))
    result["auc_index_tracemalloc_bytes"] = auc_retained
    result["auc_index_peak_tracemalloc_bytes"] = auc_peak
    tracemalloc.start()
    registered_vector_only(index, draws, auc_index=auc_index)
    _, auc_vector_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    result["auc_vector_peak_tracemalloc_bytes"] = auc_vector_peak
    result["rss_bytes"] = {"fixture": rss_after_fixture, "origin_index": rss_after_index,
                           "numeric_index": rss_after_numeric, "auc_index": rss_after_auc}
    result["peak_rss_bytes"] = rss_bytes(peak=True)
    cell = [row for position in index.rows[0] for row in position[0] if row.matched]
    states = [row.prediction.calibrated for row in cell]
    labels = [row.truth.canonical_class for row in cell]
    def scalar_values():
        return ([-state.log_probabilities[CLASS_INDEX[label]]
                 for row, state, label in zip(cell, states, labels)],
                [[(state.probabilities[ci] - (label == cls)) ** 2
                  for ci, cls in enumerate(CLASSES)]
                 for row, state, label in zip(cell, states, labels)])
    losses, components = scalar_values()
    score_pairs = [(state.log_probabilities[0], label == CLASSES[0])
                   for state, label in zip(states, labels)]
    directional = [row for row in cell if row.truth.canonical_class in CLASSES[:2]]
    result["cell_parts"] = {
        "scalar_values": timed(scalar_values, 5),
        "loss_brier_aggregation": timed(lambda: (_mean(losses),
            *(_mean(component[ci] for component in components) for ci in range(3)),
            _mean(sum(component) for component in components)), 5),
        "auc_sort": timed(lambda: sorted(score_pairs, key=lambda pair: pair[0]), 5),
        "auc_total_prebuilt_pairs": timed(lambda: exact_auc(score_pairs), 5),
        "directional_side_values": timed(lambda: [side_values(state, row.truth.canonical_class)
            for row in directional for state in (row.prediction.calibrated,
                                                   row.prediction.b1, row.prediction.b3)], 5),
        "three_calibration_bins": timed(lambda: [_bins(cell, class_index=ci)
                                                  for ci in range(3)], 5),
    }
    return result


if __name__ == "__main__":
    for size in (24, 64, 128):
        print(json.dumps(run(size), indent=2))
