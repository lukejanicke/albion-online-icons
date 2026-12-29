#!/usr/bin/env python3
"""Bulk-download Albion Online equipment icons using the `download` project.

  icons.py list                 rebuild items.csv from the download catalogue
  icons.py probe [--steps ...]  test increasing concurrency on missing icons
  icons.py run [--workers N]    download everything missing (foreground)
  icons.py start [--workers N]  same, detached in the background
  icons.py stop                 stop the background run
  icons.py status               show progress
  icons.py verify               check every saved PNG; delete damaged ones

A saved file is the only record of completion, so every command is resumable.
"""
import argparse
import csv
import fcntl
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
import urllib.error
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
TOOL = Path(os.environ.get("DOWNLOAD_PROJECT", Path.home() / "Projects/download"))
sys.path.insert(0, str(TOOL))
import download as dl  # noqa: E402

dl.TIMEOUT = 30.0  # uncached icons are rendered on demand and can be slow

MASTER = ROOT / "items.csv"
LOGS = ROOT / "Logs"
STAGING = ROOT / ".incoming"
LOCK = LOGS / "run.lock"
FIELDS = ["path", "category", "name", "tier", "enchantment", "quality", "identifier"]
SLOTS = {"HEAD": "Head", "ARMOR": "Chest", "SHOES": "Feet"}
LIMIT_CODES = {403, 429, 503}
DEFAULT_WORKERS = 128  # fastest level probed; see AGENTS.md
MAX_ATTEMPTS = 6
MAX_DEAD_BATCHES = 20


def build_list():
    catalogue = dl.load_item_catalog()
    rows, seen = [], set()
    for source, category in (("weapons", "Weapons"), ("offhands", "Off-hands"), ("armour", "Armor")):
        for line in (TOOL / "lists" / f"{source}.txt").read_text("utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            # Comma-separated names are aliases of one item; the first is used.
            entry = catalogue[dl.norm_name(line.split(",")[0])]
            if entry.name in seen:
                continue
            seen.add(entry.name)
            slot = SLOTS[entry.identifier.split("_")[0]] if category == "Armor" else ""
            folder = Path("Icons") / category / slot / dl.safe_file_stem(entry.name)
            for tier in entry.tiers:
                for enchant in entry.enchantments(tier):
                    for quality in range(1, entry.max_quality + 1):
                        ident, filename = dl.resolve_item(catalogue, entry.name, tier, enchant, quality)
                        rows.append(dict(zip(FIELDS, (
                            (folder / filename).as_posix(), category, entry.name,
                            tier, enchant, quality, ident))))
    assert len({r["path"] for r in rows}) == len(rows), "duplicate output paths"
    tmp = MASTER.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(MASTER)
    print(f"{len(rows)} icons, {len(seen)} items: {dict(Counter(r['category'] for r in rows))}")


def load_rows():
    if not MASTER.exists():
        build_list()
    with MASTER.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def missing(rows):
    return [r for r in rows if not (ROOT / r["path"]).exists()]


def valid_png(path):
    data = path.read_bytes()
    return data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xaeB`\x82")


def fetch(row, halt):
    """Return (row, outcome, seconds, retry_after, bytes). Outcome 'ok' is success."""
    if halt.is_set():
        return row, "skipped", 0, 0, 0
    started, retry_after, size = time.monotonic(), 0, 0
    staged = STAGING / row["path"].replace("/", "__")
    target = ROOT / row["path"]
    try:
        dl.download_one(dl.build_url(row["identifier"], int(row["quality"])), str(staged))
        if valid_png(staged):
            size = staged.stat().st_size
            target.parent.mkdir(parents=True, exist_ok=True)
            staged.replace(target)
            outcome = "ok"
        else:
            staged.unlink()
            outcome = "invalid-png"
    except urllib.error.HTTPError as exc:
        outcome = f"http-{exc.code}"
        if exc.code in LIMIT_CODES:
            halt.set()  # stop sending the rest of this batch immediately
            value = exc.headers.get("Retry-After", "")
            retry_after = int(value) if value.isdigit() else 0
        exc.close()
    except Exception as exc:  # timeouts, resets, DNS failures, truncated bodies
        reason = getattr(exc, "reason", exc)
        outcome = type(reason).__name__
    return row, outcome, time.monotonic() - started, retry_after, size


def run_batch(rows, workers):
    halt = threading.Event()
    started = time.monotonic()
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda r: fetch(r, halt), rows))
    elapsed = time.monotonic() - started
    outcomes = Counter(r[1] for r in results)
    times = sorted(r[2] for r in results if r[1] == "ok")
    ok = outcomes["ok"]
    stats = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"), "workers": workers, "ok": ok,
        "failed": len(rows) - ok - outcomes["skipped"], "rate": round(ok / elapsed, 1),
        "mb_s": round(sum(r[4] for r in results) / elapsed / 1e6, 1),
        "p50": round(times[len(times) // 2], 2) if times else None,
        "p95": round(times[int(len(times) * .95)], 2) if times else None,
        "outcomes": dict(outcomes), "retry_after": max((r[3] for r in results), default=0),
    }
    return results, stats


def limited(stats):
    return any(f"http-{code}" in stats["outcomes"] for code in LIMIT_CODES)


def record(filename, data):
    line = json.dumps(data)
    print(line, flush=True)
    with (LOGS / filename).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def acquire_lock():
    LOGS.mkdir(exist_ok=True)
    STAGING.mkdir(exist_ok=True)
    handle = LOCK.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Another probe or run is active; see `icons.py status`.")
    handle.truncate(0)
    handle.write(str(os.getpid()))
    handle.flush()
    for leftover in STAGING.iterdir():
        leftover.unlink()
    return handle  # keep open: closing releases the lock


def running_pid():
    try:
        with LOCK.open("r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                return int(handle.read() or 0) or None
    except FileNotFoundError:
        return None


def probe(steps, seconds):
    lock = acquire_lock()  # noqa: F841
    todo = missing(load_rows())
    random.shuffle(todo)  # comparable mix of items at every step
    rate = 5.0
    for workers in steps:
        size = min(len(todo), max(40, workers * 4, int(rate * seconds)))
        if not size:
            break
        batch, todo = todo[:size], todo[size:]
        _, stats = run_batch(batch, workers)
        record("probe.jsonl", stats)
        rate = max(stats["rate"], 5.0)
        if limited(stats) or stats["failed"] > size * .02:
            print("Stopping: errors at this level.")
            break
        time.sleep(3)


def run(cap):
    lock = acquire_lock()  # noqa: F841
    queue = deque(missing(load_rows()))
    total, attempts, last_error = len(queue), Counter(), {}
    workers, dead = cap, 0
    print(f"{total} icons to download, up to {cap} workers", flush=True)
    while queue:
        batch = [queue.popleft() for _ in range(min(len(queue), max(100, workers * 15)))]
        results, stats = run_batch(batch, workers)
        mostly_working = stats["ok"] > stats["failed"]
        for row, outcome, *_ in results:
            if outcome == "ok":
                continue
            if outcome == "skipped":
                queue.appendleft(row)
                continue
            last_error[row["path"]] = outcome
            # Outages and blocks are not held against individual icons.
            attempts[row["path"]] += mostly_working or len(batch) <= 20
            if attempts[row["path"]] < MAX_ATTEMPTS:
                queue.append(row)
        stats["remaining"] = len(queue)
        record("run.jsonl", stats)

        dead = 0 if stats["ok"] else dead + 1
        if dead >= MAX_DEAD_BATCHES:
            print("Giving up: no successful downloads for a long time.")
            break
        if limited(stats) or stats["failed"] > max(2, len(batch) * .05):
            workers = max(1, workers // 2)
            pause = max(stats["retry_after"], min(1800, (60 if limited(stats) else 15) * 2 ** dead))
            print(f"Backing off: {workers} workers after {pause}s", flush=True)
            time.sleep(pause)
        else:
            workers = min(cap, workers + max(1, cap // 8))
    failures = {p: e for p, e in last_error.items() if not (ROOT / p).exists()}
    (LOGS / "failures.json").write_text(json.dumps(failures, indent=1) + "\n")
    left = len(missing(load_rows()))
    print(f"Finished: {total - left} downloaded, {left} still missing (Logs/failures.json)", flush=True)
    return int(left > 0)


def start(cap):
    if running_pid():
        sys.exit("Already running.")
    LOGS.mkdir(exist_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), "run", "--workers", str(cap)]
    if sys.platform == "darwin":
        command = ["/usr/bin/caffeinate", "-i", *command]  # no idle sleep while running
    with (LOGS / "run.log").open("a") as log:
        process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=log, start_new_session=True)
    time.sleep(3)
    if process.poll() not in (None, 0):
        sys.exit("Failed to start; see Logs/run.log")
    status()


def status():
    rows = load_rows()
    todo = missing(rows)
    pid = running_pid()
    print(f"{len(rows) - len(todo)}/{len(rows)} saved, {len(todo)} missing; "
          + (f"running (pid {pid})" if pid else "not running"))
    path = LOGS / "run.jsonl"
    if path.exists():
        last = [json.loads(x) for x in path.read_text().splitlines()[-10:]]
        print("last batch:", json.dumps(last[-1]))
        rate = sum(x["rate"] for x in last) / len(last)
        if pid and rate and todo:
            print(f"about {len(todo) / rate / 60:.0f} min left at {rate:.0f} icons/s")


def verify():
    if running_pid():
        sys.exit("Stop the run before verifying.")
    rows = load_rows()
    bad = [r["path"] for r in rows if (ROOT / r["path"]).exists() and not valid_png(ROOT / r["path"])]
    for path in bad:
        (ROOT / path).unlink()
        print("deleted damaged:", path)
    known = {r["path"] for r in rows}
    extra = [p for p in (ROOT / "Icons").rglob("*.png") if p.relative_to(ROOT).as_posix() not in known]
    print(f"{len(rows)} listed, {len(missing(rows))} missing, {len(bad)} damaged, {len(extra)} unlisted")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "probe", "run", "start", "stop", "status", "verify"])
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--steps", type=int, nargs="+", default=[2, 4, 8, 16, 32, 64])
    parser.add_argument("--seconds", type=int, default=15, help="approximate length of a probe step")
    args = parser.parse_args()
    if args.workers < 1 or min(args.steps) < 1:
        parser.error("worker counts must be positive")
    if args.command == "stop":
        pid = running_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
        print("Stopped." if pid else "Not running.")
        return 0
    actions = {"list": build_list, "status": status, "verify": verify,
               "probe": lambda: probe(args.steps, args.seconds),
               "run": lambda: run(args.workers), "start": lambda: start(args.workers)}
    return actions[args.command]() or 0


if __name__ == "__main__":
    raise SystemExit(main())
