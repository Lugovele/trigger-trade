"""Isolated fixed-score AUC experiment for repeated origin-index draws."""

from __future__ import annotations

from array import array
from dataclasses import dataclass

from .evaluation_metrics import L, CLASSES, EvaluationRecord
from .evaluation_stage import RegisteredVectorIndex
from .source import SYMBOLS


@dataclass(frozen=True, slots=True)
class SortedAuc:
    """One immutable score ordering, using compact row indexes."""

    order: array
    scores: tuple[float, ...]
    positives: bytes
    positions: array


def sorted_auc(rows: tuple[tuple[EvaluationRecord, ...], ...], *,
               method: str, class_index: int | None) -> SortedAuc:
    scores = []
    positives = bytearray()
    positions = array("I")
    for position, bucket in enumerate(rows):
        for row in bucket:
            if not row.matched:
                continue
            truth = row.truth.canonical_class
            if class_index is None:
                if truth not in CLASSES[:2]:
                    continue
                state = row.prediction.calibrated
                score = state.log_probabilities[0] - state.log_probabilities[1]
                label = truth == L
            else:
                state = row.prediction.calibrated if method == "V1" else row.prediction.b3
                score = state.log_probabilities[class_index]
                label = truth == CLASSES[class_index]
            scores.append(score)
            positives.append(label)
            positions.append(position)
    order = array("I", sorted(range(len(scores)), key=scores.__getitem__))
    return SortedAuc(order, tuple(scores), bytes(positives), positions)


def weighted_auc(index: SortedAuc, multiplicities: list[int]) -> float | None:
    positives = negatives = 0
    for row_index in index.order:
        weight = multiplicities[index.positions[row_index]]
        if weight:
            if index.positives[row_index]:
                positives += weight
            else:
                negatives += weight
    if positives == 0 or negatives == 0:
        return None
    wins = 0.0
    lower_negatives = 0
    at = 0
    order = index.order
    while at < len(order):
        score = index.scores[order[at]]
        group_positive = group_negative = 0
        while at < len(order) and index.scores[order[at]] == score:
            row_index = order[at]
            weight = multiplicities[index.positions[row_index]]
            if index.positives[row_index]:
                group_positive += weight
            else:
                group_negative += weight
            at += 1
        if group_positive or group_negative:
            wins += group_positive * (lower_negatives + 0.5 * group_negative)
            lower_negatives += group_negative
    return wins / (positives * negatives)


@dataclass(frozen=True, slots=True)
class AucVectorIndex:
    cells: dict[tuple[str, str], dict[str, SortedAuc]]

    def values(self, phase_id: str, symbol: str, selected: tuple[int, ...],
               position_count: int) -> dict[str, float | None]:
        multiplicities = [0] * position_count
        for position in selected:
            multiplicities[position] += 1
        return {name: weighted_auc(order, multiplicities)
                for name, order in self.cells[phase_id, symbol].items()}


def index_auc_vector(index: RegisteredVectorIndex) -> AucVectorIndex:
    cells = {}
    for phase, positions in zip(index.stage.phases, index.rows):
        for symbol_index, symbol in enumerate(SYMBOLS):
            rows = tuple(position[symbol_index] for position in positions)
            orders = {f"{method}.auc.{cls}": sorted_auc(rows, method=method,
                                                           class_index=ci)
                      for method in ("V1", "B3")
                      for ci, cls in enumerate(CLASSES)}
            orders["V1.side_auc"] = sorted_auc(rows, method="V1", class_index=None)
            cells[phase.phase_id, symbol] = orders
    return AucVectorIndex(cells)
