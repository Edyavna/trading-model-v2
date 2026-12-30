import polars as pl
import pytest

from scripts.collectors import download_dev_markets as m


def quote(**changes):
    row = dict(secid="SBMX", boardid="TQTF", tradedate="2025-12-30", open=1, high=2,
               low=1, close=2, volume=10, value=20, numtrades=2)
    return row | changes


def test_board():
    a, b = quote(), quote(boardid="TQBR", value=21)
    for rows in ([a, b], [b, a]):
        assert m.select_quotes(rows)[0]["boardid"] == "TQBR"
    assert m.select_quotes([b, quote(value=21)])[0]["boardid"] == "TQTF"
    assert not m.select_quotes([quote(open=None, high=None, low=None, close=None,
                                      value=0, volume=0, numtrades=0)])
    with pytest.raises(ValueError):
        m.select_quotes([a, a])


@pytest.mark.parametrize("changes", [dict(close=None), dict(close=0), dict(high=float("inf")),
                                     dict(tradedate="2026-01-01"), dict(boardid="OTHER")])
def test_bad_quote(changes):
    with pytest.raises(ValueError):
        m.select_quotes([quote(**changes)])


def test_pages():
    def get(path, params):
        assert "/RFUD/securities/IMOEXF.json" in path and params["till"] == "2025-12-31"
        i = params["start"]
        return {"history": dict(columns=["SECID", "BOARDID", "TRADEDATE"],
                                data=[["IMOEXF", "RFUD", f"2025-12-2{i}"]]),
                "history.cursor": dict(columns=["index", "pagesize", "total"], data=[[i, 1, 2]])}
    assert [r["tradedate"] for r in m.fetch(get, "IMOEXF", "RFUD")] == ["2025-12-20", "2025-12-21"]


def html(cells):
    return ("<tr>" + "".join(f"<td>{x}</td>" for x in cells) + "</tr>").encode()


def test_rates():
    key = m.rates("KEYRATE", html(["30.12.2025", "16,0"]))[0]
    assert key["publication_date"] is None and key["value"] == 16
    ru = m.rates("RUONIA", html(["29.12.2025", "15,85", 10, 4, 3, 1, 2, 3, 4, "-", "30.12.2025"]))[0]
    assert ru["publication_date"] == "2025-12-30"
    with pytest.raises(ValueError):
        m.rates("KEYRATE", html(["01.01.2026", 16]))
    with pytest.raises(ValueError):
        m.rates("KEYRATE", html(["30.12.2025", "NaN"]))


def test_curve():
    header = "".join(f"<th>{x}</th>" for x in m.TENORS).encode()
    body = html(["30.12.2025"] + ["12,10"] * 12)
    rows = m.rates("ZCYC", header + body)
    assert len(rows) == 12 and rows[-1]["tenor_years"] == 30
    assert rows[0]["value"] == 12.1
    with pytest.raises(ValueError):
        m.rates("ZCYC", body)
    with pytest.raises(ValueError):
        m.validate_macro(rows + rows)


def test_cross():
    base = pl.DataFrame([dict(secid=s, tradedate="2025-12-30", close=2, settleprice=3,
                              swaprate=None) for s in m.COMMON])
    assert m.compare(base, base)["IMOEXF"]["swaprate"] == (0, 1, 0)
    changed = base.with_columns(pl.lit(4).alias("close"))
    assert m.compare(changed, base)["IMOEXF"]["close"] == (0, 0, 1)
    with pytest.raises(ValueError):
        m.compare(base, base.clear())


def test_sensitivity():
    for v in (1, 2):
        price = m.select_quotes([quote(close=v)])[0]["close"]
        rate = m.rates("KEYRATE", html(["30.12.2025", v]))[0]["value"]
        f = pl.DataFrame([dict(secid=s, tradedate="2025-12-30", close=2, settleprice=3,
                               swaprate=v) for s in m.COMMON])
        mismatch = m.compare(f, f.with_columns(pl.lit(1).alias("swaprate")))["IMOEXF"]["swaprate"][2]
        print(v, price, rate, mismatch)
        assert (price, rate, mismatch) == (v, v, v - 1)


def test_certification(monkeypatch):
    days = ["2025-12-30"]
    monkeypatch.setattr(m, "CALENDAR_SIZE", 1)
    monkeypatch.setattr(m, "COVERAGE", dict.fromkeys(m.INDEX | m.ETF, (1, 1)))
    rows = [quote(secid=s, boardid=b[0]) for s, b in (m.INDEX | m.ETF).items()]
    frame = pl.DataFrame(m.select_quotes(rows))
    m.certify(m.NAMES[0], frame, days)
    with pytest.raises(ValueError):
        m.certify(m.NAMES[0], pl.concat([frame, frame]), days)
    with pytest.raises(ValueError):
        m.certify(m.NAMES[0], frame.slice(1), days)
    with pytest.raises(ValueError):
        m.certify(m.NAMES[0], frame, ["2025-12-29"])
    with pytest.raises(ValueError):
        m.certify(m.NAMES[0], frame.with_columns(pl.lit("2026-01-01").alias("tradedate")), days)


def test_manifest_registration(tmp_path, monkeypatch):
    import json
    from hashlib import sha256

    monkeypatch.syspath_prepend(str(m.dev.ROOT / "scripts/collectors"))
    import build_data_manifest as manifest

    out = tmp_path / "data/processed"
    out.mkdir(parents=True)
    target = out.parent / "manifest.json"
    target.write_text('{"files": [{"path":"original"}]}')
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    monkeypatch.setattr(manifest, "OUT", out)
    for name in m.NAMES:
        pl.DataFrame([quote()]).write_parquet(out / f"{name}.parquet")
    for _ in range(2):
        manifest.main(register_dev_markets=True)
    old, *entries = json.loads(target.read_bytes())["files"]
    assert old == {"path": "original"}
    assert len(entries) == 3
    for entry in entries:
        assert entry["sha256"] == sha256((tmp_path / entry["path"]).read_bytes()).hexdigest()
        assert entry["rows"] == 1
        assert entry["commands"][0].endswith("download_dev_markets.py")
