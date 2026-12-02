"""Salida Única en Cima on confirmed one-minute market bars."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from math import fsum

from close_based_exits import update_close_exit


RSI_PERIODS = 14
RSI_THRESHOLD = 68
RSI_RESET = RSI_THRESHOLD - 5
HIGH_LOOKBACK = 10
MIN_WICK_FRACTION = 0.40
REJECTION_FRACTION = 0.35
CIMA_EXIT = "CIMA_ABSORPTION_EXHAUSTION"


def wilder_rsi(closes, length=RSI_PERIODS):
    values = [None] * len(closes)
    if len(closes) <= length:
        return values

    changes = [closes[index] - closes[index - 1] for index in range(1, length + 1)]
    gain = fsum(max(change, 0) for change in changes) / length
    loss = fsum(max(-change, 0) for change in changes) / length
    alpha = 1 / length
    for index in range(length, len(closes)):
        if index > length:
            change = closes[index] - closes[index - 1]
            gain = alpha * max(change, 0) + (1 - alpha) * gain
            loss = alpha * max(-change, 0) + (1 - alpha) * loss
        values[index] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return values


@dataclass(frozen=True)
class CimaMinute:
    rsi: float | None
    prior_rsi: float | None
    prior_high: float | None
    wick_fraction: float
    rejection_price: float
    triggered: bool


def cima_minutes(bars):
    rsi_values = wilder_rsi([bar.close for bar in bars])
    previous_highs = deque(maxlen=HIGH_LOOKBACK)
    prior_rsi = None
    signaled = False
    minutes = {}
    for bar, rsi in zip(bars, rsi_values, strict=True):
        if rsi is not None and rsi < RSI_RESET:
            signaled = False

        prior_high = max(previous_highs) if len(previous_highs) == HIGH_LOOKBACK else None
        candle_range = bar.high - bar.low
        wick_fraction = (bar.high - max(bar.open, bar.close)) / candle_range if candle_range > 0 else 0.0
        rejection_price = bar.high - candle_range * REJECTION_FRACTION
        exhausted = (rsi is not None and rsi >= RSI_THRESHOLD) or (
            prior_rsi is not None and prior_rsi >= RSI_THRESHOLD
        )
        triggered = (
            not signaled and exhausted and prior_high is not None and bar.high >= prior_high
            and wick_fraction >= MIN_WICK_FRACTION and bar.close < bar.high and bar.close < rejection_price
        )
        if triggered:
            signaled = True
        minutes[bar.time] = CimaMinute(rsi, prior_rsi, prior_high, wick_fraction, rejection_price, triggered)
        previous_highs.append(bar.high)
        prior_rsi = rsi
    return minutes


class CimaExit:
    name = "Salida Única en Cima"
    slug = "cima"
    exit_rules = ((CIMA_EXIT, "Cima"),)
    chart_context = "Cima checks on completed 1-minute bars"
    chart_series = (
        {"name": "Prior 10-bar high", "color": "#f3bb72", "style": "Dashed"},
        {"name": "RSI 14", "color": "#caa5ff", "style": "Solid", "pane": 2, "format": "number",
         "range": (0, 100), "guides": (
             {"value": RSI_THRESHOLD, "label": "Threshold", "color": "#f3bb72"},
             {"value": RSI_RESET, "label": "Reset", "color": "#77a5ff"},
         )},
    )

    def __init__(self, bars):
        self.minutes = cima_minutes(bars)

    def chart_values(self, stamp):
        minute = self.minutes[stamp]
        return minute.prior_high, minute.rsi

    def chart_trigger_details(self, trade):
        if trade["exit_reason"] != CIMA_EXIT:
            return []
        minute = self.minutes[datetime.fromisoformat(trade["exit_trigger_minute_et"])]
        return [
            ("RSI at trigger", minute.rsi, "number"),
            ("Previous RSI", minute.prior_rsi, "number"),
            ("Upper wick", minute.wick_fraction * 100, "percent"),
            ("Rejection cutoff", minute.rejection_price, "price"),
        ]

    def condition(self, bar):
        minute = self.minutes[bar.time]
        if minute.triggered:
            return CIMA_EXIT, 1, minute.prior_high
        return None

    def update(self, trade, bar, _vwap_levels):
        update_close_exit(trade, bar, self.condition)
