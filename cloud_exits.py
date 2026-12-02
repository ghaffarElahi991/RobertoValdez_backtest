"""Cloud Band long exits evaluated using observed one-minute OHLC bars."""

from dataclasses import dataclass

import pandas as pd

from close_based_exits import rolling_population, update_close_exit


CLOUD_MIDLINE = "CLOUD_MIDLINE_CROSSUNDER"
CLOUD_UPPER = "CLOUD_UPPER_BB_TOUCH"
CLOUD_MODES = {"midline": "Cloud midline", "upper": "Cloud upper band", "either": "Cloud combined"}


@dataclass(frozen=True)
class CloudMinute:
    midline: float | None
    upper: float | None
    crossed_below: bool


def cloud_minutes(bars):
    closes = pd.Series([bar.close for bar in bars], dtype="float64")
    midline = closes.rolling(100).mean()
    basis, deviation = rolling_population(closes, 7)
    upper = basis + 3.0 * deviation
    crossed_below = closes.lt(midline) & closes.shift(1).ge(midline.shift(1))
    return {
        bar.time: CloudMinute(None if pd.isna(mid) else mid, None if pd.isna(band) else band, bool(crossed))
        for bar, mid, band, crossed in zip(bars, midline, upper, crossed_below, strict=True)
    }


class CloudExit:
    exit_rules = ((CLOUD_MIDLINE, "midline"), (CLOUD_UPPER, "upper band"))
    chart_series = (
        {"name": "Cloud SMA 100", "color": "#caa5ff", "style": "Solid"},
        {"name": "Upper BB 7 ×3", "color": "#60d5e8", "style": "Dashed"},
    )
    chart_context = "Cloud levels from completed 1-minute bars"

    def __init__(self, bars, mode):
        self.mode = mode
        self.slug = f"cloud_{mode}"
        self.name = CLOUD_MODES[mode]
        self.minutes = cloud_minutes(bars)

    def update(self, trade, bar, _vwap_levels):
        update_close_exit(trade, bar, self.condition)

    def condition(self, bar):
        levels = self.minutes[bar.time]
        if self.mode != "upper" and levels.crossed_below:
            return CLOUD_MIDLINE, 1, levels.midline
        if self.mode != "midline" and levels.upper is not None and bar.high >= levels.upper:
            return CLOUD_UPPER, 1, levels.upper
        return None

    def chart_values(self, stamp):
        point = self.minutes[stamp]
        return point.midline, point.upper
