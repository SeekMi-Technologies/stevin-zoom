"""Run the sidecar with its data directory mirrored to R2.

The container's disk does not survive a restart. Before the sidecar starts, every stored
meeting file is copied back; while it runs, changed files are uploaded every few seconds,
and once more after it exits.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path

DATA = Path("/data")
# Not a real host: the Worker intercepts requests to it (see `outboundByHost`). The name
# does not resolve, so the request goes to a reserved address carrying the name.
STORE = "http://192.0.2.1/"
STORE_HOST = "meetings.store"
INTERVAL = 5.0


def _open(key: str = "", body: bytes | None = None):
    request = urllib.request.Request(
        STORE + urllib.parse.quote(key),
        data=body,
        method="PUT" if body is not None else "GET",
        headers={"Host": STORE_HOST},
    )
    return urllib.request.urlopen(request, timeout=30)


def _call(key: str = "", body: bytes | None = None) -> bytes:
    with _open(key, body) as response:
        return response.read()


def restore() -> dict[str, tuple[int, int]]:
    seen = {}
    for attempt in range(5):
        try:
            keys = json.loads(_call())
            break
        except (OSError, ValueError) as error:
            print(f"mirror: store not reachable ({error}), try {attempt + 1}", flush=True)
            time.sleep(3)
    else:  # start without history rather than not at all
        return seen
    for key in keys:
        path = DATA / key
        path.parent.mkdir(parents=True, exist_ok=True)
        with _open(key) as response:
            path.write_bytes(response.read())
            stored = response.headers.get("Last-Modified")
        if stored:  # the meeting list is ordered by file time
            written = parsedate_to_datetime(stored).timestamp()
            os.utime(path, (written, written))
        seen[key] = _stamp(path)
    return seen


def _stamp(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def push(seen: dict[str, tuple[int, int]]) -> None:
    for path in DATA.rglob("*"):
        if not path.is_file():
            continue
        key, stamp = path.relative_to(DATA).as_posix(), _stamp(path)
        if seen.get(key) == stamp:
            continue
        try:
            _call(key, path.read_bytes())
            seen[key] = stamp
        except OSError as error:  # retried on the next pass
            print(f"mirror: {key} not stored: {error}", file=sys.stderr, flush=True)


def main() -> int:
    DATA.mkdir(parents=True, exist_ok=True)
    seen = restore()
    print(f"mirror: restored {len(seen)} files", flush=True)
    sidecar = subprocess.Popen(["/entry.sh", *sys.argv[1:]])
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda number, _frame: sidecar.send_signal(number))
    stopped = threading.Event()

    def watch() -> None:
        while not stopped.wait(INTERVAL):
            push(seen)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    code = sidecar.wait()
    stopped.set()
    watcher.join()
    push(seen)
    return code


if __name__ == "__main__":
    sys.exit(main())
