"""Audit Dev equity lots without trading or writing data. Network modes are opt-in."""
import argparse
import csv
import html
import json
import re
import ssl
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO, TextIOWrapper
from math import gcd
from zipfile import ZipFile

import httpx
import numpy as np
import polars as pl

from trading_model.data_view import DEV_START, LOT_PATH, PROCESSED, read_lots
from trading_model.types import MOSCOW

END = date(2025, 12, 30)
ISS = "https://iss.moex.com/iss/"
CONFIG = LOT_PATH.parent


def require(ok, message):
    if not ok:
        raise ValueError(message)


def members(frame, rank):
    first = frame.filter(pl.col("liquidity_rank") <= rank).group_by("secid").agg(pl.col("effective_date").min())
    return {t: date.fromisoformat(str(d)) for t, d in first.iter_rows()}


def latest(history, day):
    return max((e for e in history if e.effective <= day), key=lambda e: e.effective, default=None)


def known(event, day):
    return event is not None and event.known <= datetime.combine(day, time.min, MOSCOW)


def covered(first, events):
    return {t for t, day in first.items() if known(latest((e for e in events if e.secid == t), day), day)}


def minute_gcd(frame, ticker, windows):
    frame = frame.filter((pl.col("volume_shares") > 0) & pl.col("session_date").is_between(DEV_START, END))
    before = len(frame)
    for window in windows:
        if any(ticker in codes for op in ("multiply", "divide") for codes in window[op].values()):
            bounds = [datetime.fromisoformat(window[key]).astimezone(UTC) for key in ("start_msk", "end_msk")]
            frame = frame.filter(~pl.col("ts_utc").dt.convert_time_zone("UTC").is_between(*bounds))
    if frame.is_empty():
        return {}, before
    frame = frame.sort("session_date")
    days = frame["session_date"].to_numpy()
    idx = np.r_[0, np.flatnonzero(days[1:] != days[:-1]) + 1]
    values = np.gcd.reduceat(frame["volume_shares"].to_numpy(), idx)
    counts = np.diff(np.r_[idx, len(frame)])
    return {d: (int(v), int(n)) for d, v, n in zip(days[idx].tolist(), values, counts, strict=True)}, before - len(frame)


def volumes(tickers, years):
    windows = json.loads((CONFIG / "dev_minute_units.json").read_text(encoding="utf8"))["volume_windows"]
    daily = pl.read_parquet(PROCESSED / "stocks_daily.parquet", columns=["secid", "tradedate", "volume"])
    data = {}
    excluded = 0
    for ticker in sorted(tickers):
        require(re.fullmatch("[A-Z0-9_]+", ticker), "Invalid ticker")
        rows = defaultdict(lambda: [0, 0, 0, 0])
        for _, stamp, value in daily.filter((pl.col("secid") == ticker) & (pl.col("volume") > 0)).iter_rows():
            day = date.fromisoformat(str(stamp))
            if day.year in years and DEV_START <= day <= END:
                rows[day][0] = gcd(rows[day][0], value)
                rows[day][1] += 1
        for year in years:
            path = PROCESSED / "bars_1m" / str(year) / f"{ticker}.parquet"
            if not path.is_file():
                continue
            frame = pl.read_parquet(path, columns=["session_date", "ts_utc", "volume_shares"])
            grouped, skipped = minute_gcd(frame, ticker, windows)
            excluded += skipped
            for day, pair in grouped.items():
                require(day.year == year, f"{ticker} wrong minute partition")
                rows[day][2:] = pair
        data[ticker] = dict(rows)
    print("positive daily", sum(r[1] for rows in data.values() for r in rows.values()),
          "minutes", sum(r[3] for rows in data.values() for r in rows.values()), "excluded", excluded)
    return data


def validate_day(event, daily, minute):
    require(not (daily % event.lot or minute % event.lot), f"{event.secid} volume remainder for lot {event.lot}")


def jumps(months, history):
    # A rise can first appear in the next month because the transition month mixes both lots.
    pairs = sorted(months.items())
    return [month for (prev, old), (month, new) in zip(pairs, pairs[1:], strict=False)
            if old != new and not any(e.lot == new and e.effective.isoformat()[:7] in (prev, month) for e in history)]


def offline(frame, histories, events):
    data = volumes(members(frame, 50), range(2021, 2026))
    for event in events:
        if event.evidence_tier != "verified_stationary_baseline":
            continue
        later = sorted(e.effective for e in histories.get(event.secid, ()) if e.effective > event.effective)
        stop = later[0] if later else END + timedelta(days=1)
        rows = [r for day, r in data.get(event.secid, {}).items() if event.effective <= day < stop]
        positive = [r for r in rows if r[1] > 0 and r[3] > 0]
        require(positive, f"{event.secid} Tier 2 has no positive interval data")
        minute_gcd = 0
        daily_gcd = 0
        for daily, _, minute, _ in positive:
            daily_gcd = gcd(daily_gcd, daily)
            minute_gcd = gcd(minute_gcd, minute)
        require(minute_gcd == event.lot, f"{event.secid} Tier 2 minute GCD {minute_gcd} != lot {event.lot}")
        require(daily_gcd % event.lot == 0, f"{event.secid} Tier 2 daily GCD remainder")
        if event.anchor_type == "stationary_volume_gcd":
            require(sum(r[3] for r in positive) >= 50000,
                    f"{event.secid} stationary baseline has fewer than 50000 minute bars")
    changes = {}
    for ticker, rows in data.items():
        monthly = defaultdict(int)
        for day, (daily, _, minute, _) in rows.items():
            event = latest(histories.get(ticker, ()), day)
            if known(event, day):
                validate_day(event, daily, minute)
            if minute:
                month = day.isoformat()[:7]
                monthly[month] = gcd(monthly[month], minute)
        require(monthly and any(r[1] for r in rows.values()), f"{ticker} no positive volumes")
        changes[ticker] = jumps(monthly, histories.get(ticker, ()))
    unexplained = {t: m for t, m in changes.items() if m}
    print("snapshots", frame["effective_date"].n_unique(), "events", len(events), "codes", len(histories),
          "unexplained_monthly_minute_gcd", unexplained)
    tiers = defaultdict(set)
    for event in events:
        tiers[event.evidence_tier].add(event.secid)
    print("evidence_tiers", {tier: len(codes) for tier, codes in sorted(tiers.items())})
    for rank in (40, 50):
        first = members(frame, rank)
        start = covered(first, events)
        counts = Counter()
        for t in start:
            observed = [(day, r) for day, r in data[t].items() if day >= first[t]]
            require(observed and any(r[1] for _, r in observed), f"{t} missing daily data")
            for day, (_, n, _, m) in observed:
                require(not n or m, f"{t} {day} missing minutes")
                require(known(latest(histories[t], day), day), f"{t} {day} PIT gap")
                counts.update(daily=n, minutes=m)
        print(f"Top-{rank} start={len(start)}/{len(first)} missing={len(first)-len(start)}",
              "daily", counts["daily"], "minutes", counts["minutes"], "remainders=0")
        print("covered", *sorted(start))
        print("missing", *sorted(first.keys() - start))
        for tier in ("direct_publication", "verified_stationary_baseline"):
            print(f"Top-{rank} tier={tier} tickers={len({e.secid for e in events if e.secid in first and e.evidence_tier == tier})}")
    require(not unexplained, "Unexplained monthly GCD change")



def context():
    return ssl.create_default_context(cafile=str(CONFIG / "Russian_Trusted_Root_CA.cer"))


def fetch_cards(client, ids):
    cards = {}
    for number in sorted(set(ids)):
        result = client.get(f"{ISS}sitenews/{number}.json").raise_for_status().json()
        ident, _, stamp, _ = result["content"]["data"][0]
        require(ident == number, f"Wrong ISS id {number}")
        published = datetime.fromisoformat(stamp).date()
        # ISS can truncate long tables in mid-row. Always read the complete notice.
        page = client.get(f"https://www.moex.com/n{number}").raise_for_status().text
        page = re.sub(r"(?is)<(script|style).*?</\1>", "", page)
        page = re.sub(r"(?i)</?tr\b[^>]*>", " ␞ ", page)
        body = " ".join(html.unescape(re.sub("<[^>]+>", " ", page)).split())
        body = body.split("для печати")[-1].split("Контактная информация")[0].strip()
        require(body.startswith(published.strftime("%d.%m.%Y")), f"Publication mismatch n{number}")
        cards[number] = published, body
    return cards


def mentions(body, day):
    month = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()[day.month-1]
    return (day.strftime("%d.%m.%Y") in body or
            re.search(rf"(?<!\d)0?{day.day} {month} {day.year}", body, re.I))


def table(body, code, before, after):
    require("стандартного лота" in body.lower(), f"{code} missing lot heading")
    values = " ".join(f"{n:,}".replace(",", " ") for n in (before, after))
    # Stay in the HTML row and stop at the first ISIN even in plain-text notices.
    isin = r"\b[A-Z]{2}[A-Z0-9]{10}\b"
    row = re.search(rf"\b{re.escape(code)}\b(?:(?!{isin})[^␞]){{0,105}}"
                    rf"({isin}) {values}(?!\d| 000)", body)
    require(row, f"{code} missing table values {values}")
    return row[1]


def prove(event, cards, before):
    code, lot = event.secid, event.lot
    number = int(event.source.rsplit("/n", 1)[1])
    pub, body = cards[number]
    require(event.known == datetime.combine(pub + timedelta(days=1), time.min, MOSCOW),
            f"{code} publication mismatch")
    require(mentions(body, event.effective) and "предварительн" not in body.lower(),
            f"{code} effective date or preliminary notice")
    if code == "IRKT":
        original, text = cards.get(63388, (None, ""))
        require(number == 63464 and before == lot == 100 and original == date(2023, 8, 24)
                and mentions(text, event.effective) and "SFIN" in body
                and re.search("Для остальных ценных бумаг.*лот остаётся без изменений", body),
                "IRKT missing correction")
        return table(text, code, 100, 10)
    if code == "SPBE":
        start, decision = cards.get(37901, (None, ""))
        require(number == 37904 and start == pub and mentions(decision, event.effective)
                and "начале торгов" in decision and "SPBE" in decision and "SPBE" in body
                and all("RU000A0JQ9P9" in s for s in (body, decision))
                and re.search(rf"TQBR\): 1 лот = {lot} ", body), "SPBE missing TQBR or decision")
        return "RU000A0JQ9P9"
    if code == "DSKY":
        require(re.search(rf"Лотность, шт.{{0,50}}DSKY .{{0,65}} {lot} 0,01", body)
                and "RU000A0JSQ90" in body, "DSKY missing lot")
        return "RU000A0JSQ90"
    if code == "GLTR" and number == 30782:
        require(re.search(rf"Таблица А-7 .*Размер стандартного лота.*US37949E2046 GLTR {lot} ", body),
                "GLTR missing A-7")
        return "US37949E2046"
    if number in {54057, 67684, 68799, 71160, 88888, 95178}:
        value = f"{lot:,}".replace(",", " ")
        isin = re.search(r"ISIN – ([A-Z0-9]{12})", body)
        require(isin and re.search(rf"\b{code}\b", body) and
                re.search(rf"размер стандартного лота (?:–|Акций остаётся равным) {value} акц", body, re.I),
                f"{code} missing split or resumption lot")
        if code == "OZON":
            require(isin[1] == "RU000A10CW95" and before is None and "TQBR" in body, "OZON issue mismatch")
        return isin[1]
    require(before is not None, f"{code} missing previous lot")
    return table(body, code, before, lot)


def endpoint(code, final, current, cards):
    if current is None:
        return "inactive"
    if final is None:
        return "unverified"
    if final == current:
        return "match"
    pub, body = cards.get(104659, (None, ""))
    require(code == "FESH" and pub == date(2026, 9, 29) and mentions(body, date(2026, 10, 1))
            and table(body, code, final, current) == "RU0008992318", f"{code} endpoint mismatch")
    return "post_dev"


def sources(client, tickers, events):
    ids = {int(e.source.rsplit("/n", 1)[1]) for e in events} | {37901, 63388, 63464, 104659}
    cards = fetch_cards(client, ids)
    before = {(r["secid"], r["effective_from"]): r.get("lot_before")
              for r in json.loads(LOT_PATH.read_text())["events"]}
    last = {}
    for event in events:
        t = event.secid
        isin = prove(event, cards, before[t, str(event.effective)])
        require(t not in last or last[t][0] == isin, f"{t} changed issue")
        last[t] = isin, event.lot
    print("verified cards", len(cards), "events", len(events), "codes", len(last),
          "SPBE=37904+37901 IRKT=63464+63388 OZON=RU000A10CW95")
    data = client.get(ISS + "engines/stock/markets/shares/boards/TQBR/securities.json").raise_for_status().json()
    block = data["securities"]
    current = {row["SECID"]: row for row in (dict(zip(block["columns"], r, strict=True)) for r in block["data"])
               if row["SECID"] in tickers and row["BOARDID"] == "TQBR"}
    counts = Counter()
    for t in sorted(tickers):
        isin, lot = last.get(t, (None, None))
        row = current.get(t, {})
        if lot and row:
            require(isin == row["ISIN"], f"{t} endpoint ISIN mismatch")
        if lot and not row:
            require(t in {"DSKY", "ISKJ", "GLTR"}, f"{t} missing endpoint")
        if row:
            require(type(row["LOTSIZE"]) is int and row["LOTSIZE"] > 0, f"{t} invalid endpoint")
        counts[endpoint(t, lot, row.get("LOTSIZE"), cards)] += 1
    print("TQBR rows", len(current), "status_N", sorted(t for t, r in current.items() if r["STATUS"] == "N"),
          "endpoint", dict(counts), "absent", *sorted(tickers.keys() - current.keys()))



def parse_archive(payload, expected, tickers):
    records = {}
    count = 0
    with ZipFile(BytesIO(payload)) as archive:
        name, = archive.namelist()
        with TextIOWrapper(archive.open(name), encoding="cp1251") as file:
            require(next(file).strip() == "dra_trade_params" and not next(file).strip(), "Bad DRA header")
            for row in csv.DictReader(file, delimiter=";"):
                count += 1
                code = row["secid"]
                if (code not in tickers or row["currency"] != "RUB"
                        or "Режим основных торгов T+" not in row["trading_mode_name"]):
                    continue
                day = datetime.strptime(row["tradedate"], "%d.%m.%Y").date()
                # systime is not proof of initial publication. Never create LotChange here.
                value = row["isin"], int(row["lot_size"])
                require(value[0] and value[1] > 0, f"{code} invalid DRA terms")
                require(records.setdefault((code, day), value) == value, f"{code} DRA conflict")
    require(count == expected, f"DRA row count {count} != {expected}")
    return records


def compare_dra(records, histories, data):
    matched = 0
    gaps = set()
    previous = {}
    for (code, day), (isin, lot) in sorted(records.items()):
        event = latest(histories.get(code, ()), day)
        if code in previous:
            prev_day, prior_isin, prior_lot = previous[code]
            if prior_isin != isin:
                require((code, prior_isin, isin) == ("OZON", "US69269L1044", "RU000A10CW95"),
                        f"{code} unexpected DRA issue transition on {day}")
            if prior_lot != lot:
                require(event and prev_day < event.effective <= day and event.lot == lot,
                        f"{code} unexplained DRA lot transition on {day}")
        previous[code] = day, isin, lot
        if event:
            require(event.lot == lot, f"{code} {day} DRA lot mismatch")
            if code == "OZON":
                if event.evidence_tier == "direct_publication":
                    require(isin == "RU000A10CW95", "OZON DRA ISIN mismatch")
                else:
                    require(isin in {"US69269L1044", "RU000A10CW95"}, "OZON DRA ISIN mismatch")
    for code, days in data.items():
        for day, (daily, _, minute, _) in days.items():
            key = code, day
            if key not in records:
                gaps.add(key)
                continue
            lot = records[key][1]
            require(not (daily % lot or minute % lot), f"{code} {day} DRA volume remainder")
            matched += 1
    return matched, gaps


def dra(client, tickers, histories):
    rows = client.get(ISS + "archives/files/stock_dra_trade_params_archive.json").raise_for_status().json()
    records = {}
    total = 0
    months = set()
    for _, ext, start, _, size, count, url in rows["files"]["data"]:
        if ext != "csv" or not start.startswith("2025-"):
            continue
        month = start[:7]
        require(month not in months and url == "/iss/downloads/statistics/engines/stock/dra_trade_params/"
                f"stock_dra_trade_params_{month}.csv.zip", "Unexpected DRA archive")
        months.add(month)
        payload = client.get("https://iss.moex.com" + url).raise_for_status().content
        require(len(payload) == size, f"{month} archive size mismatch")
        part = parse_archive(payload, count, tickers)
        require(part and all(str(day)[:7] == month for _, day in part), f"{month} invalid partition")
        records.update(part)
        total += count
        print(month, "rows", count, "selected", len(part))
    require(len(months) == 12, "Incomplete DRA year")
    validate_dra_anchors(records, histories)
    data = volumes(tickers, [2025])
    require(any(days for days in data.values()), "Missing Dev data for DRA")
    matched, gaps = compare_dra(records, histories, data)
    require(matched > 0, "Empty DRA comparison")
    print("archive rows", total, "selected", len(records), "codes", len({t for t, _ in records}),
          "matched", matched, "remainders=0")
    for missing in (False, True):
        sample = [r for t, days in data.items() for day, r in days.items() if ((t, day) in gaps) == missing]
        print("gap" if missing else "matched", "daily", sum(r[1] for r in sample), "minutes", sum(r[3] for r in sample))
    print("missing by date", dict(Counter(str(day) for _, day in gaps)))
    require(all(day == date(2025, 2, 6) for _, day in gaps), "Unexpected DRA gaps")


def validate_dra_anchors(records, histories):
    for code, rows in histories.items():
        baseline = next((e for e in rows if e.evidence_tier == "verified_stationary_baseline"), None)
        if not baseline:
            continue
        if baseline.anchor_type == "moex_dra_2025":
            terms = [lot for (secid, _), (_, lot) in records.items() if secid == code]
            require(terms and baseline.lot in terms, f"{code} missing matching DRA 2025 baseline")
        elif baseline.anchor_type == "stationary_volume_gcd":
            has_later_direct = any(e.evidence_tier == "direct_publication" and e.effective > baseline.effective
                                   for e in rows)
            if not has_later_direct:
                require(not any(secid == code for secid, _ in records),
                        f"{code} stationary baseline unexpectedly present in DRA 2025")
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--offline", action="store_true")
    modes.add_argument("--verify-sources", action="store_true")
    modes.add_argument("--verify-dra", action="store_true")
    parser.add_argument("--year", type=int, choices=[2025])
    args = parser.parse_args(argv)
    if args.verify_dra != (args.year is not None):
        parser.error("--year 2025 is required exclusively with --verify-dra")
    frame = pl.read_parquet(PROCESSED / "universe_pit_top50.parquet")
    require(frame.height and frame["effective_date"].n_unique() == 57, "Incomplete Dev snapshots")
    for rank, expected in ((40, 82), (50, 98)):
        require(len(members(frame, rank)) == expected, f"Unexpected Top-{rank} universe")
    events = read_lots()
    histories = defaultdict(list)
    for event in events:
        require(event.effective <= END, "Post-Dev event")
        histories[event.secid].append(event)
    if args.offline:
        return offline(frame, histories, events)
    tls = context()
    print("TLS", tls.verify_mode.name, "check_hostname", tls.check_hostname)
    with httpx.Client(verify=tls, timeout=60, trust_env=False) as client:
        if args.verify_sources:
            sources(client, members(frame, 50), events)
        else:
            dra(client, members(frame, 50), histories)


if __name__ == "__main__":
    main()
