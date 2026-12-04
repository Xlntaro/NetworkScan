#!/usr/bin/env python3
"""Record network checks and board restarts, then deliver events to Google Sheets."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import IO, Literal, TypedDict, cast
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "networkscan"
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
BATCH_SIZE = 100
MESSAGES = {
    "ONLINE": "Network is reachable",
    "OFFLINE": "Ping failed",
    "RECOVERED": "Network is reachable again",
    "POWER_ON": "Board booted",
    "POWER_OFF": "Last seen before restart",
}


class EventFields(TypedDict):
    id: str
    time: str | None
    status: str
    target: str
    message: str


class QueuedEvent(EventFields, total=False):
    _boot_id: str | None
    _uptime: float | None
    _synced: bool


class ClockAnchor(TypedDict):
    time: str
    uptime: float


class StateMetadata(TypedDict, total=False):
    status: str
    boot_id: str
    clock_anchor: ClockAnchor | None
    last_seen: str | None
    last_seen_synced: bool
    last_seen_uptime: float | None


class MonitorState(StateMetadata):
    pending: list[QueuedEvent]


def config(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, raw = line.partition("=")
        if not sep or key.strip() not in {"WEBHOOK_URL", "API_KEY", "Target"}:
            raise ValueError(f"Invalid setting on line {number}")
        parts = shlex.split(raw, comments=True)
        if len(parts) != 1:
            raise ValueError(f"Invalid value on line {number}")
        values[key.strip()] = parts[0]
    for key in ("WEBHOOK_URL", "API_KEY", "Target"):
        if not values.get(key):
            raise ValueError(f"Missing setting: {key}")
    if not re.fullmatch(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec", values["WEBHOOK_URL"]):
        raise ValueError("WEBHOOK_URL must be a Google Apps Script HTTPS /exec URL")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", values["API_KEY"]):
        raise ValueError("API_KEY must contain 32–128 letters, digits, underscores or hyphens")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}", values["Target"]):
        raise ValueError("Invalid Target hostname or IP address")
    return values


def save(path: Path, state: MonitorState) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(state, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def retention_day(event: QueuedEvent) -> tuple[Literal["utc"], str] | tuple[Literal["boot"], str | None, int]:
    timestamp = event["time"]
    if timestamp is not None and event.get("_synced", True):
        return ("utc", timestamp[:10])
    return ("boot", event.get("_boot_id"), int((event.get("_uptime") or 0) // 86400))


def prune_queue(path: Path, state: MonitorState, log_time: str | None = None) -> None:
    """Discard whole days of unsent events when space is low."""
    log_time = log_time or utc_stamp(dt.datetime.now(dt.timezone.utc))
    while state.get("pending"):
        usage = shutil.disk_usage(path.parent)
        if usage.free * 10 > usage.total:
            return
        days = [retention_day(event) for event in state["pending"]]
        oldest = min(days) if all(day[0] == "utc" for day in days) else days[0]
        remaining = [event for event, day in zip(state["pending"], days) if day != oldest]
        removed = len(state["pending"]) - len(remaining)
        updated = state.copy()
        updated["pending"] = remaining
        save(path, updated)
        state["pending"] = remaining
        day = f"{oldest[1]} UTC" if oldest[0] == "utc" else f"boot {oldest[1]}, uptime day {oldest[2] + 1}"
        print(f"{log_time} Low disk space: discarded {removed} queued event(s) from {day}", file=sys.stderr)
    usage = shutil.disk_usage(path.parent)
    if usage.free * 10 <= usage.total:
        print(f"{log_time} Low disk space: no older queued events remain to remove", file=sys.stderr)


def check(target: str) -> bool:
    result = subprocess.run(["ping", "-c", "3", "-W", "2", target],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, env={**os.environ, "LC_ALL": "C"},
                            timeout=15, check=False)
    # Some ping implementations report a missing route as an operational error.
    if result.returncode == 2 and any(message in result.stderr.lower() for message in
                                      ("network is unreachable", "no route to host",
                                       "temporary failure in name resolution")):
        return False
    if result.returncode not in (0, 1):
        detail = result.stderr.strip()
        raise RuntimeError(f"ping failed with exit code {result.returncode}" +
                           (f": {detail}" if detail else ""))
    return result.returncode == 0


def make_event(status: str, target: str, timestamp: str | None,
               boot_id: str | None, uptime: float | None) -> QueuedEvent:
    return {"id": str(uuid.uuid4()), "time": timestamp, "status": status,
            "target": target, "message": MESSAGES[status], "_boot_id": boot_id,
            "_uptime": uptime, "_synced": timestamp is not None}


def transition(state: MonitorState, online: bool, target: str, now: str | None,
               boot_id: str | None = None, uptime: float | None = None) -> QueuedEvent:
    status = "ONLINE" if online else "OFFLINE"
    event_status = "RECOVERED" if online and state.get("status") == "OFFLINE" else status
    event = make_event(event_status, target, now, boot_id, uptime)
    state.setdefault("pending", []).append(event)
    state["status"] = status
    return event


def clock_synced() -> bool:
    try:
        result = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "yes"


def utc_stamp(timestamp: dt.datetime) -> str:
    return timestamp.isoformat(timespec="seconds")


def estimate_time(anchor: ClockAnchor | None, uptime: float | None) -> str | None:
    if anchor is None or uptime is None:
        return None
    timestamp = dt.datetime.fromisoformat(anchor["time"]) + dt.timedelta(seconds=uptime - anchor["uptime"])
    return utc_stamp(timestamp)


def resolve_timestamps(events: list[QueuedEvent], boot_id: str, anchor: ClockAnchor | None) -> None:
    if anchor is None:
        return
    for event in events:
        if event.get("_boot_id") == boot_id and not event.get("_synced", True):
            timestamp = estimate_time(anchor, event.get("_uptime"))
            if timestamp is not None:
                event.update(time=timestamp, _synced=True)


class GoogleRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # ContentService redirects its response to a one-time Google URL.
        from urllib.parse import urlsplit
        parsed = urlsplit(newurl)
        if (parsed.scheme != "https" or parsed.hostname != "script.googleusercontent.com"
                or parsed.port not in (None, 443) or parsed.username or parsed.password):
            raise urllib.error.HTTPError(newurl, code, "Untrusted redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def wire_event(event: QueuedEvent) -> dict[str, str]:
    body = {"id": event["id"], "time": event["time"] or "", "status": event["status"],
            "target": event["target"], "message": event["message"]}
    if not event.get("_synced", True):
        body["time"] = ""
        uptime = event.get("_uptime")
        # The older board script saved a placeholder of zero for POWER_OFF.
        suffix = f", uptime={int(uptime)}s" if uptime is not None and (
            uptime != 0 or event["status"] != "POWER_OFF") else ""
        body["message"] += f" [unsynced clock{suffix}]"
    return body


def send(settings: dict[str, str], events: list[QueuedEvent]) -> None:
    payload = json.dumps({"api_key": settings["API_KEY"], "events": [wire_event(event) for event in events]}).encode("utf-8")
    request = urllib.request.Request(settings["WEBHOOK_URL"], data=payload,
                                     headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(GoogleRedirect())
    with opener.open(request, timeout=30) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("Unexpected response from Apps Script")
    if result.get("ok") is not True:
        error = result.get("error")
        if error in ("authorization_failed", "invalid_event", "server_error",
                     "spreadsheet_id_missing", "spreadsheet_open_failed", "sheet_missing"):
            raise ValueError(f"Server rejected the event: {error}")
        raise ValueError("Server rejected the event without a reason; check the deployed Apps Script version")
    if result.get("ids") != [event["id"] for event in events]:
        raise ValueError("Server did not acknowledge this batch; check the deployed Apps Script version")


def read_state(path: Path) -> MonitorState:
    try:
        state = cast(MonitorState, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {"pending": []}
    _ = state.setdefault("pending", [])
    return state


def collect(path: Path, target: str) -> tuple[str, bool]:
    state = read_state(path)
    previous_boot = state.get("boot_id")
    boot_id = BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    ping_error = None
    try:
        online = check(target)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        online = None
        ping_error = error

    synced = clock_synced()
    uptime = time.clock_gettime(time.CLOCK_BOOTTIME)
    anchor: ClockAnchor | None = state.get("clock_anchor") if previous_boot == boot_id else None
    if synced:
        anchor = {"time": dt.datetime.now(dt.timezone.utc).isoformat(), "uptime": uptime}
    now = estimate_time(anchor, uptime)
    log_time = now or f"boot={boot_id[:8]} uptime={int(uptime)}s [unsynced clock]"
    resolve_timestamps(state["pending"], boot_id, anchor)
    prune_queue(path, state, log_time)

    events: list[QueuedEvent] = []
    if previous_boot != boot_id:
        last_seen = state.get("last_seen")
        last_uptime = state.get("last_seen_uptime")
        if previous_boot and (last_seen or last_uptime is not None):
            timestamp = last_seen if state.get("last_seen_synced", False) else None
            events.append(make_event("POWER_OFF", target, timestamp, previous_boot, last_uptime))
        events.append(make_event("POWER_ON", target, estimate_time(anchor, 0), boot_id, 0))
    state["pending"].extend(events)
    if online is not None:
        events.append(transition(state, online, target, now, boot_id, uptime))

    state["boot_id"] = boot_id
    state["clock_anchor"] = anchor
    state["last_seen"] = now
    state["last_seen_synced"] = now is not None
    state["last_seen_uptime"] = uptime
    save(path, state)
    for event in events:
        display = wire_event(event)
        event_time = f" ({display['time']})" if display["time"] else ""
        print(f"{log_time} Saved {event['status']}{event_time}: {display['message']}", flush=True)
    if ping_error is not None:
        print(f"{log_time} Network check failed: {ping_error}", file=sys.stderr, flush=True)
    return log_time, ping_error is not None


def deliver(path: Path, settings: dict[str, str], lock: IO[str], log_time: str) -> int:
    with (path.parent / "delivery.lock").open("a", encoding="utf-8") as delivery_lock:
        try:
            fcntl.flock(delivery_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"{log_time} Delivery already in progress", flush=True)
            return 0

        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(path)
        fcntl.flock(lock, fcntl.LOCK_UN)

        pending = state["pending"]
        events: list[QueuedEvent] = []
        for event in pending[:BATCH_SIZE]:
            if not event.get("_synced", True) and event.get("_boot_id") == state.get("boot_id"):
                break
            events.append(event)
        if not events:
            print(f"{log_time} Waiting for clock sync; {len(pending)} event(s) queued" if pending
                  else f"{log_time} Queue empty", flush=True)
            return 0

        try:
            send(settings, events)
        except (OSError, ValueError) as error:
            print(f"{log_time} Delivery failed; events remain queued: {error}", file=sys.stderr, flush=True)
            return 1

        acknowledged = {event["id"] for event in events}
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(path)
        state["pending"] = [event for event in state["pending"] if event["id"] not in acknowledged]
        save(path, state)
        fcntl.flock(lock, fcntl.LOCK_UN)
        for event in events:
            display = wire_event(event)
            detail = display["time"] or display["message"]
            print(f"{log_time} Sent {event['status']} ({detail})", flush=True)
        remaining = len(state["pending"])
        print(f"{log_time} {f'{remaining} event(s) queued' if remaining else 'Queue empty'}", flush=True)
    return 0


def main() -> int:
    settings = config(ROOT / ".env")
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(STATE_DIR, 0o700)
    state_path = STATE_DIR / "state.json"
    with open(STATE_DIR / "lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        log_time, ping_failed = collect(state_path, settings["Target"])
        fcntl.flock(lock, fcntl.LOCK_UN)
        return deliver(state_path, settings, lock, log_time) or int(ping_failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        now = utc_stamp(dt.datetime.now(dt.timezone.utc))
        print(f"host_time={now} NetworkScan: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
