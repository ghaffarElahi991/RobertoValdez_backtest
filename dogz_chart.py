"""Build the self-contained HTML report for a vectorbt DOGZ run."""

import csv
import json
import math
from bisect import bisect_left, bisect_right
from pathlib import Path

from plotly.offline import get_plotlyjs

from replay_dogz_exits import BAND_MINUTES, CARRY_MINUTES, OPEN_MINUTE, bars_with_bands, minute_of_day, session_minutes


TEMPLATE = Path(__file__).with_name("dogz_chart.html")
LIGHTWEIGHT_VENDOR = TEMPLATE.parent / "vendor" / "lightweight-charts"
LIGHTWEIGHT_SCRIPT = LIGHTWEIGHT_VENDOR / "lightweight-charts-5.3.0.js"
LIGHTWEIGHT_LICENSE_FILES = (LIGHTWEIGHT_VENDOR / "NOTICE", LIGHTWEIGHT_VENDOR / "LICENSE")
SIGNAL_METRICS = ("last_price", "previous_close", "last_pct", "float_shares", "uvol_pct",
                  "slice_volume", "average_slice_volume", "session_volume", "money_flow_usd")


def require_report_assets():
    missing = [path for path in (TEMPLATE, LIGHTWEIGHT_SCRIPT, *LIGHTWEIGHT_LICENSE_FILES) if not path.is_file()]
    if missing:
        paths = ", ".join(str(path) for path in missing)
        raise FileNotFoundError(f"Missing backtest report assets: {paths}. Copy them from the backtest source checkout.")


def signal_metrics(path):
    def number(text):
        if not text:
            return None
        value = float(text)
        return value if math.isfinite(value) else None

    with path.open(encoding="utf-8-sig", newline="") as file:
        return {
            row["signal_time_et"][:16]: {
                name: number(row.get(name, "")) for name in SIGNAL_METRICS
            } for row in csv.DictReader(file)
        }


def trade_sessions(bars, trades, indicator):
    if not trades:
        return {}
    days = sorted({bar.time.date().isoformat() for bar in bars})
    sessions = {}
    for index, trade in enumerate(trades, start=1):
        start = trade["entry_minute_et"][:10]
        end = (trade["exit_fill_minute_et"] or days[-1])[:10]
        trade["id"] = index
        trade["days"] = days[bisect_left(days, start):bisect_right(days, end)]
        sessions.update((day, {"bars": []}) for day in trade["days"] if day not in sessions)

    minute_bars = bars_with_bands(bars) if indicator is None else ((bar, None, None) for bar in bars)
    for bar, levels, carried in minute_bars:
        day = bar.time.date()
        session = sessions.get(day.isoformat())
        if session is None:
            continue
        session["regular_close"] = OPEN_MINUTE + session_minutes(day)
        row = [minute_of_day(bar.time), bar.open, bar.high, bar.low, bar.close, bar.volume]
        if indicator is None:
            row.extend(levels.get(minutes) for minutes in BAND_MINUTES)
            row.extend(carried.get(minutes) for minutes in CARRY_MINUTES)
        else:
            row.extend(indicator.chart_values(bar.time))
        session["bars"].append([round(value, 8) if isinstance(value, float) else value for value in row])
    return sessions


def write_chart(path, bars, report, equity, drawdown, signals_path, initial_cash, fee_bps, skipped_vwap, *, indicator=None, symbol="DOGZ"):
    trades = json.loads(report.to_json(orient="records", double_precision=12))
    sessions = trade_sessions(bars, trades, indicator)
    metrics = signal_metrics(signals_path) if trades else {}
    describe_trigger = getattr(indicator, "chart_trigger_details", None)
    for trade in trades:
        trade["signal"] = metrics.get(trade["signal_time_et"][:16], {})
        if describe_trigger is not None:
            trade["trigger_details"] = describe_trigger(trade)

    days = equity.index.date
    final_equity = equity.groupby(days).last()
    low_water = drawdown.groupby(days).min()
    performance = [[day.isoformat(), round(value, 6), round(low_water[day] * 100, 6)]
                   for day, value in final_equity.items()]
    data = {
        "trades": trades,
        "indicator": {
            "slug": indicator.slug, "name": indicator.name, "series": indicator.chart_series,
            "context": indicator.chart_context, "exit_rules": indicator.exit_rules,
        } if indicator else None,
        "skipped_vwap": [
            {"signal_time_et": skip.signal.time.isoformat(), "entry_minute_et": skip.entry.time.isoformat(),
             "entry_price": skip.entry.open, "band_timeframe_minutes": skip.band_minutes,
             "band_price": round(skip.band_price, 8)}
            for skip in skipped_vwap
        ],
        "sessions": sessions,
        "performance": performance,
        "initial_equity": initial_cash,
        "ending_equity": float(equity.iloc[-1]),
        "max_drawdown_pct": float(drawdown.min()) * 100,
        "fee_bps": fee_bps,
    }
    payload = json.dumps(data, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    page = TEMPLATE.read_text(encoding="utf-8").replace("__TICKER__", symbol).replace("__REPORT_DATA__", payload)
    lightweight = LIGHTWEIGHT_SCRIPT.read_text(encoding="utf-8")
    license_text = "\n\n".join(file.read_text(encoding="utf-8") for file in LIGHTWEIGHT_LICENSE_FILES)
    page = page.replace("__LIGHTWEIGHT_LICENSE__", license_text).replace("__LIGHTWEIGHT_JS__", lightweight)
    path.write_text(page.replace("__PLOTLY_JS__", get_plotlyjs()), encoding="utf-8")
