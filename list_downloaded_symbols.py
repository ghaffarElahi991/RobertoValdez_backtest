"""List symbols with locally downloaded Massive minute-bar files."""

import argparse
import re
import sys
from pathlib import Path


DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data" / "massive" / "tickers"
TICKER_FILE = re.compile(r"([A-Z0-9][A-Z0-9.-]*)\.csv\.gz")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR,
                        help="Directory containing the downloaded ticker files")
    args = parser.parse_args()
    if not args.data_dir.is_dir():
        parser.exit(1, f"Market data directory not found: {args.data_dir}\n")

    symbols = []
    for path in args.data_dir.iterdir():
        match = TICKER_FILE.fullmatch(path.name)
        if match and path.is_file() and path.stat().st_size > 0:
            symbols.append(match[1])

    if symbols:
        print("\n".join(sorted(symbols)))
    else:
        print(f"No downloaded ticker files found in {args.data_dir}.", file=sys.stderr)


if __name__ == "__main__":
    main()
