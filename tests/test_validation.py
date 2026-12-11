from datetime import UTC, date, datetime, time, timedelta

from trading_model.validation import (
    LabelWindow,
    PurgedCPCV,
    PurgedWalkForward,
    probability_of_backtest_overfitting,
)


def calendar_fixture():
    days = tuple(date(2025, 1, day) for day in (9, 10, 13, 14, 15, 16, 20, 21, 22, 23, 24, 27))
    starts = [datetime.combine(day, time(10), UTC) for day in days]
    labels = [LabelWindow(stamp, min(stamp + timedelta(days=1), starts[-1])) for stamp in starts]
    return labels, days


def test_walk_forward_excludes_overlapping_labels():
    labels, calendar = calendar_fixture()
    folds = list(PurgedWalkForward(4, 2, embargo_sessions=0).split(labels, calendar))
    assert folds
    for fold in folds:
        assert max(labels[i].exit for i in fold.train) < min(labels[i].entry for i in fold.test)
        assert not set(fold.train).intersection(fold.test)


def test_cpcv_purges_and_uses_actual_session_embargo():
    labels, calendar = calendar_fixture()
    splitter = PurgedCPCV(4, 1, 1)
    folds = list(splitter.split(labels, calendar))
    assert len(folds) == 4
    first = folds[0]
    assert 3 not in first.train
    for fold in folds:
        for i in fold.train:
            assert all(labels[i].exit < labels[j].entry or labels[i].entry > labels[j].exit
                       for j in fold.test)
    assert len(splitter.paths(folds, labels, calendar)) == 1
    assert probability_of_backtest_overfitting([[2, 1], [1, 2]], [[1, 2], [1, 2]]) == .5
