"""Replay DOGZ buy signals against the 5% stop and first +3σ VWAP-band touch."""

import argparse
import csv
import gzip
import math
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
from itertools import groupby
from pathlib import Path

from generate_dogz_buy_signals import BARS, NEW_YORK, OPEN_MINUTE, OUTPUT, session_minutes, split_price_factor


ANCHOR_MINUTE = 4 * 60
BAND_MINUTES = (30, 60, 120, 240)
CARRY_MINUTES = (120, 240)
MIN_CLOSED_CANDLES = 2  # As in tradingview/vmap.py.
STOP_FRACTION = Decimal("0.95")


def minute_of_day(stamp):
    return stamp.hour * 60 + stamp.minute


def after_hours_close(day):
    return (17 if session_minutes(day) == 210 else 20) * 60


@dataclass(frozen=True)
class Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def session(self):
        minute = minute_of_day(self.time)
        if minute < OPEN_MINUTE:
            return "PREMARKET"
        if minute >= OPEN_MINUTE + session_minutes(self.time.date()):
            return "AFTER_HOURS"
        return "REGULAR"


def read_bars(path, symbol="DOGZ"):
    previous = None
    with gzip.open(path, "rt", encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            if row["ticker"] != symbol:
                raise ValueError(f"The input must contain {symbol} bars only.")
            stamp = datetime.fromtimestamp(int(row["window_start"]) // 10**9, NEW_YORK)
            if previous is not None and stamp <= previous:
                raise ValueError(f"{symbol} bars must have unique timestamps in chronological order.")
            previous = stamp
            day = stamp.date()
            if not ANCHOR_MINUTE <= minute_of_day(stamp) < after_hours_close(day):
                continue
            factor = split_price_factor(symbol, day)
            yield Bar(stamp, *(float(row[key]) * factor for key in ("open", "high", "low", "close")),
                      float(row["volume"]) / factor)


@dataclass
class Candle:
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Band:
    minutes: int
    bucket: int = -1
    candle: Candle | None = None
    closed: int = 0
    weight: float = 0.0
    mean: float = 0.0
    squared_deviation: float = 0.0

    def with_current_candle(self):
        if self.candle is None:
            return self.weight, self.mean, self.squared_deviation
        candle = self.candle
        typical_price = (candle.high + candle.low + candle.close) / 3
        weight = self.weight + candle.volume
        delta = typical_price - self.mean
        mean = self.mean + delta * candle.volume / weight
        squared_deviation = self.squared_deviation + delta * delta * self.weight * candle.volume / weight
        return weight, mean, squared_deviation

    def advance(self, offset):
        bucket = offset // self.minutes
        if bucket != self.bucket and self.candle is not None:
            self.weight, self.mean, self.squared_deviation = self.with_current_candle()
            self.closed += 1
            self.candle = None
        self.bucket = bucket

    def add(self, bar):
        if bar.volume <= 0:
            return
        if self.candle is None:
            self.candle = Candle(bar.high, bar.low, bar.close, bar.volume)
        else:
            self.candle.high = max(self.candle.high, bar.high)
            self.candle.low = min(self.candle.low, bar.low)
            self.candle.close = bar.close
            self.candle.volume += bar.volume

    def upper(self):
        if self.closed < MIN_CLOSED_CANDLES:
            return None
        weight, mean, squared_deviation = self.with_current_candle()
        if squared_deviation > 0:
            return mean + 3 * math.sqrt(squared_deviation / weight)
        return None


def refresh_levels(windows, levels, offset):
    for window in windows:
        window.advance(offset)
        upper = window.upper()
        if upper is not None:
            levels[window.minutes] = upper


@dataclass(frozen=True)
class Signal:
    time: datetime
    status: str


def read_signals(path, include_unverified, symbol="DOGZ"):
    with path.open(encoding="utf-8-sig", newline="") as file:
        signals = []
        for row in csv.DictReader(file):
            if row["ticker"] != symbol:
                raise ValueError(f"The entry CSV must contain {symbol} signals only.")
            status = row["status"]
            if status == "BUY" or (include_unverified and status == "FLOAT_UNVERIFIED"):
                stamp = datetime.fromisoformat(row["signal_time_et"])
                if stamp.tzinfo is None:
                    raise ValueError(f"{symbol} signal timestamps must include a time zone.")
                signals.append(Signal(stamp.astimezone(NEW_YORK), status))
    return sorted(signals, key=lambda signal: signal.time)


def first_vwap_band(levels):
    return min(levels.items(), key=lambda level: (level[1], level[0]), default=None)


def sell_limit_price(price):
    tick = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return float(Decimal(str(price)).quantize(tick, rounding=ROUND_FLOOR))


@dataclass
class Trade:
    signal: Signal
    entry: Bar
    stop: float = field(init=False)
    reason: str = ""
    band_minutes: int | None = None
    threshold: float | None = None
    trigger: Bar | None = None
    limit: float | None = None
    fill: Bar | None = None
    fill_price: float | None = None

    def __post_init__(self):
        self.stop = float(Decimal(str(self.entry.open)) * STOP_FRACTION)

    def update(self, bar, levels):
        if self.trigger is not None:
            # Require a later minute for a fill. OHLCV gives no post-submission trade order.
            self.fill_limit(bar)
            return

        first_band = first_vwap_band(levels)
        if bar.open <= self.stop:
            price = self.stop_exit(bar.open)
        elif first_band and bar.open >= first_band[1]:
            price = self.band_exit(first_band, bar.open)
        elif bar.low <= self.stop:
            # When both levels are inside the minute, their order is unknown. Use the stop.
            price = self.stop_exit(self.stop)
        elif first_band and bar.high >= first_band[1]:
            price = self.band_exit(first_band, first_band[1])
        else:
            return

        self.execute_touch(bar, price)

    def fill_limit(self, bar):
        if self.limit is not None and bar.high >= self.limit:
            self.fill, self.fill_price = bar, self.limit

    def execute_touch(self, bar, price):
        self.trigger = bar
        if bar.session == "REGULAR":
            self.fill, self.fill_price = bar, price
        else:
            # Simulate a single extended-hours sell limit at the observed trigger price.
            self.limit = sell_limit_price(price)

    def stop_exit(self, price):
        self.reason, self.threshold = "STOP_5_PERCENT", self.stop
        self.band_minutes = None
        return price

    def band_exit(self, band, price):
        self.reason = "VWAP_UPPER_3SD"
        self.band_minutes, self.threshold = band
        return price

    @property
    def status(self):
        if self.fill is not None:
            return "CLOSED"
        return "EXIT_PENDING" if self.trigger else "OPEN"

    def row(self, symbol="DOGZ"):
        return_pct = None if self.fill_price is None else (self.fill_price / self.entry.open - 1) * 100
        return (
            symbol, self.signal.status, self.status, self.signal.time.isoformat(), self.entry.time.isoformat(),
            self.entry.open, self.stop, self.reason, self.band_minutes,
            None if self.threshold is None else round(self.threshold, 8),
            self.trigger.time.isoformat() if self.trigger else None, self.trigger.session if self.trigger else None,
            self.limit, self.fill.time.isoformat() if self.fill else None, self.fill.session if self.fill else None,
            None if self.fill_price is None else round(self.fill_price, 8),
            None if return_pct is None else round(return_pct, 4),
        )


FIELDS = (
    "ticker", "signal_status", "trade_status", "signal_time_et", "entry_minute_et", "entry_price",
    "stop_price", "exit_reason", "band_timeframe_minutes", "exit_threshold", "exit_trigger_minute_et",
    "exit_trigger_session", "exit_limit_price", "exit_fill_minute_et", "exit_fill_session", "exit_price",
    "return_pct",
)


def bars_with_bands(bars):
    """Yield each minute with the VWAP levels available before that minute trades."""
    carried = {}
    for day, minutes in groupby(bars, key=lambda bar: bar.time.date()):
        levels = {}
        windows = [Band(duration) for duration in BAND_MINUTES]
        for bar in minutes:
            refresh_levels(windows, levels, minute_of_day(bar.time) - ANCHOR_MINUTE)
            yield bar, levels.copy(), carried.copy()
            for window in windows:
                window.add(bar)
        refresh_levels(windows, levels, after_hours_close(day) - ANCHOR_MINUTE)
        for duration in CARRY_MINUTES:
            if duration in levels:
                carried[duration] = levels[duration]


@dataclass(frozen=True)
class VwapEntrySkip:
    signal: Signal
    entry: Bar
    band_minutes: int
    band_price: float


@dataclass
class ReplayResult:
    trades: list[Trade] = field(default_factory=list)
    skipped_vwap: list[VwapEntrySkip] = field(default_factory=list)
    skipped_open: int = 0
    without_bar: int = 0


def replay(bars, signals, update_trade=Trade.update):
    result = ReplayResult()
    pending_entries = defaultdict(deque)
    for signal in signals:
        pending_entries[signal.time.date()].append(signal)
    if not pending_entries:
        return result
    active = None

    for bar, levels, carried in bars_with_bands(bars):
        day = bar.time.date()
        entries = pending_entries.get(day)
        if bar.session == "REGULAR":
            while entries and entries[0].time <= bar.time:
                signal = entries.popleft()
                if active is not None:
                    result.skipped_open += 1
                    continue
                first_band = first_vwap_band(levels)
                if first_band is not None and bar.open >= first_band[1]:
                    result.skipped_vwap.append(VwapEntrySkip(signal, bar, *first_band))
                else:
                    active = Trade(signal, bar)
                    result.trades.append(active)
        if active is not None:
            # Only a position held across the session boundary can use the prior day's bands.
            eligible = carried | levels if active.entry.time.date() < day else levels
            update_trade(active, bar, eligible)
            if active.fill is not None:
                active = None

    result.without_bar = sum(map(len, pending_entries.values()))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, default=BARS, help="DOGZ Massive 1-minute CSV.gz")
    parser.add_argument("--signals", type=Path, default=OUTPUT, help="CSV from generate_dogz_buy_signals.py")
    parser.add_argument("--include-unverified", action="store_true", help="Include provisional entries with no historical float")
    parser.add_argument("--output", type=Path, help="Trade CSV path (default: backtest/data/signals/)")
    args = parser.parse_args()
    suffix = "provisional_trades" if args.include_unverified else "trades"
    destination = args.output or OUTPUT.with_name(f"DOGZ_{suffix}.csv")

    try:
        signals = read_signals(args.signals, args.include_unverified)
        result = replay(read_bars(args.bars), signals)
        trades = result.trades
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("w", encoding="utf-8", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(FIELDS)
            writer.writerows(trade.row() for trade in trades)
    except (OSError, ValueError, KeyError, ArithmeticError) as error:
        parser.exit(1, f"{error}\n")

    counts = Counter(trade.status for trade in trades)
    reasons = Counter(trade.reason for trade in trades if trade.fill is not None)
    print(f"DOGZ: {len(signals)} eligible signals, {len(trades)} simulated entries, "
          f"{len(result.skipped_vwap)} skipped at or above VWAP +3σ, {result.skipped_open} skipped while in a position, "
          f"{result.without_bar} without a later regular-session bar.")
    print(f"{counts['CLOSED']} closed ({reasons['VWAP_UPPER_3SD']} VWAP, {reasons['STOP_5_PERCENT']} stop), "
          f"{counts['OPEN']} open, {counts['EXIT_PENDING']} with a pending exit.")
    if args.include_unverified:
        print(f"{sum(trade.signal.status == 'FLOAT_UNVERIFIED' for trade in trades)} entries have unverified float.")
    elif not signals:
        print("No float-verified buy signals. Use --include-unverified for a provisional replay.")
    print(destination)


if __name__ == "__main__":
    main()
