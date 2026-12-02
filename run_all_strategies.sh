#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Usage: bash backtest/run_all_strategies.sh SYMBOL [backtest options]" >&2
    exit 2
fi

backtest_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
python="$backtest_dir/.venv/bin/python"
symbol="$1"
shift

"$python" "$backtest_dir/generate_dogz_buy_signals.py" --symbol "$symbol"
"$python" "$backtest_dir/backtest_dogz_vectorbt.py" --symbol "$symbol" "$@"
for rule in midline upper either; do
    "$python" "$backtest_dir/backtest_dogz_cloud_midline.py" --symbol "$symbol" --exit-rule "$rule" "$@"
done
"$python" "$backtest_dir/backtest_dogz_radar_maestro.py" --symbol "$symbol" "$@"
"$python" "$backtest_dir/backtest_dogz_cima.py" --symbol "$symbol" "$@"
