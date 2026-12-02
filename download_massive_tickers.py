import argparse
import csv
import fcntl
import gzip
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

from download_massive import DESTINATION, ROOT, SOURCE, list_files, massive_environment


DEFAULT_SYMBOLS = ("DCX", "MNDR", "VESU", "POM", "DOGZ", "KIDZ")
MASSIVE_DATA = ROOT / "data" / "massive"
OUTPUT = MASSIVE_DATA / "tickers"
NEW_YORK = ZoneInfo("America/New_York")
FIELDS = ("ticker", "volume", "open", "close", "high", "low", "window_start", "transactions")
PROGRESS_INTERVAL = 2

# A grep exit status of 1 means the archive had no matching rows for this day.
FILTER_ARCHIVE = """
set -o pipefail
if [[ -n "$1" ]]; then
    cat -- "$1"
else
    rclone --config /dev/null cat "$2" --retries 1 --low-level-retries 2 --timeout 60s
fi | gzip -dc | {
    LC_ALL=C grep -aE -- "$3"
    result=$?
    if (( result == 1 )); then exit 0; fi
    exit "$result"
}
"""


def cache_path(symbols):
    key = hashlib.sha256(",".join(sorted(symbols)).encode()).hexdigest()[:16]
    return MASSIVE_DATA / ".ticker_cache" / key


def save_progress(progress, phase, **updates):
    progress.update(phase=phase, **updates)
    target = MASSIVE_DATA / ".ticker_progress.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(progress), encoding="utf-8")
    temporary.replace(target)


def read_progress():
    state = MASSIVE_DATA / ".ticker_progress.json"
    if state.is_file():
        return json.loads(state.read_text(encoding="utf-8"))

    # The download originally launched through tee has its range and count in the log.
    log = MASSIVE_DATA / "tickers-download.log"
    if not log.is_file():
        return None
    recent_run = log.read_text(encoding="utf-8").rsplit("Listing Massive minute files from ", 1)[-1]
    range_match = re.match(r"(\d{4}-\d{2}-\d{2}) through (\d{4}-\d{2}-\d{2})", recent_run)
    if not range_match:
        return None
    counts = re.search(r"([\d,]+) sessions found\. Reusing ([\d,]+) completed sessions\.", recent_run)
    return {
        "symbols": DEFAULT_SYMBOLS,
        "start": range_match[1],
        "end": range_match[2],
        "total": int(counts[1].replace(",", "")) if counts else None,
        "reused": int(counts[2].replace(",", "")) if counts else 0,
        "phase": "complete" if "Exports saved in " in recent_run else "downloading",
    }


def progress_line():
    running = False
    try:
        with (MASSIVE_DATA / ".ticker_download.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                running = True
    except FileNotFoundError:
        pass

    progress = read_progress()
    if not progress or progress["total"] is None:
        if not running:
            return "No Massive download progress recorded.", False
        phase = progress.get("phase") if progress else None
        return ("Checking Massive Flat Files date access…" if phase == "checking" else "Listing Massive archives…"), True

    cache = cache_path(progress["symbols"])
    finished = []
    for path in cache.glob("*.csv"):
        if progress["start"] <= path.stem <= progress["end"]:
            try:
                finished.append(path.stat().st_mtime)
            except FileNotFoundError:
                continue
    total = progress["total"]
    completed = min(len(finished), total)
    fraction = completed / total
    filled = int(24 * fraction)
    bar = f"[{'#' * filled}{'-' * (24 - filled)}] {completed:,}/{total:,} sessions ({fraction:.1%})"
    if progress["phase"] == "complete":
        return f"Complete {bar} · CSVs in {progress.get('output', OUTPUT)}", False
    if not running:
        return f"Stopped {bar} · Run the download command to resume.", False
    if completed == total:
        return f"Exporting {bar} · Writing ticker CSVs", True

    in_flight = sum(progress["start"] <= path.stem <= progress["end"] for path in cache.glob("*.part"))
    recent = min(len(finished) - progress["reused"], 30)
    eta = "ETA calculating"
    if recent >= 2:
        sample = sorted(finished)[-recent:]
        elapsed = sample[-1] - sample[0]
        if elapsed > 0 and time.time() - sample[-1] < 90:
            minutes = math.ceil((total - completed) * elapsed / (recent - 1) / 60)
            eta = f"ETA ~{minutes} min"
    return f"Downloading {bar} · {in_flight} active · {eta}", True


class ProgressDisplay:
    def __init__(self):
        self.inline = sys.stdout.isatty()
        self.visible = False
        self.started = time.monotonic()
        self.lock = Lock()

    def refresh(self, line):
        minutes, seconds = divmod(int(time.monotonic() - self.started), 60)
        line = f"[{minutes:02}:{seconds:02}] {line}"
        if self.inline:
            # Leave the last column free so a redraw cannot wrap to the next line.
            width = max(1, shutil.get_terminal_size().columns - 1)
            if len(line) > width:
                line = re.sub(r"\[[#-]+\] ", "", line, count=1)
            line = line[:width]
        with self.lock:
            print(("\r\x1b[K" if self.visible else "") + line, end="" if self.inline else "\n", flush=True)
            self.visible = self.inline

    def message(self, line, *, flush=True):
        with self.lock:
            print(("\r\x1b[K" if self.visible else "") + line, flush=flush)
            self.visible = False

    def finish(self):
        with self.lock:
            if self.visible:
                print(flush=True)
                self.visible = False


@contextmanager
def live_progress(status):
    display = ProgressDisplay()
    stop = Event()

    def refresh():
        while not stop.wait(PROGRESS_INTERVAL):
            display.refresh(status())

    watcher = Thread(target=refresh, daemon=True)
    watcher.start()
    try:
        yield display.message
    finally:
        stop.set()
        watcher.join()
        display.finish()


def show_progress(watch):
    display = ProgressDisplay()
    try:
        while True:
            line, running = progress_line()
            if not watch or not running:
                display.message(line)
                break
            display.refresh(line)
            time.sleep(PROGRESS_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        display.finish()


def filter_session(path, size, cache, pattern, environment, stopping):
    session = Path(path).name.removesuffix(".csv.gz")
    target = cache / f"{session}.csv"
    if target.is_file():
        return

    archive = DESTINATION / path
    local_archive = str(archive) if archive.is_file() and archive.stat().st_size == size else ""
    remote_archive = f"{SOURCE}/{path}"
    temporary = target.with_suffix(".part")

    def filter_rows(filename):
        command = ["bash", "-c", FILTER_ARCHIVE, "filter", filename, remote_archive, pattern]
        with temporary.open("wb") as file:
            return subprocess.run(command, env=environment, stdout=file, stderr=subprocess.PIPE, text=True,
                                  errors="replace")

    try:
        if stopping.is_set():
            return
        streamed = filter_rows(local_archive)
        if streamed.returncode == 0:
            temporary.replace(target)
            return

        first_error = streamed.stderr.strip() or f"exit {streamed.returncode}"
        if re.search(r"\b403\b|\bAccessDenied\b", first_error, re.IGNORECASE):
            raise ValueError(f"Could not read {session}: {first_error}")
        if stopping.is_set():
            return

        with tempfile.TemporaryDirectory(prefix=f".{session}-", dir=cache) as directory:
            downloaded = Path(directory) / "session.csv.gz"
            result = subprocess.run(
                ["rclone", "--config", "/dev/null", "copyto", remote_archive, str(downloaded),
                 "--retries", "3", "--low-level-retries", "2", "--timeout", "60s"],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
            )
            if result.returncode != 0:
                detail = result.stderr.strip() or f"exit {result.returncode}"
                raise ValueError(f"Could not download {session} after filtering failed ({first_error}): {detail}")
            if not downloaded.is_file():
                # Some rclone configurations can skip a copy and still return success.
                # Writing stdout ourselves makes the resulting byte count observable.
                with downloaded.open("wb") as file:
                    result = subprocess.run(
                        ["rclone", "--config", "/dev/null", "cat", remote_archive,
                         "--retries", "1", "--low-level-retries", "2", "--timeout", "60s"],
                        env=environment, stdout=file, stderr=subprocess.PIPE, text=True, errors="replace",
                    )
                if result.returncode != 0:
                    detail = result.stderr.strip() or f"exit {result.returncode}"
                    raise ValueError(f"Could not download {session}: copyto created no file and cat failed: {detail}")
            actual_size = downloaded.stat().st_size
            if actual_size == 0:
                raise ValueError(f"Empty archive for {session}: Massive listed {size} bytes and rclone returned none.")
            if actual_size != size:
                raise ValueError(f"Incomplete archive for {session}: expected {size} bytes, received {actual_size}.")
            filtered = filter_rows(str(downloaded))
            if filtered.returncode != 0:
                detail = filtered.stderr.strip() or f"exit {filtered.returncode}"
                raise ValueError(f"Could not filter the downloaded archive for {session}: {detail}")
            temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def filter_archives(files, symbols, cache, environment, workers, progress, *, log=print):
    cache.mkdir(parents=True, exist_ok=True)
    pattern = "^(" + "|".join(re.escape(symbol) for symbol in symbols) + "),"
    pending = {
        path: size for path, size in files.items()
        if not (cache / (Path(path).name.removesuffix(".csv.gz") + ".csv")).is_file()
    }
    reused = len(files) - len(pending)
    save_progress(progress, "downloading", total=len(files), reused=reused)
    log(f"{len(files):,} sessions found. Reusing {reused:,} completed sessions.", flush=True)
    if not pending:
        return

    stopping = Event()
    started = time.monotonic()
    bytes_processed = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {
            pool.submit(filter_session, path, size, cache, pattern, environment, stopping): size
            for path, size in pending.items()
        }
        for completed, future in enumerate(as_completed(futures), 1):
            future.result()
            bytes_processed += futures[future]
            if completed % 25 == 0 or completed == len(pending):
                speed = bytes_processed / (2**20 * max(time.monotonic() - started, 1))
                log(f"Processed {completed:,}/{len(pending):,} remaining sessions ({speed:.1f} MiB/s).", flush=True)
    finally:
        stopping.set()
        pool.shutdown(cancel_futures=True)


def write_exports(files, symbols, cache, output, *, log=print):
    output.mkdir(parents=True, exist_ok=True)
    totals = dict.fromkeys(symbols, 0)
    first_dates = {}
    last_dates = {}
    with tempfile.TemporaryDirectory(prefix=".export-", dir=output) as directory:
        temporary = Path(directory)
        with ExitStack() as stack:
            writers = {}
            for symbol in symbols:
                stream = stack.enter_context(gzip.open(temporary / f"{symbol}.csv.gz", "wt", encoding="utf-8", newline=""))
                writers[symbol] = csv.writer(stream)
                writers[symbol].writerow(FIELDS)

            for path in sorted(files):
                session = Path(path).name.removesuffix(".csv.gz")
                daily = {symbol: [] for symbol in symbols}
                with (cache / f"{session}.csv").open(encoding="utf-8", newline="") as rows:
                    for record in csv.reader(rows):
                        if len(record) != len(FIELDS) or record[0] not in daily:
                            raise ValueError(f"Unexpected cached row for {session}.")
                        timestamp = int(record[6])
                        if datetime.fromtimestamp(timestamp // 10**9, NEW_YORK).date().isoformat() != session:
                            raise ValueError(f"Unexpected timestamp for {record[0]} in {session}.")
                        daily[record[0]].append((timestamp, record))
                for symbol, records in daily.items():
                    if records:
                        records.sort(key=lambda item: item[0])
                        if any(left[0] == right[0] for left, right in zip(records, records[1:])):
                            raise ValueError(f"Duplicate minute for {symbol} on {session}.")
                        writers[symbol].writerows(record for _, record in records)
                        totals[symbol] += len(records)
                        first_dates.setdefault(symbol, session)
                        last_dates[symbol] = session

        for symbol in symbols:
            if totals[symbol]:
                (temporary / f"{symbol}.csv.gz").replace(output / f"{symbol}.csv.gz")
                log(f"{symbol}: {totals[symbol]:,} bars, {first_dates[symbol]} to {last_dates[symbol]}.")
            else:
                log(f"{symbol}: no bars in Massive's U.S. stock files for this range.")


def download_tickers(symbols, start, end, workers, output, *, archive_filter=None):
    for tool in ("bash", "rclone", "gzip", "grep"):
        if not shutil.which(tool):
            raise ValueError(f"{tool} is required.")

    MASSIVE_DATA.mkdir(parents=True, exist_ok=True)
    with (MASSIVE_DATA / ".ticker_download.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A Massive ticker download is already running. Use --watch to follow its progress.") from None
        environment = massive_environment()
        output = output.resolve()
        progress = {
            "symbols": symbols, "start": str(start), "end": str(end),
            "total": None, "reused": 0, "output": str(output),
        }
        save_progress(progress, "listing")
        with live_progress(lambda: progress_line()[0]) as log:
            files = list_files(start, end, environment, log=log)
            if archive_filter is not None:
                save_progress(progress, "checking")
                files = archive_filter(files, environment)
                progress["start"] = Path(min(files)).name.removesuffix(".csv.gz")
                log(f"Readable Flat Files start at {progress['start']} in the requested range.")
            cache = cache_path(symbols)
            filter_archives(files, symbols, cache, environment, workers, progress, log=log)
            save_progress(progress, "exporting")
            write_exports(files, symbols, cache, output, log=log)
            save_progress(progress, "complete")
            log(f"Exports saved in {output}.")


def main():
    yesterday = datetime.now(NEW_YORK).date() - timedelta(days=1)
    parser = argparse.ArgumentParser(
        description="Download compressed 1-minute CSVs for selected U.S. tickers.",
        epilog="Example: python3 backtest/download_massive_tickers.py NVDA --start 2024-01-01 --end 2024-01-31",
    )
    parser.add_argument("symbols", nargs="*", help="Ticker symbols (default: DCX MNDR VESU POM DOGZ KIDZ)")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2022, 1, 1), help="First date, inclusive (default: 2022-01-01)")
    parser.add_argument("--end", type=date.fromisoformat, default=yesterday, help="Last date, inclusive (default: yesterday in New York)")
    parser.add_argument("--workers", type=int, default=12, help="Concurrent downloads (default: 12)")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT, help="Where to save the per-ticker CSVs (default: backtest/data/massive/tickers)")
    monitor = parser.add_mutually_exclusive_group()
    monitor.add_argument("--status", action="store_true", help="Show the latest download progress once")
    monitor.add_argument("--watch", action="store_true", help="Follow progress of the running download")
    args = parser.parse_args()
    if args.status or args.watch:
        show_progress(args.watch)
        return
    symbols = tuple(dict.fromkeys(symbol.upper() for symbol in (args.symbols or DEFAULT_SYMBOLS)))
    if any(not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]*", symbol) for symbol in symbols):
        parser.error("Pass ticker symbols separated by spaces, such as DCX MNDR BRK.B.")
    if args.end < args.start or args.workers < 1:
        parser.error("Pass an end date on or after the start date and at least one worker.")
    try:
        download_tickers(symbols, args.start, args.end, args.workers, args.output_dir)
    except KeyboardInterrupt:
        parser.exit(130, "Stopped. Run the same command to resume completed sessions.\n")
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
