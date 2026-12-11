"""A new experiment provides a preregistered strategy and causal labelled folds."""
from trading_model.experiment import ExperimentConfig, manifest_hash, run_experiment
from trading_model.validation import PurgedWalkForward


def evaluate_fold(*, run_id, hypothesis, factory, instruments, datasets, labels,
                  calendar, engine, train_sessions, test_sessions, fold_number,
                  cutoffs, seed, n_trials, n_eff, trial_sharpe_std_daily,
                  git_sha=None):
    """Factory receives training indices and the seed and returns a fresh-instance factory.

    datasets receives test indices and supplies the evaluation dataset (including
    causal warmup). The registered strategy must suppress entries during warmup.
    """
    splitter = PurgedWalkForward(train_sessions, test_sessions)
    fold = list(splitter.split(labels, calendar))[fold_number]
    test_slices = datasets(fold.test)
    config = ExperimentConfig(
        run_id, engine=engine, hypothesis=hypothesis, seed=seed, n_trials=n_trials,
        n_eff=n_eff, trial_sharpe_std_daily=trial_sharpe_std_daily,
        git_sha=git_sha, data_manifest_sha256=manifest_hash(),
    )
    return run_experiment(config, factory(fold.train, seed), test_slices, instruments, cutoffs=cutoffs)
