# RobertoValdez_backtest

## Browse saved results

Open `data/vectorbt/index.html` in a browser and expand a symbol to see its strategy reports.
Backtests run with `--report` refresh this page automatically. To build or refresh it
after copying existing reports into the folder, run:

```bash
python3 build_results_index.py
```

For a different report folder, pass `--output-dir path/to/results`.
Keep the index and reports together when copying them to another machine.
