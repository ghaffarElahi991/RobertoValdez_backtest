#!/usr/bin/env bash
set -euo pipefail

backtest_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
python_bin="${PYTHON_BIN:-python3}"
venv_python="$backtest_dir/.venv/bin/python"

install_system_packages() {
    if ! command -v apt-get >/dev/null; then
        printf 'Install these system packages with your package manager: %s\n' "$*" >&2
        exit 1
    fi

    local apt=(apt-get)
    if (( EUID != 0 )); then
        apt=(sudo apt-get)
    fi
    "${apt[@]}" update
    "${apt[@]}" install -y "$@"
}

if [[ ! -x "$venv_python" ]] && ! command -v "$python_bin" >/dev/null; then
    if [[ "$python_bin" != python3 ]]; then
        printf 'Python executable not found: %s\n' "$python_bin" >&2
        exit 1
    fi
    install_system_packages python3 python3-venv
fi

if [[ -x "$venv_python" ]]; then
    python_bin="$venv_python"
fi
"$python_bin" -c '
import sys
if not (3, 11) <= sys.version_info[:2] < (3, 15):
    sys.exit("VectorBT requires Python 3.11 through 3.14. Set PYTHON_BIN to a compatible interpreter for a new backtest environment.")
'

packages=()
if [[ ! -x "$venv_python" ]] && ! "$python_bin" -c 'import ensurepip' 2>/dev/null; then
    python_version="$("$python_bin" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
    packages+=("python${python_version}-venv")
fi
if ! command -v rclone >/dev/null; then
    packages+=(rclone)
fi
if ! command -v gzip >/dev/null; then
    packages+=(gzip)
fi
if ! command -v grep >/dev/null; then
    packages+=(grep)
fi
if (( ${#packages[@]} )); then
    install_system_packages "${packages[@]}"
fi

if [[ ! -x "$venv_python" ]]; then
    "$python_bin" -m venv "$backtest_dir/.venv"
fi
"$venv_python" -m pip install -r "$backtest_dir/requirements.txt"
"$venv_python" -m pip check
"$venv_python" -c 'import numba, numpy, pandas, plotly, vectorbt; from zoneinfo import ZoneInfo; ZoneInfo("America/New_York")'
printf 'Backtest dependencies are ready in %s\n' "$backtest_dir/.venv"
