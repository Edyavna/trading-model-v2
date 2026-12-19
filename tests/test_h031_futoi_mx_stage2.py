import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import polars as pl
import pytest
from test_opening_execution import A, B, at, bar, sample

from experiments import h031_futoi_mx_stage2 as h
from scripts.sync_registry import snapshot
from trading_model.types import CashFundQuote

D = [at(i - 2).date() for i in range(94)]
START = D[62]
BOUNDARY = D[52]


def positions(reverse=False):
    rows = []
    for i, d in enumerate(D):
        pos = i - 50
        if reverse and i >= 62:
            pos = -pos
        for g in ("YUR", "FIZ"):
            rows.append(
                dict(
                    ticker="MX",
                    trade_session_date=str(d),
                    tradedate=str(d),
                    tradetime="21:00:00",
                    systime=str(d) + " 23:59:59",
                    clgroup=g,
                    pos=pos if g == "YUR" else -pos,
                    pos_long=50,
                )
            )
    return rows


def dataset(rank=None):
    ds = sample()
    ticks = (A, B)
    days = D[62:]
    return replace(
        ds,
        business_days=tuple(D),
        rates=((D[0], 0.1),),
        bars=tuple(
            bar(t, i, 105 if i >= 75 else 100, hour=23) for i in range(60, 92) for t in ticks
        ),
        openings=tuple(
            replace(
                ds.openings[0],
                day=d,
                signal_ts=at(i - 1, 23),
                ranking=rank({}, D, i + 2, ticks) if rank else ticks,
                prior={t: (100, 1e9) for t in ticks},
                quotes=tuple(bar(t, i) for t in ticks),
            )
            for i, d in enumerate(days, 60)
        ),
        cash_fund_quotes=tuple(CashFundQuote(d, 100, 1000000) for d in days),
    )


def test_top10():
    names = tuple(f"S{i:02}" for i in range(12))
    values = {(t, d): 10 for t in names for d in D}
    assert h.top10(D, 62, names[::-1], values, BOUNDARY) == names[:10]
    for d in D[62:]:
        values[names[-1], d] = 1e12
    assert h.top10(D, 62, names, values, BOUNDARY) == names[:10]
    for d in D[42:62]:
        values["TCSG", d] = 12 if d < BOUNDARY else 0
        values["T", d] = 12 if d >= BOUNDARY else 0
    assert h.top10(D, 62, ("T", A, names[0]), values, BOUNDARY) == ("T", names[0])
    assert h.top10(D, 52, ("TCSG",), values, BOUNDARY) == ("TCSG",)
    assert h.top10(D, 62, (A,), {(A, d): 1 for d in D[53:62]}, BOUNDARY) == ()
    print("ranking", h.top10(D, 62, ("T", A, names[0]), values, BOUNDARY))


def test_signal_prefix():
    rows = positions()
    flags, details = h.regimes(D, [START, D[72]], rows)
    changed, _ = h.regimes(D, [START, D[72]], positions(True)[::-1])
    assert flags == {START: True, D[72]: True} and changed == {START: True, D[72]: False}
    assert details[str(START)]["certified"]
    flat = [dict(x, pos={str(D[42]): 1, str(D[43]): -1}.get(x["tradedate"], 0)) for x in rows]
    flags0, details0 = h.regimes(D, [START], flat)
    assert details0[str(START)]["z_mx"] == 0 and flags0[START] is False
    assert h.regimes(D, [D[19]], rows)[0][D[19]] is False
    for bad in (
        [x for x in rows if x["tradedate"] != str(D[60])],
        [dict(x, pos=0) for x in rows],
        [dict(x, pos=-x["pos"]) for x in rows],
        [dict(x, tradedate=str(START)) if x["tradedate"] == str(D[61]) else x for x in rows],
    ):
        assert h.regimes(D, [START], bad)[0][START] is False
    late = [
        dict(x, systime=str(START) + " 00:00:00") if x["tradedate"] == str(D[61]) else x
        for x in rows
    ]
    assert not h.regimes(D, [START], late)[1][str(START)]["certified"]

    def prefix(f):
        return [r for r in h.run_path(dataset(), False, f).fills if r[0].date() < D[72]]

    assert prefix(flags) and prefix(flags) == prefix(changed)


def test_diagnostics():
    ds = dataset()
    plan = ds.openings[0]
    limited = replace(
        plan,
        prior={A: (100, 100000), B: (100, 1e9)},
        quotes=(plan.quotes[0], replace(plan.quotes[1], volume=0)),
    )
    tight = replace(ds, openings=(limited, *ds.openings[1:]))
    assert h.run_path(tight, False, {START: True}).terminal_positions[A]["quantity"] == 19
    limited = replace(limited, prior={A: (100, 101000), B: (100, 1e9)})
    ds = replace(ds, openings=(limited, *ds.openings[1:]))
    row, _ = h.trajectory(ds, False, {START: True}, START, set(), [])
    assert row["skip_counts"]["missing_open"] == 1
    assert row["skip_counts"]["participation_or_lot"] == 1
    assert row["fills_count"] == row["liquidity_clipped_orders"] == 1
    assert row["clipped_ratio"] == 1 and row["zero_volume_fills"] == 0
    assert row["terminal_positions"][A]["quantity"] == 20
    assert row["certified_2025"] == pytest.approx(row["total"])
    print("limited", row["skip_counts"], row["clipped_ratio"])
    off, _ = h.trajectory(ds, False, {START: False}, None, set(), [])
    assert off["fills_count"] == 0 and off["clipped_ratio"] is None
    assert off["certified_2025"] is None
    assert (
        h.expiration_switches(
            {
                date(2025, 3, i): flag
                for i, flag in [(1, False), (18, True), (22, False), (23, True)]
            }
        )
        == 2
    )


def test_audit():
    key = ("2022-10-10", "GAZP")
    entry = dict(day=key[0], secid=key[1], valid=False, ex_div_amount=51.03)
    bad = dict(entry, secid=A)
    assert h.audit([bad], set(), [], set()) == [bad]
    assert h.audit([entry], {key[0]}, [key], set()) == [entry]
    for events, skips, fills in [
        ([bad], [], set()),
        ([dict(entry, ex_div_amount=51.04)], [], set()),
        ([], [key], set()),
        ([entry], [(key[0], B)], set()),
        ([entry], [], {key}),
        ([dict(entry, day="2022-10-11")], [], set()),
    ]:
        with pytest.raises(ValueError, match="Unresolved archive price scale"):
            h.audit(events, {key[0], "2022-10-11"}, skips, fills)


def test_decision():
    assert h.decision_status(0, [0, -1], 1, [0, 0], 0.1, 0.2, [1, 1]) == "stop"
    assert h.decision_status(1, [0, 0], 1, [0, 0], 0.1, 0.2, [1, 1]) == "require_forward_protocol"
    for stress, dd, lower in [(0, 0.1, [1, 1]), (1, 0.2, [1, 1]), (1, 0.1, [0, 1]), (1, 0.1, [])]:
        assert h.decision_status(1, [0, 0], stress, [0, 0], dd, 0.2, lower) == "inconclusive"


def test_cli(monkeypatch, capsys):
    with TemporaryDirectory(dir=Path.cwd()) as temp, monkeypatch.context() as m:
        root = Path(temp)
        m.chdir(root)
        folder = root / "data" / "processed"
        folder.mkdir(parents=True)
        m.setattr(h, "ticker_switch", lambda: dict(effective_date=str(BOUNDARY)))

        def loader(rank, *, daily_lqdt):
            assert daily_lqdt
            ds = dataset(rank)
            assert ds.openings[0].ranking == (B, A)
            return ds, {d: (100, 100) for d in D}

        m.setattr(h, "load_opening_dev", loader)
        pl.DataFrame(
            [dict(secid=t, tradedate=str(d), value=v) for d in D for t, v in ((A, 1), (B, 2))]
        ).write_parquet(folder / "stocks_daily.parquet")
        results = []
        for reverse in [False, True]:
            pl.DataFrame(positions(reverse)).write_parquet(folder / "futoi_daily.parquet")
            run = "h031-20251230-" + str(reverse)
            h.main([run])
            output = capsys.readouterr()
            assert "manifest" in output.err
            r = json.loads((root / "artifacts" / "runs" / run / "report.json").read_text("utf8"))
            assert json.loads(output.out) == r
            assert r["results"]["H-031"] == dict(status=r["status"], evaluated=True)
            assert r["certified_start"] == str(START)
            for case in ("base", "stress"):
                assert set(r[case]["intervals"]["control_equities"]) == {"10", "20", "40"}
                assert r[case]["control_lqdt"]["fills_count"] == 0
            results.append(r)
        a, b = [r["base"]["candidate"] for r in results]
        print("synthetic switches and total", a["switches"], a["total"], b["switches"], b["total"])
        assert a["switches"] == 0 and b["switches"] > 0
        assert abs(a["total"] - b["total"]) > 0.01
        assert snapshot(root)[1:] == (2, 2)
        assert results[0]["base"]["candidate"]["total"] > results[0]["stress"]["candidate"]["total"]
        assert results[0]["MCFTR"] == 0 and results[0]["RUSFAR"] == pytest.approx(
            (1 + 0.1 / 365) ** 31 - 1
        )
        assert len(results[0]["decisions"]) == 4
        with pytest.raises(FileExistsError):
            h.main([run])
        with pytest.raises(ValueError):
            h.main(["h031-20250229-bad"])

        def invalid(rank, *, daily_lqdt):
            ds, prices = loader(rank, daily_lqdt=daily_lqdt)
            return replace(ds, opening_audit=(dict(day=str(START), secid=A, valid=False),)), prices

        m.setattr(h, "load_opening_dev", invalid)
        with pytest.raises(ValueError, match="Unresolved archive price scale"):
            h.main(["h031-20251230-invalid"])
        assert not (root / "artifacts/runs/h031-20251230-invalid/report.json").exists()


def test_gap_execution():
    from test_opening_execution import event

    from trading_model.types import Dividend

    day = date(2022, 10, 10)
    i = (day - at(0).date()).days
    t = "GAZP"
    ds = sample()
    plan = replace(
        ds.openings[0],
        day=day,
        signal_ts=at(i - 1, 23),
        ranking=(t,),
        prior={t: (195.15, 1e9)},
        quotes=(bar(t, i, 181.26),),
    )
    lot = replace(event(t), effective=at(i - 2).date(), known=at(i - 3))
    ds = replace(
        ds,
        bars=(bar(t, i, 163.89, hour=23),),
        openings=(plan,),
        business_days=(day,),
        rates=((at(i - 1).date(), 0.0),),
        universes=(
            replace(ds.universes[0], effective=at(i - 2).date(), known=at(i - 2), tickers=(t,)),
        ),
        dividends=(Dividend(t, day, at(i - 1), 51.03),),
        equity_lot_required=(t,),
        lot_changes=(lot,),
    )
    days, skips = set(), []
    row, _ = h.trajectory(ds, False, {day: True}, None, days, skips)
    entry = dict(day=str(day), secid=t, valid=False, ex_div_amount=51.03)
    assert row["skip_counts"]["price_scale"] == 1 and not row["fills"]
    assert skips == [(str(day), t)]
    assert h.audit([entry], days, skips, set()) == [entry]
    print("synthetic GAZP", row["skips"])


def test_delayed_and_liquidity():
    ds = dataset()
    flags = {START: False, D[72]: True}
    days = set()
    row, _ = h.trajectory(ds, False, flags, D[72], days, [])
    assert row["delay_sessions"] == 1 and days == {str(D[73])}
    assert row["certified_2025"] == pytest.approx(
        row["daily"][-1]["equity"] / row["daily"][9]["equity"] - 1
    )
    with pytest.raises(ValueError, match="Unresolved archive price scale"):
        h.audit([dict(day=str(D[73]), valid=False, secid=A)], days, [], set())
    counts = []
    for v in (0, 100):
        values = {(t, d): amount for t, amount in ((A, v), (B, 10)) for d in D}
        tilted = dataset(lambda _, cal, i, m, values=values: h.top10(cal, i, m, values, BOUNDARY))
        counts.append(len(h.run_path(tilted, False, flags).fills))
    print("turnover A 0/100 fills", counts)
    assert counts == [1, 2]


@pytest.mark.parametrize(
    ("stress", "fee", "half"), [(False, 0.0004, 0.0008), (True, 0.0006, 0.0016)]
)
def test_year_transition_costs(stress, fee, half):
    ds = dataset()
    shift = timedelta(days=30)

    def earlier(q):
        return replace(q, start=q.start - shift, end=q.end - shift)

    plans = tuple(
        replace(
            p,
            day=p.day - shift,
            signal_ts=p.signal_ts - shift,
            quotes=tuple(map(earlier, p.quotes)),
        )
        for p in ds.openings
    )
    ds = replace(
        ds,
        bars=tuple(map(earlier, ds.bars)),
        openings=plans,
        cash_fund_quotes=tuple(replace(q, day=q.day - shift) for q in ds.cash_fund_quotes),
    )
    assert plans[4].day == date(2024, 12, 31)
    row, _ = h.trajectory(
        ds, stress, {plans[0].day: False, plans[10].day: True}, plans[10].day, set(), []
    )
    assert row["shares"] == {"RISK_OFF": 10 / 32, "TRANSITION": 1 / 32, "RISK_ON": 21 / 32}
    assert sum(row["shares"].values()) == 1
    end24 = row["daily"][4]["equity"]
    end25 = row["daily"][-1]["equity"]
    assert row["annual"] == pytest.approx({"2024": end24 / 1e6 - 1, "2025": end25 / end24 - 1})
    assert row["switches"] == row["delay_sessions"] == 1
    shares = sum(f["qty"] for f in row["fills"])
    assert shares > 0 and row["fills_count"] == 2
    assert row["turnover_rub"] == pytest.approx(shares * 100 * (1 + half))
    assert row["commission_rub"] == pytest.approx(shares * 100 * (1 + half) * fee)
    assert row["spread_rub"] == pytest.approx(shares * 100 * half)
    fund_fees = sum(
        abs(amount) * fee / (1 + fee if reason == "lqdt_buy" else 1 - fee)
        for _, _, reason, amount in row["cashflows"]
        if reason.startswith("lqdt_")
    )
    assert fund_fees > 0 and row["lqdt_fees_rub"] == pytest.approx(fund_fees)
    print("annual,shares,fees", row["annual"], row["shares"], row["commission_rub"], fund_fees)
