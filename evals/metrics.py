"""Pairwise precision / recall / F1 for clustering, as pure functions (no DB, easy to test).

Why pairs: a clustering is judged by asking, for each labelled pair of articles, "did the
system put them in the same event?" and comparing with a human's answer.
  precision = of the pairs the system grouped, how many really are the same event
              (low precision = different stories merged into one card)
  recall    = of the pairs that really are the same event, how many the system grouped
              (low recall = one story split across several cards)
  F1        = harmonic mean of the two; it is only high when BOTH are high.
Read later: https://nlp.stanford.edu/IR-book/html/htmledition/evaluation-of-clustering-1.html
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scores:
    precision: float
    recall: float
    f1: float
    tp: int  # grouped, and really the same event
    fp: int  # grouped, but different events (a wrong merge)
    fn: int  # not grouped, but really the same event (a wrong split)


def pairwise_scores(predicted: list[bool], actual: list[bool]) -> Scores:
    """predicted[i] = system grouped pair i; actual[i] = the human label says same event."""
    if len(predicted) != len(actual):
        raise ValueError("predicted and actual must be the same length")
    tp = sum(p and a for p, a in zip(predicted, actual, strict=True))
    fp = sum(p and not a for p, a in zip(predicted, actual, strict=True))
    fn = sum(a and not p for p, a in zip(predicted, actual, strict=True))
    # 0/0 is reported as 0.0 (the same convention as scikit-learn's default).
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return Scores(precision, recall, f1, tp, fp, fn)


def threshold_sweep(
    similarities: list[float], actual: list[bool], thresholds: list[float]
) -> list[tuple[float, Scores]]:
    """Scores for "group a pair when its cosine similarity >= t", for each threshold t."""
    return [(t, pairwise_scores([s >= t for s in similarities], actual)) for t in thresholds]
