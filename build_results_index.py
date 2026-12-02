"""Build a browser-friendly index of saved backtest reports."""

import argparse
import fcntl
import os
import re
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote


DEFAULT_OUTPUT = Path(__file__).resolve().parent / "data" / "vectorbt"
STRATEGIES = {
    "": "VWAP +3σ",
    "cloud_midline": "Cloud midline",
    "cloud_upper": "Cloud upper band",
    "cloud_either": "Cloud combined",
    "radar_maestro": "Radar Maestro",
    "cima": "Salida Única en Cima",
}
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.-]*")
PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Backtest results</title>
  <style>
    :root { color-scheme: dark; font: 16px/1.5 system-ui, sans-serif; background: #0c121e; color: #eef2fb; }
    body { margin: 0; }
    main { max-width: 47rem; padding: clamp(1rem, 5vw, 3.5rem); margin: 0 auto; }
    h1 { font-size: clamp(2rem, 5vw, 3rem); letter-spacing: -.035em; margin: 0; }
    p { color: #a8b6cc; margin: .4rem 0 1.75rem; }
    details { background: #151d2d; border: 1px solid #293950; border-radius: .75rem; margin: .75rem 0; }
    summary { cursor: pointer; padding: 1rem; border-radius: .75rem; }
    summary:hover, a:hover { background: #1e2c42; }
    summary::marker { color: #90c3ff; }
    summary strong { margin-left: .45rem; letter-spacing: .035em; }
    summary span { float: right; color: #a8b6cc; font-size: .875rem; }
    ul { list-style: none; padding: .35rem; margin: 0 .6rem .6rem; border-top: 1px solid #293950; }
    a { display: flex; align-items: baseline; gap: .5rem 1rem; flex-wrap: wrap; justify-content: space-between;
        padding: .6rem .65rem; border-radius: .4rem; color: #a9ceff; text-decoration: none; }
    a:hover .strategy { text-decoration: underline; }
    a small { color: #a8b6cc; }
    :focus-visible { outline: 2px solid #90c3ff; outline-offset: 2px; }
  </style>
</head>
<body>
  <main>
    <h1>Backtest results</h1>
    <!--RESULTS-->
  </main>
</body>
</html>
"""


def find_reports(output_dir):
    reports = {}
    for path in sorted(output_dir.rglob("*_report.html")):
        relative = path.relative_to(output_dir)
        if any(part.startswith(".") for part in relative.parts) or not path.is_file():
            continue
        stem = path.name.removesuffix("_report.html")
        provisional = stem.endswith("_provisional")
        symbol, _, strategy = stem.removesuffix("_provisional").partition("_")
        if not SYMBOL.fullmatch(symbol):
            continue
        versions = reports.setdefault(symbol, {})
        key = strategy, provisional
        modified = path.stat().st_mtime_ns
        if key not in versions or modified > versions[key][0]:
            versions[key] = modified, relative
    return reports


def render_reports(reports):
    if not reports:
        return "<p>No strategy reports in this folder yet. Run a backtest with <code>--report</code>.</p>"
    sections = ['<p>Select a symbol, then choose a strategy to open its report.</p>']
    for symbol, versions in sorted(reports.items()):
        sections.append(f"<details><summary><strong>{escape(symbol)}</strong> "
                        f"<span>{len(versions)} {'report' if len(versions) == 1 else 'reports'}</span></summary><ul>")
        for (strategy, provisional), (_, path) in sorted(versions.items()):
            name = STRATEGIES.get(strategy, strategy.replace("_", " ").title())
            variant = "<small>Provisional</small>" if provisional else ""
            href = quote(path.as_posix())
            sections.append(f'<li><a href="{href}">'
                            f'<span class="strategy">{escape(name)}</span>{variant}</a></li>')
        sections.append("</ul></details>")
    return "\n    ".join(sections)


def write_results_index(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "index.html"
    # Serialize refreshes when multiple backtests finish in the same directory.
    directory = os.open(output_dir, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        page = PAGE.replace("<!--RESULTS-->", render_reports(find_reports(output_dir)))
        with TemporaryDirectory(prefix=".results-index-", dir=output_dir) as temporary:
            staged = Path(temporary) / target.name
            staged.write_text(page, encoding="utf-8")
            staged.replace(target)
    finally:
        os.close(directory)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT,
                        help="Folder containing saved HTML reports")
    args = parser.parse_args()
    try:
        print(write_results_index(args.output_dir).resolve())
    except OSError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
