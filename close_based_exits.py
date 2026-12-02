"""Market data and order handling shared by the close-confirmed exit rules."""

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from replay_dogz_exits import sell_limit_price


def rolling_population(closes, periods):
    basis = np.full(len(closes), np.nan)
    deviation = np.full(len(closes), np.nan)
    if len(closes) >= periods:
        samples = sliding_window_view(np.asarray(closes, dtype="float64"), periods)
        anchor = samples[:, 0]
        # Center each window to keep the deviation at exactly zero for flat prices.
        offsets = samples - anchor[:, None]
        basis[periods - 1:] = anchor + offsets.mean(axis=1)
        deviation[periods - 1:] = offsets.std(axis=1)
    return basis, deviation


def update_close_exit(trade, bar, condition):
    """Use a confirmed minute for the signal and the next observed minute for its order."""
    stop_hit = bar.low <= trade.stop
    if trade.trigger is not None:
        if trade.limit is None:
            if bar.session == "REGULAR":
                trade.fill, trade.fill_price = bar, bar.open
                return
            # A signal at the regular close needs a sell limit in the next extended session.
            trade.limit = sell_limit_price(trade.trigger.close)
        if trade.reason == "STOP_5_PERCENT" or bar.open >= trade.limit or not stop_hit:
            trade.fill_limit(bar)
            return
        # A pending indicator limit did not fill at the open. A newly touched stop takes priority.
        trade.limit = None

    if stop_hit:
        trade.execute_touch(bar, trade.stop_exit(min(bar.open, trade.stop)))
        return

    signal = condition(bar)
    if signal is not None:
        trade.reason, trade.band_minutes, trade.threshold = signal
        trade.trigger = bar
        if bar.session != "REGULAR":
            trade.limit = sell_limit_price(bar.close)
