"""Purged walk-forward folds.

A label that spans ``horizon`` bars must not leak across a train/test boundary,
and consecutive test blocks must be separated by an embargo. This module makes
both properties mechanically checkable instead of a comment in a notebook.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Fold:
    fold: int
    train_start: int
    train_end: int  # exclusive; purge = horizon bars before test_start
    test_start: int  # inclusive
    test_end: int  # exclusive
    embargo_start: int
    embargo_end: int  # exclusive

    @property
    def test_indices(self) -> range:
        return range(self.test_start, self.test_end)


def make_folds(
    n_bars: int,
    n_folds: int = 4,
    horizon: int = 24,
    min_train: int = 200,
    min_test: int = 24,
) -> list[Fold]:
    """Build contiguous, purged, embargoed out-of-sample blocks.

    Raises ValueError when the requested fold geometry is impossible rather
    than silently producing overlapping or empty test sets.
    """
    if n_folds < 1 or horizon < 0:
        raise ValueError("n_folds must be >= 1 and horizon >= 0")
    if n_bars < min_train + min_test:
        raise ValueError(f"need at least {min_train + min_test} bars, got {n_bars}")

    budget = n_bars - min_train
    block = max(min_test, budget // n_folds)
    folds: list[Fold] = []
    cursor = min_train
    while len(folds) < n_folds:
        test_start = cursor
        if test_start >= n_bars - min_test:
            break
        test_end = min(test_start + block, n_bars)
        if test_end - test_start < min_test:
            break
        train_end = max(0, test_start - horizon)  # purge label overlap
        embargo_end = min(n_bars, test_end + horizon)
        folds.append(
            Fold(
                fold=len(folds) + 1,
                train_start=0,
                train_end=train_end,
                test_start=test_start,
                test_end=test_end,
                embargo_start=test_end,
                embargo_end=embargo_end,
            )
        )
        cursor = embargo_end

    if not folds:
        raise ValueError("fold geometry produced no usable test segments")
    validate_folds(folds, horizon)
    return folds


def validate_folds(folds: list[Fold], horizon: int) -> None:
    """Fail loudly on leakage, overlap or empty folds."""
    for i, f in enumerate(folds):
        assert f.test_end > f.test_start, f"fold {f.fold} has empty test set"
        assert f.train_end <= f.test_start - horizon or horizon == 0, (
            f"fold {f.fold}: purge violated (train_end={f.train_end}, test_start={f.test_start})"
        )
        assert f.embargo_start == f.test_end, f"fold {f.fold}: embargo must start at test_end"
        if i:
            prev = folds[i - 1]
            assert f.test_start >= prev.embargo_end, (
                f"fold {f.fold}: overlaps or touches the previous fold's embargo"
            )


def test_bar_count(folds: list[Fold]) -> int:
    return sum(f.test_end - f.test_start for f in folds)
