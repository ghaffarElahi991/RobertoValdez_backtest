import argparse
import json
import os
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent
SOURCE = "momo_massive:flatfiles/us_stocks_sip/minute_aggs_v1"
DESTINATION = ROOT / "data" / "massive" / "minute_aggs_v1"
START_DATE = date(2019, 11, 1)
KEYS = ("MASSIVE_S3_ACCESS_KEY_ID", "MASSIVE_S3_SECRET_ACCESS_KEY")


def massive_environment():
    credentials_file = ROOT / ".env"
    settings = {}
    if credentials_file.is_file():
        for line in credentials_file.read_text().splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() in KEYS:
                settings[name.strip()] = value.strip().strip("\"'")

    access_key, secret_key = (os.environ.get(key) or settings.get(key) for key in KEYS)
    if not access_key or not secret_key:
        raise ValueError(f"Set {' and '.join(KEYS)} in {credentials_file}.")

    return dict(
        os.environ,
        RCLONE_CONFIG_MOMO_MASSIVE_TYPE="s3",
        RCLONE_CONFIG_MOMO_MASSIVE_PROVIDER="Other",
        RCLONE_CONFIG_MOMO_MASSIVE_ENV_AUTH="false",
        RCLONE_CONFIG_MOMO_MASSIVE_ENDPOINT="https://files.massive.com",
        RCLONE_CONFIG_MOMO_MASSIVE_REGION="us-east-1",
        RCLONE_CONFIG_MOMO_MASSIVE_ACCESS_KEY_ID=access_key,
        RCLONE_CONFIG_MOMO_MASSIVE_SECRET_ACCESS_KEY=secret_key,
    )


def list_files(start, end, environment, *, log=print):
    rclone = ["rclone", "--config", os.devnull]
    include = []
    month = start.replace(day=1)
    while month <= end:
        include.extend(["--include", f"/{month:%Y/%m}/*.csv.gz"])
        month = (month + timedelta(days=32)).replace(day=1)

    log(f"Listing Massive minute files from {start} through {end}.", flush=True)
    listing = subprocess.check_output(
        [*rclone, "lsjson", SOURCE, "--recursive", "--files-only", "--no-mimetype", "--no-modtime", *include],
        env=environment,
    )
    files = {}
    for item in json.loads(listing):
        path = item["Path"]
        day = date.fromisoformat(Path(path).name.removesuffix(".csv.gz"))
        if start <= day <= end and path == f"{day:%Y/%m/%Y-%m-%d}.csv.gz":
            files[path] = item["Size"]
    if not files:
        raise ValueError("Massive listed no minute files in the requested date range.")
    return files


def download(start, end, environment):
    rclone = ["rclone", "--config", os.devnull]
    files = list_files(start, end, environment)
    DESTINATION.mkdir(parents=True, exist_ok=True)
    pending_bytes = sum(
        size for path, size in files.items()
        if not (DESTINATION / path).is_file() or (DESTINATION / path).stat().st_size != size
    )
    if pending_bytes > shutil.disk_usage(DESTINATION).free:
        raise ValueError(f"Need {pending_bytes / 2**30:.2f} GiB free in {DESTINATION}.")

    first, last = min(files), max(files)
    print(f"Copying {len(files)} files from {Path(first).name[:10]} through {Path(last).name[:10]}.", flush=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as manifest:
        manifest.writelines(f"{path}\n" for path in sorted(files))
        manifest.flush()
        subprocess.run(
            [*rclone, "copy", SOURCE, str(DESTINATION), "--files-from-raw", manifest.name,
             "--stats", "30s", "--stats-one-line"],
            env=environment, check=True,
        )

    for path, size in files.items():
        local = DESTINATION / path
        if not local.is_file() or local.stat().st_size != size:
            raise ValueError(f"Download verification failed for {path}.")
    print(f"Verified {len(files)} files ({sum(files.values()) / 2**30:.2f} GiB) in {DESTINATION}.")


def main():
    yesterday = datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=1)
    parser = argparse.ArgumentParser(description="Download Massive's U.S. stock minute aggregates.")
    parser.add_argument("--start", type=date.fromisoformat, default=START_DATE, help=f"First date, inclusive (default: {START_DATE})")
    parser.add_argument("--end", type=date.fromisoformat, default=yesterday, help="Last date, inclusive (default: yesterday in New York)")
    args = parser.parse_args()
    if args.end < args.start:
        parser.error("--end must be on or after --start")
    if not shutil.which("rclone"):
        parser.error("rclone is required")
    try:
        download(args.start, args.end, massive_environment())
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
