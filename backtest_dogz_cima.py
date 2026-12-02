"""Backtest MOMO buys with Salida Única en Cima as the indicator exit."""

from backtest_dogz_vectorbt import main
from cima_exits import CimaExit


if __name__ == "__main__":
    main(exit_model=CimaExit)
