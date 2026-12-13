import importlib
from pathlib import Path

import pytest


@pytest.mark.parametrize(("status", "dsr", "passes"), [
    ("stage2_passed", 0.649, False),
    ("stage2_passed", 0.65, True),
    ("stage3_passed", 0.899, False),
    ("stage3_passed", 0.90, True),
    ("stage4_passed", 0.899, False),
    ("stage4_passed", 0.90, True),
])
def test_dsr_promotion_boundary(monkeypatch, status, dsr, passes):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    governance = importlib.import_module("check_governance")
    prereg = "\n".join(f"- {key}: specified" for key in governance.PREREGISTRATION)
    card = f"""## Status
- Status: {status}
- N_trials: 1
- Maker: researcher
## Pre-Registration
{prereg}
## Critic Sign-Off
- Critic: reviewer
- Review reference: evidence
- Verdict: pass
## Validation
- Lookahead: pass
- PSR: 0.90
- DSR: {dsr}
"""
    assert (not list(governance.check_card(card, 1))) == passes


def test_windows_card_matches_lf(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    governance = importlib.import_module("check_governance")
    prereg = "\n".join(f"- {key}: specified" for key in governance.PREREGISTRATION)
    card = f"## Status\n- Status: draft\n- N_trials: 1\n## Pre-Registration\n{prereg}\n"
    windows = card.replace("\n", "\r\n")
    assert governance.fields_in(windows, "Status")["N_trials"] == "1"
    assert list(governance.check_card(windows, 1)) == list(governance.check_card(card, 1)) == []
    assert list(governance.check_card(windows, 2)) == ["N_trials does not match recorded evaluations"]
