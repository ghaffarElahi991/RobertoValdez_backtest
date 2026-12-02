"""Radar Maestro's resistance touch plus exhaustion exit on historical minutes."""

from datetime import timedelta
from itertools import groupby
from math import isfinite

from close_based_exits import rolling_population, update_close_exit
from replay_dogz_exits import ANCHOR_MINUTE, after_hours_close, minute_of_day


TIMEFRAMES = (1, 30, 60, 120, 240)
COLORS = ("#53deae", "#60d5e8", "#77a5ff", "#caa5ff", "#f3bb72")
MINUTE = timedelta(minutes=1)
RADAR_B3 = "RADAR_B3_EXHAUSTION"
RADAR_B4 = "RADAR_B4_EXHAUSTION"


def timeframe_closes(bars, duration):
    def bucket(bar):
        return bar.time.date(), (minute_of_day(bar.time) - ANCHOR_MINUTE) // duration

    for (day, period), group in groupby(bars, key=bucket):
        last = next(group)
        for bar in group:
            last = bar
        end = min(ANCHOR_MINUTE + (period + 1) * duration, after_hours_close(day))
        yield last.time.replace(hour=end // 60, minute=end % 60), last.close


def resistance_levels(bars, duration):
    if not bars:
        return
    closes = list(timeframe_closes(bars, duration))
    basis, deviation = rolling_population([close for _, close in closes], 20)
    for (available, _), mean, std in zip(closes, basis, deviation, strict=True):
        if isfinite(mean):
            yield available, (float(mean + 3.2 * std), float(mean + 4.0 * std))


def radar_minutes(bars):
    updates = {minutes: iter(resistance_levels(bars, minutes)) for minutes in TIMEFRAMES}
    upcoming = {minutes: next(stream, None) for minutes, stream in updates.items()}
    current = dict.fromkeys(TIMEFRAMES, (None, None))
    previous = None
    snapshots = {}
    for bar in bars:
        confirmed = bar.time + MINUTE
        values = []
        for minutes in TIMEFRAMES:
            event = upcoming[minutes]
            # lookahead_off publishes at the higher-timeframe close. gaps_off carries that value.
            while event is not None and event[0] <= confirmed:
                current[minutes] = event[1]
                event = next(updates[minutes], None)
            upcoming[minutes] = event
            values.extend(current[minutes])
        exhausted = bar.close < bar.open or (
            previous is not None and bar.high > previous.high and bar.close < previous.close
        )
        snapshots[bar.time] = tuple(values), exhausted
        previous = bar
    return snapshots


class RadarMaestroExit:
    name = "Radar Maestro"
    slug = "radar_maestro"
    exit_rules = ((RADAR_B3, "Radar B3"), (RADAR_B4, "Radar B4"))
    chart_context = "Radar levels from completed candles · exhaustion checked on 1m"
    chart_series = tuple(
        {"name": f"{label} B{band}", "color": color, "style": "Solid" if band == 3 else "Dashed",
         "visible": band == 3}
        for label, color in zip(("1m", "30m", "1h", "2h", "4h"), COLORS, strict=True)
        for band in (3, 4)
    )

    def __init__(self, bars):
        self.minutes = radar_minutes(bars)

    def chart_values(self, stamp):
        return self.minutes[stamp][0]

    def condition(self, bar):
        levels, exhausted = self.minutes[bar.time]
        if not exhausted:
            return None
        # If several bands were touched, attribute the signal to the highest resistance reached.
        touched = [(value, index) for index, value in enumerate(levels) if value is not None and bar.high >= value]
        if not touched:
            return None
        level, index = max(touched, key=lambda hit: (hit[0], -hit[1]))
        return (RADAR_B3 if index % 2 == 0 else RADAR_B4), TIMEFRAMES[index // 2], level

    def update(self, trade, bar, _vwap_levels):
        update_close_exit(trade, bar, self.condition)
