"""Replay the MOMO Pine entry rules for DOGZ with the default 1D scanner period."""

import argparse
import csv
import gzip
import re
from bisect import bisect_right
from collections import deque
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent
BARS = ROOT / "data" / "massive" / "tickers" / "DOGZ.csv.gz"
OUTPUT = ROOT / "data" / "signals" / "DOGZ_buy_candidates.csv"
NEW_YORK = ZoneInfo("America/New_York")
OPEN_MINUTE = 9 * 60 + 30
FIRST_SIGNAL_DATE = date(2020, 1, 1)
UVOL_SESSIONS = 30
REVERSE_SPLIT = date(2023, 11, 7)  # OCC memo 53500: 1 new Class A share for 20 old shares.
# Nasdaq's scheduled 13:00 ET closes in the period covered by the DOGZ download.
EARLY_CLOSES = set(map(date.fromisoformat, (
    "2022-11-25", "2023-07-03", "2023-11-24", "2024-07-03", "2024-11-29",
    "2024-12-24", "2025-07-03", "2025-11-28", "2025-12-24", "2026-11-27", "2026-12-24",
)))
FIELDS = (
    "ticker", "status", "signal_time_et", "qualifying_bar_start_et", "qualifying_bar_close_et",
    "last_price", "previous_close", "last_pct", "float_shares", "slice_volume",
    "average_slice_volume", "uvol_pct", "session_volume", "money_flow_usd",
)


def parse_symbol(value):
    symbol = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]*", symbol):
        raise argparse.ArgumentTypeError("Enter a single ticker, such as QTTB or BRK.B.")
    return symbol


def split_price_factor(symbol, session):
    return 20 if symbol == "DOGZ" and session < REVERSE_SPLIT else 1


def regular_minutes(path, symbol="DOGZ"):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            if row["ticker"] != symbol:
                raise ValueError(f"The input must contain {symbol} bars only.")
            stamp = datetime.fromtimestamp(int(row["window_start"]) // 10**9, NEW_YORK)
            session = stamp.date()
            offset = stamp.hour * 60 + stamp.minute - OPEN_MINUTE
            if 0 <= offset < session_minutes(session):
                yield session, offset, row


def session_minutes(session):
    return (13 if session in EARLY_CLOSES else 16) * 60 - OPEN_MINUTE


def read_float_history(path):
    if path is None:
        return [], []
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        fields = reader.fieldnames or ()
        if {"effective_date", "float_shares"}.issubset(fields):
            points = [(date.fromisoformat(row["effective_date"]), row["float_shares"]) for row in reader]
        elif {"time", "Float (shares)"}.issubset(fields):
            per_session = {}
            for row in reader:
                stamp = row["time"].strip()
                if stamp.isdecimal():
                    epoch = int(stamp)
                    session = datetime.fromtimestamp(epoch // 1000 if epoch >= 10**12 else epoch, NEW_YORK).date()
                elif len(stamp) == 10:
                    session = date.fromisoformat(stamp)
                else:
                    bar_open = datetime.fromisoformat(stamp)
                    session = (bar_open.astimezone(NEW_YORK) if bar_open.tzinfo else bar_open).date()
                value = row["Float (shares)"].strip()
                if value or session not in per_session:
                    per_session[session] = value
            points = list(per_session.items())
        else:
            raise ValueError("Use effective_date,float_shares or a TradingView CSV with time and Float (shares).")
    history = {}
    for day, raw_value in points:
        raw_value = raw_value.strip()
        value = None if raw_value.lower() in {"", "n/a", "na", "nan"} else Decimal(raw_value)
        if day in history or (value is not None and (not value.is_finite() or value < 0)):
            raise ValueError("Float history requires one record per date and nonnegative share counts.")
        history[day] = value
    dates = sorted(history)
    return dates, [history[day] for day in dates]


def generate(bars_path, chart_minutes, float_history, symbol="DOGZ"):
    # The 1D scanner is divisible by all of Pine's supported computation intervals.
    signal_minutes = next(interval for interval in (15, 5, 3, 1) if chart_minutes % interval == 0)
    float_dates, float_values = float_history
    history = deque(maxlen=UVOL_SESSIONS)
    previous_close = None

    for session, minutes in groupby(regular_minutes(bars_path, symbol), key=lambda frame: frame[0]):
        market_open = datetime.combine(session, time(9, 30), NEW_YORK)
        duration = session_minutes(session)
        float_index = bisect_right(float_dates, session) - 1
        float_shares = float_values[float_index] if float_index >= 0 else None
        float_passes = float_shares is None or float_shares <= 50_000_000
        price_factor = split_price_factor(symbol, session)
        total_volume = money_flow = slice_volume = Decimal(0)
        last_slice = last_chart_bar = None
        previous_match = False
        offsets, volumes = [], []

        for offset, rows in groupby(minutes, key=lambda frame: frame[1] // signal_minutes * signal_minutes):
            bucket = [row for _, _, row in rows]
            high = max(Decimal(row["high"]) for row in bucket) * price_factor
            low = min(Decimal(row["low"]) for row in bucket) * price_factor
            close = Decimal(bucket[-1]["close"]) * price_factor
            bar_volume = sum(Decimal(row["volume"]) for row in bucket) / price_factor
            slice_index = offset // 15
            if slice_index != last_slice:
                slice_volume = Decimal(0)
                last_slice = slice_index
            slice_volume += bar_volume
            total_volume += bar_volume
            money_flow += (high + low + close) * bar_volume / 3
            offsets.append(offset)
            volumes.append(slice_volume)

            matches = False
            if (
                session >= FIRST_SIGNAL_DATE
                and len(history) == UVOL_SESSIONS
                and float_passes
                and previous_close is not None and previous_close > 0
                and Decimal("0.10") <= close <= 20
                and total_volume >= 70_000
                and money_flow >= 150_000
                and close * 5 >= previous_close * 7
            ):
                # Pine's binary_search_leftmost uses the previous observation at missing offsets.
                average = sum(values[max(0, bisect_right(times, offset) - 1)] for times, values in history) / UVOL_SESSIONS
                matches = average > 0 and slice_volume >= average * 6

            chart_bar = offset // chart_minutes
            if matches and not previous_match and chart_bar != last_chart_bar:
                last_chart_bar = chart_bar
                chart_close = market_open + timedelta(minutes=min((chart_bar + 1) * chart_minutes, duration))
                signal_start = market_open + timedelta(minutes=offset)
                signal_close = market_open + timedelta(minutes=min(offset + signal_minutes, duration))
                yield (
                    symbol, "BUY" if float_shares is not None else "FLOAT_UNVERIFIED",
                    chart_close.isoformat(), signal_start.isoformat(), signal_close.isoformat(),
                    close, previous_close, round((close / previous_close - 1) * 100, 4), float_shares,
                    slice_volume, round(average, 4), round((slice_volume / average - 1) * 100, 4),
                    total_volume, round(money_flow, 2),
                )
            previous_match = matches

        previous_close = close
        history.append((offsets, volumes))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, help="Massive 1-minute CSV.gz")
    parser.add_argument("--chart-timeframe", default="15", help="Chart minutes or 1D (default: 15)")
    parser.add_argument("--float-csv", type=Path, help="Historical float or TradingView CSV with Float (shares)")
    parser.add_argument("--output", type=Path, help="Output CSV path")
    parser.add_argument("--symbol", type=parse_symbol, default="DOGZ", help="Ticker symbol (default: DOGZ)")
    args = parser.parse_args()
    args.bars = args.bars or BARS.with_name(f"{args.symbol}.csv.gz")
    args.output = args.output or OUTPUT.with_name(f"{args.symbol}_buy_candidates.csv")
    chart = args.chart_timeframe.upper()
    if chart != "1D" and (not chart.isdecimal() or not 1 <= int(chart) <= 1440):
        parser.error("Use chart minutes from 1 to 1440, or 1D.")
    chart_minutes = 1440 if chart == "1D" else int(chart)
    try:
        signals = list(generate(args.bars, chart_minutes, read_float_history(args.float_csv), args.symbol))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(FIELDS)
            writer.writerows(signals)
    except (OSError, ValueError, KeyError, ArithmeticError) as error:
        parser.exit(1, f"{error}\n")
    verified = sum(row[1] == "BUY" for row in signals)
    print(f"{args.symbol}: {verified} buys with float verified, {len(signals) - verified} candidates with float unverified.")
    print(args.output)


if __name__ == "__main__":
    main()
