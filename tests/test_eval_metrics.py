import pytest

from evals.metrics import pairwise_scores, threshold_sweep


def test_counts_merges_and_splits():
    # pair 0: right merge, 1: wrong merge, 2: wrong split, 3: right split
    s = pairwise_scores([True, True, False, False], [True, False, True, False])
    assert (s.tp, s.fp, s.fn) == (1, 1, 1)
    assert s.precision == 0.5
    assert s.recall == 0.5
    assert s.f1 == 0.5


def test_perfect_clustering():
    s = pairwise_scores([True, False], [True, False])
    assert (s.precision, s.recall, s.f1) == (1.0, 1.0, 1.0)


def test_nothing_grouped_gives_zero_not_a_crash():
    s = pairwise_scores([False, False], [True, False])
    assert (s.precision, s.recall, s.f1) == (0.0, 0.0, 0.0)


def test_lengths_must_match():
    with pytest.raises(ValueError):
        pairwise_scores([True], [True, False])


def test_higher_threshold_trades_recall_for_precision():
    sims = [0.9, 0.8, 0.7, 0.6]
    actual = [True, True, False, True]
    (_, low), (_, high) = threshold_sweep(sims, actual, [0.65, 0.85])
    assert (low.precision, low.recall) == (2 / 3, 2 / 3)  # 0.7 is a wrong merge
    assert (high.precision, high.recall) == (1.0, 1 / 3)  # only 0.9 grouped
