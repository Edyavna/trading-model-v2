"""Bounded public MOEX and CBR histories. No trading decisions."""
import argparse
import math
import re
import time

import httpx
import polars as pl

from trading_model.live import collect_cbr_daily as cbr

if __package__:
    from . import dev_snapshot as dev
else:
    import dev_snapshot as dev

INDEX = {"RGBITR": ("SNDX",), "RUCBTRNS": ("RTSI",)}
ETF = dict.fromkeys("SBMX EQMX GOLD SBGB".split(), ("TQTF", "TQBR"))
COMMON = ("IMOEXF", "USDRUBF", "CNYRUBF")
FUT = dict.fromkeys((*COMMON, "GLDRUBF", "SBERF", "GAZPF"), ("RFUD",))
BOARDS = INDEX | ETF | FUT
PRICE = "open high low close".split()
STAT = "volume value numtrades".split()
EXTRA = "settleprice swaprate swaprate_curr waprice".split()
OI = ["openposition", "openpositionvalue"]
TENORS = (0.25, 0.5, 0.75, 1, 2, 3, 5, 7, 10, 15, 20, 30)
PATHS = {"KEYRATE": "KeyRate", "RUONIA": "ruonia/dynamics", "ZCYC": "zcyc_params"}
NAMES = ("bonds_etfs_daily", "macro_rates_zcyc_daily", "forts_perpetual_daily")


CALENDAR_SIZE = 958
# Frozen (distinct dates, overlap with post-reopening IMOEX).
COVERAGE = {
    "RGBITR": (1256, 958), "RUCBTRNS": (1251, 958), "SBMX": (1244, 955),
    "EQMX": (879, 879), "GOLD": (879, 879), "SBGB": (1246, 957),
    "KEYRATE": (1270, 958), "RUONIA": (1231, 932), "ZCYC": (1256, 958),
    "IMOEXF": (544, 544), "USDRUBF": (937, 937), "CNYRUBF": (937, 937),
    "GLDRUBF": (634, 634), "SBERF": (320, 320), "GAZPF": (320, 320),
}


def fetch(get, ticker, board):
    market = ("futures/markets/forts" if ticker in FUT else
              "stock/markets/index" if ticker in INDEX else "stock/markets/shares")
    path = f"history/engines/{market}/boards/{board}/securities/{ticker}.json"
    start = "2022-01-01" if ticker in FUT else "2021-01-01"
    rows = dev.paged(get, path, {"from": start, "till": dev.LIMIT}, "history")
    for r in rows:
        dev.bounds(r["tradedate"], r["tradedate"], start)
        if (r["secid"], r["boardid"]) != (ticker, board):
            raise ValueError("Wrong ISS identity")
    return rows


def finite(x):
    return type(x) in (float, int) and math.isfinite(x)


def select_quotes(rows):
    seen, best = set(), {}
    for r in rows:
        s, b, d = r["secid"], r["boardid"], r["tradedate"]
        dev.bounds(d, d, "2022-01-01" if s in FUT else "2021-01-01")
        if b not in BOARDS.get(s, ()) or (s, b, d) in seen:
            raise ValueError("Wrong board or duplicate")
        seen.add((s, b, d))
        if s in ETF and all(r[k] is None for k in PRICE) and all(r[k] == 0 for k in STAT):
            continue
        if not all(finite(r[k]) and r[k] > 0 for k in PRICE):
            raise ValueError(f"Bad price {s} {d}")
        item = dict(secid=s, boardid=b, tradedate=d)
        if s in FUT:
            item.update(assetcode=r["assetcode"])
            keys = PRICE + EXTRA + STAT + OI
        else:
            item.update(asset_class="etf" if s in ETF else "bond_index")
            keys = PRICE + STAT
        for k in keys:
            v = r.get(k) if s in INDEX and k in STAT else r[k]
            if v is not None and not finite(v):
                raise ValueError(f"Nonfinite {k}")
            item[k] = v
        if s in ETF and not finite(item["value"]):
            raise ValueError("Missing board turnover")
        rank = (item["value"] or 0, b == "TQTF")
        if (s, d) not in best or rank > best[s, d][0]:
            best[s, d] = rank, item
    return [best[key][1] for key in sorted(best)]


def validate_macro(rows):
    seen = set()
    for r in rows:
        s, t, d = r["series"], r["tenor_years"], r["tradedate"]
        dev.bounds(d, d)
        if (s not in PATHS or t not in (TENORS if s == "ZCYC" else (0,))
                or not finite(r["value"]) or (s, t, d) in seen or r["source"] != PATHS[s]):
            raise ValueError("Invalid macro row")
        seen.add((s, t, d))
        if s == "RUONIA":
            dev.bounds(r["publication_date"], r["publication_date"], d)
        elif r["publication_date"] is not None:
            raise ValueError("Unsupported publication date")


def rates(series, raw):
    parser = cbr._Rows()
    text = raw.decode("utf-8-sig")
    parser.feed(text)
    parser.close()
    curve = series == "ZCYC"
    if curve:
        headers = re.findall(r"<th\b[^>]*>\s*([0-9.,]+)\s*</th>", text, re.I)
        if tuple(map(cbr.number, headers)) != TENORS:
            raise ValueError("Unexpected ZCYC tenors")
    result = []
    for cells in parser.rows:
        if not cells[0][:1].isdigit():
            continue
        if len(cells) != {"ZCYC": 13, "KEYRATE": 2, "RUONIA": 11}[series]:
            raise ValueError("Unexpected CBR width")
        for i, t in enumerate(TENORS if curve else (0,), 1):
            result.append(dict(series=series, tenor_years=float(t), tradedate=cbr.iso(cells[0]),
                               value=cbr.number(cells[i]), source=PATHS[series],
                               publication_date=cbr.iso(cells[-1]) if series == "RUONIA" else None))
    validate_macro(result)
    return result


def macro():
    rows = []
    with httpx.Client(verify=True, trust_env=False, follow_redirects=False, timeout=90) as client:
        for series, path in PATHS.items():
            for attempt in range(3):
                try:
                    response = client.get(f"https://www.cbr.ru/hd_base/{path}/", params={
                        "UniDbQuery.Posted": "True", "UniDbQuery.From": "01.01.2021",
                        "UniDbQuery.To": "31.12.2025"})
                    response.raise_for_status()
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    time.sleep(2)
            rows.extend(rates(series, response.content))
    return pl.DataFrame(rows, infer_schema_length=None).sort("series", "tenor_years", "tradedate")


def compare(new, old):
    result = {}
    for s in COMMON:
        def subset(frame, ticker=s):
            return frame.filter(pl.col("secid") == ticker).select("tradedate", "close", "settleprice", "swaprate")
        shared = subset(new).join(subset(old), on="tradedate", validate="1:1")
        if not shared.height:
            raise ValueError("No common dates")
        result[s] = {}
        for k in ("close", "settleprice", "swaprate"):
            a, b = shared[k], shared[k + "_right"]
            equal = (a == b).sum()
            missing = (a.is_null() & b.is_null()).sum()
            result[s][k] = equal, missing, shared.height - equal - missing
    return result


def certify(name, frame, days, old=None):
    macro_data = name == NAMES[1]
    key = "series" if macro_data else "secid"
    expected = (INDEX | ETF, PATHS, FUT)[NAMES.index(name)]
    if set(frame[key]) != set(expected) or len(set(days)) != CALENDAR_SIZE:
        raise ValueError("Incomplete universe or calendar")
    if macro_data:
        validate_macro(frame.iter_rows(named=True))
        curve = frame.filter(pl.col("series") == "ZCYC")
        if curve.height != len(TENORS) * curve["tradedate"].n_unique():
            raise ValueError("Incomplete curve")
    else:
        checked = select_quotes(frame.iter_rows(named=True))
        if checked != frame.sort("secid", "tradedate").to_dicts():
            raise ValueError("Noncanonical quotes")
    for s in expected:
        part = frame.filter(pl.col(key) == s)
        dates = set(part["tradedate"])
        hit = len(dates.intersection(days))
        print(s, part.height, min(dates), max(dates), hit, *(
            (part[k] != 0).sum() for k in ("swaprate", "openposition") if s in FUT))
        if (len(dates), hit) != COVERAGE[s]:
            raise ValueError("Unexpected calendar coverage")
    if name == NAMES[2]:
        counts = compare(frame, old)
        print(counts)
        for ticker, fields in counts.items():
            for equal, missing, different in fields.values():
                if different or equal + missing != COVERAGE[ticker][0]:
                    raise ValueError(f"Reference mismatch {ticker}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    days = dev.calendar(dev.OUT, dev.START, "2025-12-30")
    old = pl.read_parquet(dev.OUT / "forts_daily.parquet")
    for name, universe in zip(NAMES, (INDEX | ETF, None, FUT), strict=True):
        path = dev.OUT / f"{name}.parquet"
        if not args.offline:
            if universe:
                with dev.connection(False) as get:
                    rows = [r for s, boards in universe.items() for b in boards for r in fetch(get, s, b)]
                frame = pl.DataFrame(select_quotes(rows), infer_schema_length=None)
            else:
                frame = macro()
            certify(name, frame, days, old)
            dev.publish(frame, path)
        else:
            certify(name, pl.read_parquet(path), days, old)


if __name__ == "__main__":
    main()
