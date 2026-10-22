"""Optional precomputed-scalar oracle experiment for registered Bootstrap draws.

This module is deliberately separate from the production evaluator. Its index
contains no sampled records; selected origin indexes retain their original order.
"""

from __future__ import annotations

from dataclasses import dataclass
from array import array
from typing import Mapping

from .evaluation_metrics import (
    L, S, CLASSES, CLASS_INDEX, CalibrationBin, CellMetrics, EvaluationRecord,
    _mean, exact_auc, fixed_bin, side_values,
)
from .evaluation_stage import StageEvidence, _aggregate, _reaggregate, _registered
from .source import SYMBOLS


@dataclass(frozen=True, slots=True)
class NumericRecord:
    truth: str
    calibrated_hard: str
    directional: bool
    data: memoryview  # Read-only doubles backed by immutable bytes.
                      # 3 losses, 9 Brier, 6 scores, 3 side LL, 3 errors,
                      # 1 side score, 3 bin probabilities, 3 outcomes, 3 bin ids.


def _numeric_record(row: EvaluationRecord) -> NumericRecord | None:
    if not row.matched:
        return None
    prediction = row.prediction
    truth = row.truth.canonical_class
    states = (prediction.calibrated, prediction.b1, prediction.b3)
    losses = [-state.log_probabilities[CLASS_INDEX[truth]] for state in states]
    briers = [(state.probabilities[ci] - (truth == cls)) ** 2
              for state in states for ci, cls in enumerate(CLASSES)]
    directional = truth in (L, S)
    sides = ([side_values(state, truth) for state in states]
             if directional else None)
    probabilities = prediction.calibrated.probabilities
    data = array("d", [*losses, *briers,
                       *prediction.calibrated.log_probabilities,
                       *prediction.b3.log_probabilities,
                       *((piece[0] for piece in sides) if sides else (0.0,) * 3),
                       *((float(piece[2] != truth) for piece in sides) if sides else (0.0,) * 3),
                       sides[0][3] if sides else 0.0,
                       *probabilities,
                       *(float(truth == cls) for cls in CLASSES),
                       *(fixed_bin(value) for value in probabilities)])
    return NumericRecord(truth, prediction.calibrated.hard_class, directional,
                         memoryview(data.tobytes()).cast("d"))


@dataclass(frozen=True, slots=True)
class NumericVectorIndex:
    stage: StageEvidence
    rows: tuple[tuple[tuple[tuple[NumericRecord, ...], ...], ...], ...]


def index_numeric_vector(stage: StageEvidence) -> NumericVectorIndex:
    if stage.contract_mode == "REGISTERED" and not stage.registered_grid_complete:
        raise ValueError("registered stage grid incomplete")
    indexed = []
    for phase in stage.phases:
        positions = {position: i for i, position in enumerate(phase.positions)}
        buckets = [[[] for _ in SYMBOLS] for _ in phase.positions]
        for row in phase.records:
            value = _numeric_record(row)
            if value is not None:
                buckets[positions[row.prediction.prediction_origin]][
                    SYMBOLS.index(row.prediction.physical_symbol)].append(value)
        indexed.append(tuple(tuple(tuple(bucket) for bucket in position) for position in buckets))
    return NumericVectorIndex(stage, tuple(indexed))


def _numeric_bins(rows: list[NumericRecord], ci: int) -> tuple[CalibrationBin, ...]:
    groups: list[list[tuple[float, float]]] = [[] for _ in range(10)]
    for row in rows:
        groups[int(row.data[31 + ci])].append((row.data[25 + ci], row.data[28 + ci]))
    output = []
    for group in groups:
        if not group:
            output.append(CalibrationBin(0, None, None, None))
        else:
            mp = sum(p for p, _ in group) / len(group)
            my = sum(y for _, y in group) / len(group)
            output.append(CalibrationBin(len(group), mp, my, mp - my))
    return tuple(output)


def cell_numeric_metrics(records, *, cached_aucs: dict[str, float | None] | None = None) -> CellMetrics:
    rows = list(records)
    values: dict[str, float | None] = {}
    if not rows:
        return CellMetrics(0, values, {}, {}, (), 0, None, None)
    for mi, method in enumerate(("V1", "B1", "B3")):
        losses = [row.data[mi] for row in rows]
        values[f"{method}.ll"] = _mean(losses)
        components = [tuple(row.data[3 + 3 * mi:6 + 3 * mi]) for row in rows]
        for ci, cls in enumerate(CLASSES):
            values[f"{method}.bs.{cls}"] = _mean(component[ci] for component in components)
        values[f"{method}.bs"] = _mean(sum(component) for component in components)
        if method in {"V1", "B3"}:
            score_index = 0 if method == "V1" else 1
            for ci, cls in enumerate(CLASSES):
                name = f"{method}.auc.{cls}"
                if cached_aucs is None:
                    scores = [(row.data[12 + 3 * score_index + ci], row.truth == cls)
                              for row in rows]
                    values[name] = exact_auc(scores)
                else:
                    values[name] = cached_aucs[name]
            values[f"{method}.macro_auc"] = _mean(values[f"{method}.auc.{cls}"] for cls in CLASSES)
    directional = [row for row in rows if row.directional]
    for mi, method in enumerate(("V1", "B1", "B3")):
        values[f"{method}.side_ll"] = _mean(row.data[18 + mi] for row in directional)
        if method in {"V1", "B3"}:
            values[f"{method}.side_error"] = _mean(row.data[21 + mi] for row in directional)
        if method == "V1":
            values[f"{method}.side_auc"] = (
                exact_auc((row.data[24], row.truth == L) for row in directional)
                if cached_aucs is None else cached_aucs[f"{method}.side_auc"])
    for baseline in ("B1", "B3"):
        for metric in ("ll", "bs", "side_ll"):
            a, b = values[f"{baseline}.{metric}"], values[f"V1.{metric}"]
            values[f"delta_{metric}.{baseline}"] = a - b if a is not None and b is not None else None
        for cls in CLASSES:
            values[f"delta_bs.{baseline}.{cls}"] = (
                values[f"{baseline}.bs.{cls}"] - values[f"V1.bs.{cls}"])
    values["delta_macro_auc.B3"] = (values["V1.macro_auc"] - values["B3.macro_auc"]
                                      if values["V1.macro_auc"] is not None and
                                      values["B3.macro_auc"] is not None else None)
    for cls in CLASSES:
        values[f"auc_excess.{cls}"] = (values[f"V1.auc.{cls}"] - 0.5
                                        if values[f"V1.auc.{cls}"] is not None else None)
    values["side_auc_excess"] = (values["V1.side_auc"] - 0.5
                                  if values["V1.side_auc"] is not None else None)
    values["forced_side_benefit"] = (values["B3.side_error"] - values["V1.side_error"]
                                      if directional else None)
    selected = [row for row in directional if row.calibrated_hard in (L, S)]
    selected_benefits = [row.data[23] - float(row.calibrated_hard != row.truth)
                         for row in directional
                         if row.calibrated_hard in (L, S)]
    values["selected_incidence_benefit"] = (sum(selected_benefits) / len(directional)
                                               if directional else None)
    bins = {cls: _numeric_bins(rows, ci) for ci, cls in enumerate(CLASSES)}
    r = 0.0
    for cls in CLASSES:
        r += sum(b.count / len(rows) * b.signed_residual ** 2 for b in bins[cls] if b.count)
    for baseline in ("B1", "B3"):
        values[f"gamma.{baseline}"] = values[f"delta_bs.{baseline}"] - r
    return CellMetrics(len(rows), values, {}, {}, (), len(selected),
                       len(selected) / len(directional) if directional else None,
                       _mean(selected_benefits) if selected else None)


def numeric_vector_only(index: NumericVectorIndex,
                        draws: Mapping[str, tuple[int, ...]], *,
                        auc_index=None) -> dict[str, float | None]:
    stage = index.stage
    cells = {}
    for phase, positions in zip(stage.phases, index.rows):
        selected = draws[phase.phase_id]
        if any(not 0 <= i < len(positions) for i in selected):
            raise ValueError("draw index outside scheduled grid")
        for symbol_index, symbol in enumerate(SYMBOLS):
            cached = (auc_index.values(phase.phase_id, symbol, selected, len(positions))
                      if auc_index is not None else None)
            cells[phase.phase_id, symbol] = cell_numeric_metrics(
                (row for i in selected for row in positions[i][symbol_index]),
                cached_aucs=cached)
    phase_ids = tuple(phase.phase_id for phase in stage.phases)
    by_phase = {phase_id: _aggregate([cells[phase_id, symbol] for symbol in SYMBOLS])
                for phase_id in phase_ids}
    by_symbol = {symbol: _aggregate([cells[phase_id, symbol] for phase_id in phase_ids])
                 for symbol in SYMBOLS}
    aggregate = _reaggregate(cells, phase_ids)
    return _registered(aggregate, by_phase, by_symbol, stage.stage)
