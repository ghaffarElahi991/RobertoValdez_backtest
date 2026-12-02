"""Download all accessible historical one-minute bars for one U.S. stock ticker."""

import argparse
import csv
import gzip
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from download_massive import ROOT, SOURCE, list_files, massive_environment
from download_massive_tickers import FIELDS, NEW_YORK, OUTPUT, download_tickers, live_progress, show_progress


ARCHIVE_START = date(2003, 9, 10)
API_HOST = "api.massive.com"
API_LIMIT = 50_000


def api_key():
    file = ROOT / ".env"
    key = os.environ.get("MASSIVE_API_KEY", "").strip()
    if not key and file.is_file():
        for line in file.read_text(encoding="utf-8").splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() == "MASSIVE_API_KEY":
                key = value.strip().strip("\"'")
    return key


def first_accessible(items, can_read):
    """Find the beginning of the plan's accessible suffix, oldest first."""
    if can_read(items[0]):
        return 0
    low, high = 0, len(items) - 1
    if high == 0 or not can_read(items[high]):
        raise ValueError("Massive denied access throughout the requested range. Check the credential and its Stocks history entitlement.")
    while high - low > 1:
        middle = (low + high) // 2
        if can_read(items[middle]):
            high = middle
        else:
            low = middle
    return high


def accessible_archives(files, environment):
    ordered = sorted(files)

    def can_read(path):
        result = subprocess.run(
            ["rclone", "--config", os.devnull, "cat", f"{SOURCE}/{path}", "--head", "2",
             "--retries", "1", "--low-level-retries", "2", "--timeout", "30s"],
            env=environment, capture_output=True,
        )
        if result.returncode == 0:
            if result.stdout != b"\x1f\x8b":
                raise ValueError(
                    f"Flat Files access could not be verified for {Path(path).name}: "
                    f"expected a gzip header, received {len(result.stdout)} bytes."
                )
            return True
        detail = result.stderr.decode(errors="replace")
        if re.search(r"\b403\b|\bAccessDenied\b", detail, re.IGNORECASE):
            return False
        raise ValueError(f"Could not check Massive archive access for {Path(path).name}.")

    index = first_accessible(ordered, can_read)
    return {path: files[path] for path in ordered[index:]}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_json(url, key, *, probe=False, log=print):
    request = Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    opener = build_opener(NoRedirect())
    for attempt in range(5):
        delay = 2 ** attempt
        try:
            with opener.open(request, timeout=45) as response:
                result = json.load(response)
            if not isinstance(result, dict) or result.get("status") not in ("OK", "DELAYED"):
                raise ValueError("Massive returned an unexpected API response.")
            return result
        except HTTPError as error:
            headers = error.headers or {}
            error.close()
            if probe and error.code == 403:
                return None
            if attempt == 4 or error.code not in (429, 500, 502, 503, 504):
                raise ValueError(f"Massive API request failed with HTTP {error.code}.") from None
            retry = headers.get("Retry-After", "")
            if retry.isdecimal():
                delay = max(delay, int(retry))
            elif error.code == 429:
                delay = 60
            log(f"Massive returned HTTP {error.code}. Retrying in {delay}s…", flush=True)
        except (URLError, TimeoutError):
            if attempt == 4:
                raise ValueError("Could not reach the Massive API.") from None
        time.sleep(delay)


def aggregate_url(symbol, start, end, limit=API_LIMIT):
    query = urlencode({"adjusted": "false", "sort": "asc", "limit": limit})
    return f"https://{API_HOST}/v2/aggs/ticker/{quote(symbol, safe='')}/range/1/minute/{start}/{end}?{query}"


def next_page_url(url, symbol):
    parts = urlsplit(url)
    expected = f"/v2/aggs/ticker/{quote(symbol, safe='')}/range/1/minute/"
    if parts.scheme != "https" or parts.netloc not in (API_HOST, "api.polygon.io") or not parts.path.startswith(expected):
        raise ValueError("Massive returned an unexpected pagination URL.")
    params = {name: value for name, value in parse_qsl(parts.query, keep_blank_values=True) if name.lower() != "apikey"}
    params.update(adjusted="false", sort="asc", limit=API_LIMIT)
    return urlunsplit(("https", API_HOST, parts.path, urlencode(params), ""))


def download_api(symbol, start, end, output, key, *, check_only=False):
    status = f"{symbol}: checking Massive REST date access…"
    with live_progress(lambda: status) as log:
        days = range(start.toordinal(), end.toordinal() + 1)

        def can_read(ordinal):
            day = date.fromordinal(ordinal)
            return fetch_json(aggregate_url(symbol, day, day, limit=1), key, probe=True, log=log) is not None

        start = date.fromordinal(days[first_accessible(days, can_read)])
        log(f"Massive REST minute-bar access verified for {symbol} on {start}.")
        if check_only:
            return
        log(f"Downloading {symbol} from Massive's REST API for {start} through {end}.")
        status = f"{symbol}: 0 bars · waiting for the first API page"
        output.mkdir(parents=True, exist_ok=True)
        target = output / f"{symbol}.csv.gz"
        count, last_ms = 0, None
        with tempfile.TemporaryDirectory(prefix=".massive-", dir=output) as scratch:
            temporary = Path(scratch) / target.name
            with gzip.open(temporary, "wt", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(FIELDS)
                url = aggregate_url(symbol, start, end)
                seen_urls = set()
                while url:
                    if url in seen_urls:
                        raise ValueError("Massive repeated a page while downloading bars.")
                    seen_urls.add(url)
                    page = fetch_json(url, key, log=log)
                    if page.get("ticker", symbol) != symbol:
                        raise ValueError("Massive returned bars for a different ticker.")
                    rows = page.get("results") or []
                    for row in rows:
                        stamp_ms = int(row["t"])
                        day = datetime.fromtimestamp(stamp_ms // 1000, NEW_YORK).date()
                        if not start <= day <= end or stamp_ms % 60_000 or (last_ms is not None and stamp_ms <= last_ms):
                            raise ValueError("Massive returned an invalid or unordered minute timestamp.")
                        if count == 0:
                            first_day = day
                        writer.writerow((symbol, row["v"], row["o"], row["c"], row["h"], row["l"], stamp_ms * 10**6, row.get("n", "")))
                        last_ms, count = stamp_ms, count + 1
                    if rows:
                        status = f"{symbol}: {count:,} bars downloaded through {day}"
                    next_url = page.get("next_url")
                    if next_url:
                        url = next_page_url(next_url, symbol)
                    elif len(rows) >= API_LIMIT:
                        following_ms = last_ms + 60_000
                        following = datetime.fromtimestamp(following_ms // 1000, NEW_YORK).date()
                        url = aggregate_url(symbol, following_ms, end) if following <= end else None
                    else:
                        url = None
                status = f"{symbol}: writing the final CSV"
            if count:
                temporary.replace(target)
                log(f"Saved {count:,} bars from {first_day} through {day} in {target.resolve()}.")
            else:
                log(f"Massive returned no minute bars for {symbol} in this range.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", nargs="?", help="U.S. stock ticker, e.g. QTTB or BRK.B (prompts if omitted)")
    parser.add_argument("--source", choices=("auto", "rest", "flat-files"), default="auto",
                        help="Auto uses the REST API when MASSIVE_API_KEY is set, otherwise Flat Files.")
    parser.add_argument("--start", type=date.fromisoformat, default=ARCHIVE_START, help="First date to check (default: archive start)")
    parser.add_argument("--end", type=date.fromisoformat, default=datetime.now(NEW_YORK).date() - timedelta(days=1),
                        help="Last date to check (default: yesterday in New York)")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT, help="Folder for the gzip CSV")
    parser.add_argument("--workers", type=int, default=12, help="Concurrent Flat Files downloads (default: 12)")
    monitor = parser.add_mutually_exclusive_group()
    monitor.add_argument("--check-only", action="store_true",
                         help="Check data access for the selected source and date range without exporting bars")
    monitor.add_argument("--status", action="store_true", help="Show Flat Files download progress once")
    monitor.add_argument("--watch", action="store_true", help="Follow the active Flat Files download")
    args = parser.parse_args()
    try:
        if args.status or args.watch:
            show_progress(args.watch)
            return
        symbol = (args.symbol if args.symbol is not None else input("Ticker symbol: ")).strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]*", symbol):
            parser.error("Enter a single U.S. stock ticker, such as QTTB or BRK.B.")
        if args.start > args.end or args.workers < 1:
            parser.error("The end date must be on or after the start date, and workers must be positive.")
        key = api_key() if args.source != "flat-files" else ""
        if args.source == "rest" and not key:
            raise ValueError(f"Set MASSIVE_API_KEY in {ROOT / '.env'} or the environment to use the REST API.")
        if key:
            download_api(symbol, args.start, args.end, args.output_dir, key, check_only=args.check_only)
        elif args.check_only:
            environment = massive_environment()
            files = accessible_archives(list_files(args.start, args.end, environment), environment)
            print(f"Massive Flat Files access verified for {Path(min(files)).name}. "
                  f"{len(files):,} archive sessions listed from that date.")
        else:
            download_tickers((symbol,), args.start, args.end, args.workers, args.output_dir,
                             archive_filter=accessible_archives)
    except EOFError:
        parser.error("Pass a symbol on the command line, such as QTTB.")
    except KeyboardInterrupt:
        parser.exit(130, "Download stopped. Run the same command again. Flat Files reuses completed sessions.\n")
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyError, TypeError):
        parser.exit(1, "Massive returned a bar with missing or invalid fields.\n")


if __name__ == "__main__":
    main()
