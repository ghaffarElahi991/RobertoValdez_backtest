"""Backtest MOMO buys with the Cloud Band 7-period, +3σ upper-band exit."""

from backtest_dogz_vectorbt import main


if __name__ == "__main__":
    main(cloud_mode="upper")
