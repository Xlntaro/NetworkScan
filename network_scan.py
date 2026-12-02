#!/usr/bin/env python3
"""Record network state transitions and deliver them to an Apps Script endpoint."""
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
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "networkscan"


def config(path):
    values = {}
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


def save(path, state):
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(state, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def prune_queue(path, state):
    """Discard the oldest complete UTC day until space recovers or the queue is empty."""
    while state.get("pending"):
        usage = shutil.disk_usage(path.parent)
        if usage.free * 10 > usage.total:
            return
        oldest = min(event["time"][:10] for event in state["pending"])
        remaining = [event for event in state["pending"] if event["time"][:10] != oldest]
        removed = len(state["pending"]) - len(remaining)
        updated = {**state, "pending": remaining}
        save(path, updated)
        state["pending"] = remaining
        print(f"Low disk space: discarded {removed} queued event(s) from {oldest} UTC", file=sys.stderr)
    usage = shutil.disk_usage(path.parent)
    if usage.free * 10 <= usage.total:
        print("Low disk space: no older queued events remain to remove", file=sys.stderr)


def check(target):
    result = subprocess.run(["ping", "-c", "3", "-W", "2", target],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, env={**os.environ, "LC_ALL": "C"},
                            timeout=15, check=False)
    # Some ping implementations report a missing route as an operational error.
    if result.returncode == 2 and any(message in result.stderr.lower() for message in
                                      ("network is unreachable", "no route to host")):
        return False
    if result.returncode not in (0, 1):
        detail = result.stderr.strip()
        raise RuntimeError(f"ping failed with exit code {result.returncode}" +
                           (f": {detail}" if detail else ""))
    return result.returncode == 0


def transition(state, online, target, now):
    status = "ONLINE" if online else "OFFLINE"
    if state.get("status") == status:
        return False
    previous = state.get("status")
    event_status = "RECOVERED" if online and previous == "OFFLINE" else status
    message = {"ONLINE": "Network is reachable", "OFFLINE": "Ping failed",
               "RECOVERED": "Network is reachable again"}[event_status]
    state.setdefault("pending", []).append({"id": str(uuid.uuid4()), "time": now,
        "status": event_status, "target": target, "message": message})
    state["status"] = status
    return True


class GoogleRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # ContentService redirects its response to a one-time Google URL.
        from urllib.parse import urlsplit
        parsed = urlsplit(newurl)
        if (parsed.scheme != "https" or parsed.hostname != "script.googleusercontent.com"
                or parsed.port not in (None, 443) or parsed.username or parsed.password):
            raise urllib.error.HTTPError(newurl, code, "Untrusted redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def send(settings, event):
    payload = json.dumps({"api_key": settings["API_KEY"], **event}).encode("utf-8")
    request = urllib.request.Request(settings["WEBHOOK_URL"], data=payload,
                                     headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(GoogleRedirect())
    with opener.open(request, timeout=15) as response:
        result = json.load(response)
    if result.get("ok") is not True:
        error = result.get("error")
        if error in ("authorization_failed", "invalid_event", "server_error",
                     "spreadsheet_id_missing", "spreadsheet_open_failed", "sheet_missing"):
            raise ValueError(f"Server rejected the event: {error}")
        raise ValueError("Server rejected the event without a reason; check the deployed Apps Script version")
    if result.get("id") != event["id"]:
        raise ValueError("Server acknowledged a different event; check the deployed Apps Script version")


def main():
    settings = config(ROOT / ".env")
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(STATE_DIR, 0o700)
    with open(STATE_DIR / "lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = STATE_DIR / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"pending": []}
        prune_queue(state_path, state)
        online = check(settings["Target"])
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        if transition(state, online, settings["Target"], now):
            save(state_path, state)
        while state["pending"]:
            try:
                send(settings, state["pending"][0])
            except (OSError, ValueError, TimeoutError) as error:
                print(f"Delivery failed; {len(state['pending'])} event(s) queued: {error}", file=sys.stderr)
                return 1
            state["pending"].pop(0)
            save(state_path, state)
        print(f"{now} {'ONLINE' if online else 'OFFLINE'}; queue empty")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"NetworkScan: {error}", file=sys.stderr)
        sys.exit(1)
