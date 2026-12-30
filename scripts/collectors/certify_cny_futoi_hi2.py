"""Read-only Dev certification. No price changes, returns or trading decisions."""
import hashlib
from bisect import bisect_right
from collections import defaultdict

import polars as pl

if __package__:
    from . import dev_snapshot as dev
else:
    import dev_snapshot as dev

LAST = "2025-12-30"


def read(name, first, last, keys):
    path = dev.OUT / (name + ".parquet")
    df = pl.read_parquet(path)
    if not df.height or df.select(keys).is_duplicated().any():
        raise ValueError(f"Missing or duplicate keys: {name}")
    for day in df["tradedate"].unique():
        dev.bounds(day, day, first, last)
    print(name, df.height, df["tradedate"].min(), df["tradedate"].max(),
          df["tradedate"].n_unique(), hashlib.sha256(path.read_bytes()).hexdigest())
    print("year rows", sorted(df.group_by(pl.col("tradedate").str.head(4)).len().rows()))
    return df


def timing(df, key="systime"):
    stamp = df[key].str.head(10)
    dates = df["tradedate"]
    same = (stamp == dates).sum()
    return dict(rows=df.height, same=same, percent=round(100 * same / df.height, 4) if df.height else None,
                earlier=(stamp < dates).sum(), later=(stamp > dates).sum(), missing=stamp.null_count(),
                after_dev=(stamp > dev.LIMIT).sum())


def pit_pairs(out, days):
    by_date = defaultdict(set)
    pit = pl.read_parquet(out / "universe_pit.parquet",
                          columns=["effective_date", "liquidity_rank", "secid"])
    for effective, rank, ticker in pit.iter_rows():
        if 1 <= rank <= 40:
            by_date[effective].add(ticker)
    ordered = sorted(by_date)
    pairs = set()
    for day in days:
        idx = bisect_right(ordered, day) - 1
        if idx < 0:
            raise ValueError("No effective universe")
        pairs.update((day, s) for s in by_date[ordered[idx]])
    liquid = pl.read_parquet(out / "stocks_daily.parquet", columns=["tradedate", "secid", "volume"])
    active = {(day, s) for day, s, v in liquid.iter_rows() if v and v > 0}
    return pairs, pairs & active


def report():
    days = dev.calendar(dev.OUT, dev.START, LAST)
    if len(days) != 958:
        raise ValueError("Unexpected calendar")
    base = {d for d in days if d >= "2022-06-01"}
    cny = read("cnyrub_daily", "2021-01-01", dev.LIMIT, ["tradedate"])
    for label, frame in (("all", cny), ("June+", cny.filter(pl.col("tradedate").is_in(sorted(base))))):
        print(label, frame.height, "missing prices", len(base - set(frame["tradedate"])),
              "mismatched trades", (frame["fx_trades"] != frame["numtrades"]).sum(),
              "FX timing", timing(frame, "max_systime"))
        for k in ("open", "low", "high", "close", "waprice", "numtrades", "value_rub", "fx_volume", "fx_trades"):
            print(k, "null/zero/negative", frame[k].null_count(), (frame[k] == 0).sum(), (frame[k] < 0).sum())
    f = read("futoi_extended_daily", dev.START, dev.LIMIT, ["ticker", "tradedate", "clgroup"])
    if f.schema != pl.read_parquet_schema(dev.OUT / "futoi_daily.parquet"):
        raise ValueError("FUTOI schema")
    for sym in sorted(f["ticker"].unique()):
        sub = f.filter(pl.col("ticker") == sym)
        dates = set(sub["tradedate"])
        if not set(sub["clgroup"]) <= {"FIZ", "YUR"}:
            raise ValueError("Unknown group")
        print(sym, min(dates), max(dates), len(dates), "complete", sub.height - len(dates),
              "missing within IMOEX span", sum(min(dates) <= d <= max(dates) and d not in dates for d in days),
              "FIZ/YUR", (sub["clgroup"] == "FIZ").sum(), (sub["clgroup"] == "YUR").sum(), timing(sub))
    h = read("algopack_hi2_daily", dev.START, LAST, ["tradedate", "secid", "metric"])
    pairs, active = pit_pairs(dev.OUT, days)
    hit = set(h.select("tradedate", "secid").unique().iter_rows())
    print("HI2", h["secid"].n_unique(), len(hit), h["value"].null_count(), sorted(h["metric"].unique()),
          "missing dates", sorted(set(days) - set(h["tradedate"])), timing(h))
    print("metric counts", sorted(h.group_by("metric").len().rows()))
    for label in ["2022", "2023", "2024", "2025", "all", "June+"]:
        period = {d for d in days if d.startswith(label) or label == "all" or (label == "June+" and d in base)}
        sample = h.filter(pl.col("tradedate").is_in(sorted(period)))
        print(label, len(period), timing(sample))
        for name, reference in (("PIT", pairs), ("active", active)):
            expected = {p for p in reference if p[0] in period}
            print(name, len(expected & hit), len(expected), "missing", len(expected - hit),
                  "pct", round(100 * len(expected & hit) / len(expected), 4) if expected else None)
    if not (h["systime"].str.head(10) == h["tradedate"]).fill_null(False).all():
        print("uncertified_publication_timing")


if __name__ == "__main__":
    report()
