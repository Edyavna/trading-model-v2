import io
import json
import ssl
import zipfile
from datetime import date, datetime, timedelta

import httpx
import polars as pl
import pytest

from trading_model.data_view import LOT_PATH, read_lots
from trading_model.types import MOSCOW, LotChange


@pytest.fixture
def audit():
    from scripts.collectors import check_dev_equity_lots
    return check_dev_equity_lots


def event(code="ABC", day="2021-04-01", lot=10, known="2021-03-01", number=24501):
    return LotChange(code, "TQBR", date.fromisoformat(day),
                     datetime.fromisoformat(known).replace(tzinfo=MOSCOW),
                     lot, f"https://www.moex.com/n{number}", "direct_publication")


@pytest.mark.parametrize("ticker,day,lot,source", [
    ("DSKY", "2017-02-10", 10, 15099),
    ("AFLT", "2018-11-06", 10, 21334), ("ALRS", "2018-11-06", 10, 21334),
    ("SBERP", "2018-11-06", 10, 21334), ("CHMF", "2019-09-02", 1, 24501),
    ("NMTP", "2019-09-02", 100, 24501), ("NVTK", "2019-09-02", 1, 24501),
    ("TATN", "2019-09-02", 1, 24501), ("TATNP", "2019-09-02", 1, 24501),
    ("KMAZ", "2019-09-02", 10, 24501), ("UNAC", "2019-09-02", 1000, 24501),
    ("GLTR", "2020-10-28", 10, 30782), ("MAGN", "2020-11-30", 10, 31269),
    ("SPBE", "2021-11-19", 1, 37904), ("IRKT", "2023-09-01", 100, 63464),
    ("OZON", "2025-11-11", 1, 95178),
])
def test_new_source(ticker, day, lot, source):
    first = sorted((e for e in read_lots() if e.secid == ticker), key=lambda e: e.effective)[-1] if ticker == "OZON" else next(e for e in read_lots() if e.secid == ticker)
    assert (first.effective.isoformat(), first.lot, first.source) == (day, lot, f"https://www.moex.com/n{source}")
    assert first.known.date() <= first.effective


def test_catalog_boundaries():
    rows = json.loads(LOT_PATH.read_text())["events"]
    assert {r["secid"] for r in rows} >= set("ASTR EUTR POSI SVCB UGLD WUSH YDEX IVAT OZPH GAZP".split())
    assert all(r["effective_from"] <= "2025-12-30" for r in rows)
    assert "lot_before" not in next(r for r in rows if r["secid"] == "OZON")
    assert next(r for r in rows if r["secid"] == "IRKT")["lot_before"] == 100
    for code, lots in {"GLTR": [10, 1], "SBERP": [10, 1], "VTBR": [1], "GMKN": [10], "FESH": [10]}.items():
        assert [e.lot for e in read_lots() if e.secid == code and e.evidence_tier == "direct_publication"] == lots


def test_rank_specific_pit(audit):
    frame = pl.DataFrame(dict(secid=["ABC", "ABC", "XYZ"], liquidity_rank=[45, 40, 1],
                              effective_date=["2021-04-01", "2021-05-01", "2021-05-01"]))
    events = [event(known="2021-04-02")]
    for rank, expected in [(40, {"ABC"}), (50, set())]:
        first = audit.members(frame.reverse(), rank)
        assert len(first) == 2
        assert first == audit.members(frame, rank)
        assert audit.covered(first, events) == expected
        print(rank, first, sorted(expected))
    assert not audit.covered(first, [event(day="2021-03-01"), *events])
    assert "OZON" in audit.covered({"OZON": date(2021, 4, 1)}, read_lots())


def test_minute_windows_permutation(audit):
    start = datetime(2025, 1, 3, 10, tzinfo=MOSCOW)
    stamps = [start + timedelta(minutes=i) for i in range(-1, 4)]
    frame = pl.DataFrame(dict(session_date=[start.date()] * 5, ts_utc=stamps, volume_shares=[30, 7, 9, 20, 0]))
    window = dict(start_msk=start.isoformat(), end_msk=stamps[2].isoformat(), divide={"10": ["ABC"]}, multiply={})
    for f in [frame, frame.reverse()]:
        assert audit.minute_gcd(f, "ABC", [window]) == ({start.date(): (10, 2)}, 2)
        assert audit.minute_gcd(f, "OTHER", [window]) == ({start.date(): (1, 4)}, 0)


@pytest.mark.parametrize("daily,minute", [(11, 10), (10, 11)])
def test_bad_remainder(audit, daily, minute):
    with pytest.raises(ValueError, match="remainder"):
        audit.validate_day(event(), daily, minute)


def test_gcd_jump_and_sparse_daily(audit):
    months = {"2021-04": 10, "2021-05": 1}
    assert audit.jumps(months, []) == ["2021-05"]
    assert not audit.jumps(months, [event(day="2021-05-01", lot=1)])
    assert not audit.jumps({"2021-04": 1, "2021-05": 10}, [event(day="2021-04-15")])
    audit.validate_day(event(), 390, 10)


def test_table_and_truncated_card(audit):
    e = event()
    body = "01.04.2021 Размер стандартного лота ABC ао RU0000000001 100 10"
    def handler(req):
        if req.url.host == "iss.moex.com":
            return httpx.Response(200, json={"content": {"data": [[24501, "news", "2021-02-28 15:00:00", "cut"]]}})
        return httpx.Response(200, text="для печати 28.02.2021 15:00 <b>" + body + "</b>")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        cards = audit.fetch_cards(client, [24501])
    assert audit.prove(e, cards, 100) == "RU0000000001"
    for wrong in [body.replace("ABC", "ABCD"), body.replace("100 10", "100 100"),
                  body.replace("01.04", "02.04"), "предварительные параметры " + body]:
        with pytest.raises(ValueError):
            audit.prove(e, {24501: (date(2021, 2, 28), wrong)}, 100)


def test_pair_cancellation(audit):
    e = event("IRKT", "2023-09-01", 100, "2023-08-29", 63464)
    cards = {63464: (date(2023, 8, 28), "01.09.2023 SFIN Для остальных ценных бумаг стандартный лот остаётся без изменений"),
             63388: (date(2023, 8, 24), "01.09.2023 Размер стандартного лота IRKT ПАО RU0006752979 100 10")}
    assert audit.prove(e, cards, 100) == "RU0006752979"
    for bad in [{63464: cards[63464]}, {**cards, 63464: (cards[63464][0], "01.09.2023 SFIN")}]:
        with pytest.raises(ValueError):
            audit.prove(e, bad, 100)


def test_spbe_requires_start(audit):
    e = event("SPBE", "2021-11-19", 1, "2021-11-19", 37904)
    cards = {37904: (date(2021, 11, 18), "SPBE RU000A0JQ9P9 19 ноября 2021 TQBR): 1 лот = 1 акция")}
    with pytest.raises(ValueError):
        audit.prove(e, cards, None)
    cards[37901] = (date(2021, 11, 18), "О начале торгов 19 ноября 2021 SPBE RU000A0JQ9P9")
    assert audit.prove(e, cards, None) == "RU000A0JQ9P9"


def test_endpoint_no_backfill(audit):
    assert audit.endpoint("DSKY", 10, None, {}) == "inactive"
    assert audit.endpoint("GAZP", None, 10, {}) == "unverified"
    with pytest.raises(ValueError):
        audit.endpoint("ABC", 10, 1, {})
    with pytest.raises(ValueError):
        audit.endpoint("FESH", 10, 1, {})
    cards = {104659: (date(2026, 9, 29), "01.10.2026 Размер стандартного лота FESH АО RU0008992318 10 1")}
    assert audit.endpoint("FESH", 10, 1, cards) == "post_dev"


def test_tls(audit):
    ctx = audit.context()
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED


def zipped(*lines):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        header = "dra_trade_params\n\ntradedate;trading_mode_name;currency;secid;isin;lot_size;systime\n"
        archive.writestr("a.csv", (header + "\n".join(lines)).encode("cp1251"))
    return buf.getvalue()


def test_dra_modes_count_and_isin(audit):
    row = "03.01.2025;Режим торгов «Режим основных торгов T+»;RUB;ABC;RU0000000001;10;09.01.2025 12:13:09"
    buf = zipped(row, row.replace("RUB", "USD"), row.replace("основных торгов", "РПС"))
    key = ("ABC", date(2025, 1, 3))
    records = audit.parse_archive(buf, 3, {"ABC"})
    assert records == {key: ("RU0000000001", 10)}
    assert audit.compare_dra(records, {}, {"ABC": {key[1]: (10, 1, 20, 1)}})[0] == 1
    assert audit.compare_dra({}, {}, {"ABC": {key[1]: (10, 1, 20, 1)}})[1] == {key}
    with pytest.raises(ValueError, match="count"):
        audit.parse_archive(buf, 2, {"ABC"})
    for wrong in [row.replace(";10;", ";1;"), row.replace("001;", "002;")]:
        with pytest.raises(ValueError, match="conflict"):
            audit.parse_archive(zipped(row, wrong), 2, {"ABC"})
    with pytest.raises(ValueError, match="mismatch"):
        audit.compare_dra(records, {"ABC": [event(day="2024-01-01", lot=1)]}, {})

@pytest.mark.parametrize("ticker", ["VTBR", "GAZP", "GMKN", "OZON"])
def test_missing_initial_evidence(audit, ticker):
    assert ticker in audit.covered({ticker: date(2021, 4, 1)}, read_lots())


@pytest.mark.parametrize("change", ["issue", "lot"])
def test_unexplained_dra_change(audit, change):
    one = ("RU0000000001", 1)
    two = ("RU0000000002", 1) if change == "issue" else ("RU0000000001", 10)
    with pytest.raises(ValueError, match="transition"):
        audit.compare_dra({("ABC", date(2025, 1, 4)): two, ("ABC", date(2025, 1, 3)): one}, {}, {})


def test_dra_ozon_new_issue(audit):
    old = ("US69269L1044", 1)
    new = ("RU000A10CW95", 1)
    terms = {("OZON", date(2025, 9, 26)): old, ("OZON", date(2025, 9, 27)): new}
    assert audit.compare_dra(terms, {}, {}) == (0, set())
    with pytest.raises(ValueError, match="ISIN"):
        audit.compare_dra({("OZON", date(2025, 11, 11)): old}, {"OZON": [e for e in read_lots() if e.secid == "OZON"]}, {})


def test_dra_rejects_remainder(audit):
    day = date(2025, 1, 10)
    with pytest.raises(ValueError, match="remainder"):
        audit.compare_dra({("ABC", day): ("RU0000000001", 10)}, {}, {"ABC": {day: (100, 1, 3, 5)}})


def test_pair_wrong_publication(audit):
    e = event("IRKT", "2023-09-01", 100, "2023-08-28", 63464)
    with pytest.raises(ValueError, match="publication"):
        audit.prove(e, {63464: (date(2023, 8, 28), "01.09.2023")}, 100)


def test_archive_scope(audit):
    for args in [[], ["--verify-dra"], ["--verify-dra", "--year", "2026"], ["--offline", "--verify-sources"]]:
        with pytest.raises(SystemExit) as exc:
            audit.main(args)
        assert exc.value.code == 2

def test_table_rejects_neighbor(audit):
    body = "Размер стандартного лота ABC ао RU0000000001 100 1 XYZ ао RU0000000002 100 10"
    with pytest.raises(ValueError, match="missing table"):
        audit.table(body, "ABC", 100, 10)
    assert audit.table(body, "XYZ", 100, 10) == "RU0000000002"


def test_html_row_without_isin(audit):
    def handler(req):
        if req.url.host == "iss.moex.com":
            return httpx.Response(200, json={"content": {"data": [[1, "news", "2021-02-28", ""]]}})
        return httpx.Response(200, text="28.02.2021 Размер стандартного лота "
                              "<tr><td>ABC</td></tr><tr><td>XYZ</td><td>RU0000000002 100 10</td></tr>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _, body = audit.fetch_cards(client, [1])[1]
    with pytest.raises(ValueError, match="missing table"):
        audit.table(body, "ABC", 100, 10)
    assert audit.table(body, "XYZ", 100, 10) == "RU0000000002"


def test_dra_anchor_presence_guard(audit):
    baseline = event("ABC", lot=10)
    baseline = LotChange("ABC", "TQBR", date(2021, 4, 1), datetime(2021, 3, 1, tzinfo=MOSCOW), 10, "https://iss.moex.com/iss/archives/files/stock_dra_trade_params_archive.json", "verified_stationary_baseline", "moex_dra_2025")
    audit.validate_dra_anchors({("ABC", date(2025, 1, 3)): ("RU0000000001", 10)}, {"ABC": [baseline]})
    with pytest.raises(ValueError, match="missing matching"):
        audit.validate_dra_anchors({}, {"ABC": [baseline]})
