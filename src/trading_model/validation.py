"""Purged temporal splits using actual exchange session dates."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from itertools import combinations

import numpy as np

from .types import MOSCOW


@dataclass(frozen=True)
class LabelWindow:
    entry: datetime
    exit: datetime

    def __post_init__(self):
        if self.entry.utcoffset() is None or self.exit.utcoffset() is None or self.exit < self.entry:
            raise ValueError("Invalid label interval")

    @property
    def session(self):
        return self.entry.astimezone(MOSCOW).date()


@dataclass(frozen=True)
class Fold:
    train: tuple[int, ...]
    test: tuple[int, ...]
    groups: tuple[int, ...] = ()


def _calendar(sessions, labels):
    result = tuple(sessions)
    if not result or tuple(sorted(set(result))) != result or not set(row.session for row in labels) <= set(result):
        raise ValueError("Expected complete, increasing trading calendar")
    return result


@dataclass(frozen=True)
class PurgedWalkForward:
    train_sessions: int
    test_sessions: int
    embargo_sessions: int = 1
    rolling: bool = False
    max_label_horizon: int | None = None

    def split(self, labels, sessions):
        calendar = _calendar(sessions, labels)
        if self.train_sessions < 1 or self.test_sessions < 1 or self.embargo_sessions < 0:
            raise ValueError("Invalid walk-forward size")
        _check_horizon(labels, calendar, self.max_label_horizon)
        for start in range(self.train_sessions + self.embargo_sessions,
                           len(calendar) - self.test_sessions + 1, self.test_sessions):
            end = start + self.test_sessions
            train_end = start - self.embargo_sessions
            train_start = train_end - self.train_sessions if self.rolling else 0
            train_days = set(calendar[train_start:train_end])
            test_days = set(calendar[start:end])
            test = tuple(i for i, row in enumerate(labels) if row.session in test_days)
            if not test:
                continue
            first = min(labels[i].entry for i in test)
            train = tuple(i for i, row in enumerate(labels) if row.session in train_days and row.exit < first)
            if train:
                yield Fold(train, test)


@dataclass(frozen=True)
class PurgedCPCV:
    n_groups: int
    test_groups: int = 2
    embargo_sessions: int = 1
    max_label_horizon: int | None = None

    def split(self, labels, sessions):
        calendar = _calendar(sessions, labels)
        if not 1 <= self.test_groups < self.n_groups <= len(calendar) or self.embargo_sessions < 0:
            raise ValueError("Invalid CPCV group sizes")
        _check_horizon(labels, calendar, self.max_label_horizon)
        blocks = [tuple(block) for block in np.array_split(np.array(calendar), self.n_groups)]
        dates = [set(block) for block in blocks]
        normalized = [row.session for row in labels]
        for chosen in combinations(range(self.n_groups), self.test_groups):
            test_set = set().union(*(dates[group] for group in chosen))
            test = tuple(i for i, day in enumerate(normalized) if day in test_set)
            if not test:
                continue
            forbidden = set(test_set)
            windows = []
            for group in chosen:
                block = dates[group]
                selected = [labels[i] for i in test if normalized[i] in block]
                if not selected:
                    continue
                start = min(row.entry for row in selected)
                end = max(row.exit for row in selected)
                windows.append((start, end))
                end_index = bisect_right(calendar, max(max(block), end.astimezone(MOSCOW).date()))
                forbidden.update(calendar[end_index:end_index + self.embargo_sessions])
            train = tuple(i for i, row in enumerate(labels)
                          if row.session not in forbidden
                          and all(row.exit < start or row.entry > end for start, end in windows))
            yield Fold(train, test, chosen)

    def paths(self, folds, labels, sessions):
        """One OOS prediction per calendar group in each assembled path."""
        calendar = _calendar(sessions, labels)
        blocks = [set(block) for block in np.array_split(np.array(calendar), self.n_groups)]
        expected = set(combinations(range(self.n_groups), self.test_groups))
        indexed = {}
        for fold_index, fold in enumerate(folds):
            if fold.groups not in expected or fold.groups in indexed:
                raise ValueError(f"CPCV invalid or duplicate combination: {fold.groups}")
            indexed[fold.groups] = (fold_index, fold)
        missing = sorted(expected - indexed.keys())
        if missing:
            raise ValueError(f"CPCV missing combinations: {missing}")
        per_group = [[] for _ in blocks]
        for groups, (fold_index, fold) in sorted(indexed.items()):
            if not fold.train or not fold.test:
                raise ValueError(f"CPCV combination {groups}: empty train or test")
            if any(not 0 <= i < len(labels) for i in (*fold.train, *fold.test)):
                raise ValueError(f"CPCV combination {groups}: label index out of bounds")
            for group in groups:
                subset = tuple(i for i in fold.test if labels[i].session in blocks[group])
                if not subset:
                    raise ValueError(f"CPCV combination {groups}: empty test segment for group {group}")
                per_group[group].append((fold_index, subset))
        return tuple(zip(*per_group, strict=True))


def _check_horizon(labels, sessions: tuple[date, ...], limit):
    if limit is None:
        return
    if limit < 0 or any(bisect_left(sessions, row.exit.astimezone(MOSCOW).date())
                        - bisect_left(sessions, row.session) > limit for row in labels):
        raise ValueError("Label exceeds configured trading-session horizon")


def probability_of_backtest_overfitting(train_scores, test_scores):
    """Fraction of in-sample winners ranking below the OOS midpoint."""
    train, test = np.asarray(train_scores), np.asarray(test_scores)
    if (train.shape != test.shape or train.ndim != 2 or train.shape[1] < 2 or len(train) == 0
            or not np.isfinite(train).all() or not np.isfinite(test).all()):
        raise ValueError("Expected equal finite fold × strategy matrices")
    failures = []
    for insample, outsample in zip(train, test, strict=True):
        winner = outsample[int(np.argmax(insample))]
        rank = (np.count_nonzero(outsample < winner) + .5 * np.count_nonzero(outsample == winner))
        failures.append(rank < len(outsample) / 2)
    return float(np.mean(failures))
