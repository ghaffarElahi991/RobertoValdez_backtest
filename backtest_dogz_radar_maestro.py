"""Backtest MOMO buys with Radar Maestro's resistance and exhaustion exit."""

from backtest_dogz_vectorbt import main
from radar_maestro import RadarMaestroExit


if __name__ == "__main__":
    main(exit_model=RadarMaestroExit)
