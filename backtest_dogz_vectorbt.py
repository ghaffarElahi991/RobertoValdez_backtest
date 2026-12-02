"""Run the MOMO DOGZ strategy with vectorbt portfolio accounting."""

import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd
import vectorbt as vbt
from numba import njit
from vectorbt.portfolio import nb
from vectorbt.portfolio.enums import Direction, NoOrder, SizeType

from build_results_index import DEFAULT_OUTPUT, write_results_index
from cloud_exits import CLOUD_MODES, CloudExit
from generate_dogz_buy_signals import parse_symbol
from replay_dogz_exits import BARS, FIELDS, OUTPUT, Trade, read_bars, read_signals, replay


ENTRY_FRACTION = 0.02
PORTFOLIO_FIELDS = ("shares", "entry_notional_usd", "fees_usd", "pnl_usd", "net_trade_return_pct")


@njit
def exit_or_entry(context, buy_prices, sell_prices, fees):
    column = context.from_col
    minute = context.i
    buy_price = buy_prices[minute]
    sell_price = sell_prices[minute]
    holding = context.last_position[column] > 0

    if context.call_idx == 0 and not holding and not np.isnan(buy_price):
        # With one symbol and a flat position, available cash equals account equity.
        return column, nb.order_nb(
            size=ENTRY_FRACTION, size_type=SizeType.Percent, direction=Direction.LongOnly,
            price=buy_price, fees=fees, min_size=1.0, size_granularity=1.0,
        )
    if context.call_idx < 2 and holding and not np.isnan(sell_price):
        return column, nb.close_position_nb(price=sell_price, fees=fees)
    return -1, NoOrder


def simulate(bars, trades, initial_cash, fee_rate, symbol="DOGZ"):
    index = pd.DatetimeIndex([bar.time for bar in bars], name="minute_et")
    close = pd.Series([bar.close for bar in bars], index=index, name=symbol)
    buy_prices = np.full(len(index), np.nan)
    sell_prices = np.full(len(index), np.nan)
    trades_by_entry = {}
    for trade in trades:
        entry_idx = index.get_loc(trade.entry.time)
        buy_prices[entry_idx] = trade.entry.open
        trades_by_entry[entry_idx] = trade
        if trade.fill is not None:
            sell_prices[index.get_loc(trade.fill.time)] = trade.fill_price

    # Flexible orders preserve the entry then exit sequence even within one minute.
    portfolio = vbt.Portfolio.from_order_func(
        close, exit_or_entry, buy_prices, sell_prices, fee_rate, flexible=True,
        init_cash=initial_cash, max_orders=max(1, len(trades) * 2),
    )
    return portfolio, trades_by_entry


def trade_report(portfolio, trades_by_entry, symbol="DOGZ"):
    rows = []
    for record in portfolio.trades.records.to_dict("records"):
        trade = trades_by_entry[record["entry_idx"]]
        rows.append((*trade.row(symbol), record["size"], record["entry_price"] * record["size"],
                     record["entry_fees"] + record["exit_fees"], record["pnl"], record["return"] * 100))
    report = pd.DataFrame(rows, columns=(*FIELDS, *PORTFOLIO_FIELDS))
    return report.astype({"band_timeframe_minutes": "Int64", "shares": "Int64"})


def run_backtest(bars, signals, initial_cash, fee_rate, update_trade=Trade.update, *, symbol="DOGZ"):
    candidates = list(signals)
    rejected = 0
    while True:
        result = replay(bars, candidates, update_trade)
        portfolio, schedule = simulate(bars, result.trades, initial_cash, fee_rate, symbol)
        filled = set(portfolio.trades.records["entry_idx"])
        unfilled = len(schedule) - len(filled)
        if not (unfilled and result.skipped_open):
            return portfolio, trade_report(portfolio, schedule, symbol), result, rejected + unfilled

        # A rejected buy never occupied the slot. Reevaluate earlier skipped candidates in order.
        first_rejected = next(trade for index, trade in schedule.items() if index not in filled)
        candidates.remove(first_rejected.signal)
        rejected += 1


def main(cloud_mode=None, *, exit_model=None):
    strategy_name = exit_model.name if exit_model is not None else CLOUD_MODES.get(cloud_mode)
    description = f"Run the MOMO DOGZ backtest with the {strategy_name} exit." if strategy_name else __doc__
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--symbol", type=parse_symbol, default="DOGZ", help="Ticker symbol (default: DOGZ)")
    parser.add_argument("--bars", type=Path, help="Massive 1-minute CSV.gz")
    parser.add_argument("--signals", type=Path, help="CSV from generate_dogz_buy_signals.py")
    parser.add_argument("--include-unverified", action="store_true", help="Include provisional entries with missing float")
    parser.add_argument("--initial-cash", type=float, default=10_000.0, help="Starting USD equity (default: 10000)")
    parser.add_argument("--fee-bps", type=float, default=0.0, help="Fee per side in basis points (default: 0)")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT, help="Directory for trades and daily equity CSVs")
    parser.add_argument("--report", action="store_true", help="Generate an interactive HTML chart alongside the CSVs")
    if cloud_mode is not None:
        parser.add_argument("--exit-rule", choices=CLOUD_MODES, default=cloud_mode,
                            help="Use one Cloud condition, or either condition to match the Pine rule")
    args = parser.parse_args()
    args.bars = args.bars or BARS.with_name(f"{args.symbol}.csv.gz")
    args.signals = args.signals or OUTPUT.with_name(f"{args.symbol}_buy_candidates.csv")
    if not math.isfinite(args.initial_cash) or args.initial_cash <= 0:
        parser.error("--initial-cash must be finite and positive.")
    if not math.isfinite(args.fee_bps) or not 0 <= args.fee_bps < 10_000:
        parser.error("--fee-bps must be at least 0 and below 10000.")

    try:
        if args.report:
            from dogz_chart import require_report_assets, write_chart

            require_report_assets()
        bars = list(read_bars(args.bars, args.symbol))
        if not bars:
            raise ValueError(f"The input contains no {args.symbol} bars in the replay sessions.")
        signals = read_signals(args.signals, args.include_unverified, args.symbol)
        indicator = None
        if exit_model is not None:
            indicator = exit_model(bars)
        elif cloud_mode is not None:
            indicator = CloudExit(bars, args.exit_rule)
        portfolio, report, result, unfilled = run_backtest(
            bars, signals, args.initial_cash, args.fee_bps / 10_000, indicator.update if indicator else Trade.update,
            symbol=args.symbol,
        )
        equity = portfolio.value().rename("equity_usd")
        drawdown = equity / equity.cummax().clip(lower=args.initial_cash) - 1
        daily = equity.groupby(equity.index.date).last()

        args.output_dir.mkdir(parents=True, exist_ok=True)
        prefix = f"{args.symbol}_{indicator.slug}" if indicator else args.symbol
        if args.include_unverified:
            prefix += "_provisional"
        trade_path = args.output_dir / f"{prefix}_trades.csv"
        equity_path = args.output_dir / f"{prefix}_daily_equity.csv"
        report.to_csv(trade_path, index=False, float_format="%.8f")
        daily.to_csv(equity_path, index_label="date_et", float_format="%.8f")
        if args.report:
            chart_path = args.output_dir / f"{prefix}_report.html"
            write_chart(chart_path, bars, report, equity, drawdown, args.signals, args.initial_cash, args.fee_bps,
                        result.skipped_vwap, indicator=indicator, symbol=args.symbol)
            index_path = write_results_index(args.output_dir)
    except (OSError, ValueError, KeyError, ArithmeticError) as error:
        parser.exit(1, f"{error}\n")

    closed = report[report["trade_status"] == "CLOSED"]
    exit_counts = closed["exit_reason"].value_counts()
    unverified = (report["signal_status"] == "FLOAT_UNVERIFIED").sum()
    strategy = indicator.name if indicator else "VWAP"
    print(f"{args.symbol} vectorbt ({strategy}): {len(signals)} eligible signals, {len(report)} entries ({unverified} float unverified).")
    rules = indicator.exit_rules if indicator else [("VWAP_UPPER_3SD", "VWAP")]
    breakdown = ", ".join(f"{exit_counts.get(key, 0)} {label}" for key, label in [*rules, ("STOP_5_PERCENT", "stop")])
    print(f"{len(closed)} closed ({breakdown}), {len(report) - len(closed)} still open.")
    print(f"Skipped signals: {len(result.skipped_vwap)} at or above VWAP +3σ, "
          f"{result.skipped_open} while managing a position, {result.without_bar} without a later regular-session bar. "
          f"Unfilled entries: {unfilled}.")
    print(f"Equity ${args.initial_cash:,.2f} → ${float(equity.iloc[-1]):,.2f} "
          f"({float(portfolio.total_return()):+.2%}), max drawdown {float(drawdown.min()):.2%}.")
    if not signals and not args.include_unverified:
        print("No float-verified buy signals. Use --include-unverified for a provisional replay.")
    print(trade_path)
    print(equity_path)
    if args.report:
        print(chart_path)
        print(index_path)


if __name__ == "__main__":
    main()
