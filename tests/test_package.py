from importlib.metadata import version

import trading_model


def test_distribution_exposes_trading_model_package():
    assert trading_model.__name__ == "trading_model"
    assert version("trading-model")
