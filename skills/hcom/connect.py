"""Join a local hcom session or run its Claude Code inbox monitor."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager


NO_IDENTITY = "Error: Cannot use 'self' without identity. Run 'hcom start' first."


def hcom(*args):
    return subprocess.run(["hcom", *args], capture_output=True, text=True, timeout=10)


def query(*args):
    result = hcom(*args, "--json")
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "hcom query failed")
    return json.loads(result.stdout)


def local_only():
    checks = (hcom("config", "relay_id", "--json"), hcom("config", "relay_enabled", "--json"))
    if any(r.returncode or r.stderr.strip() for r in checks):
        raise RuntimeError("Could not verify hcom relay configuration")
    relay_id, enabled = (json.loads(r.stdout) for r in checks)
    if relay_id["HCOM_RELAY_ID"] and enabled["HCOM_RELAY_ENABLED"].strip().lower() not in {
        "false", "0", "off", "no"
    }:
        raise RuntimeError("Relay is enabled; use a local-only hcom state")


def preferred_name(session_id):
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    names = set()
    for path in (config / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("sessionId") != session_id:
            continue
        name = entry.get("name")
        if (isinstance(name, str)
                and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,48}[A-Za-z0-9])?", name)
                and name.lower() not in {"self", "all", "bigboss", "hcom"}):
            names.add(name)
    return names.pop() if len(names) == 1 else None


def local_root(row):
    return (row.get("base_name") and ":" not in row["base_name"]
            and not row.get("parent_name") and not row.get("agent_id"))


def own_row(rows, client, session_id):
    result = hcom("list", "self", "--json")
    if not result.returncode:
        me = json.loads(result.stdout)
        candidates = [r for r in rows if r["base_name"] == me["name"] and local_root(r)]
        if len(candidates) == 1:
            row = candidates[0]
            if row["tool"] == client and row["session_id"] and row["hooks_bound"] and row["process_bound"]:
                if not session_id or row["session_id"] == session_id:
                    return row
            if client == "claude" and row["tool"] == "adhoc" and row["session_id"] == session_id:
                return row
        raise RuntimeError("hcom identity is not bound to this top-level session")
    if result.stderr.strip() != NO_IDENTITY:
        raise RuntimeError(result.stderr.strip() or "Could not resolve current hcom identity")
    if os.environ.get("HCOM_PROCESS_ID") or os.environ.get("HCOM_LAUNCHED") == "1":
        raise RuntimeError("The hcom-managed session has not bound yet; try again when ready")
    if client == "claude":
        # hcom 0.7.31 binds plain CC on start but does not resolve it as self.
        matches = [r for r in rows if local_root(r) and r["tool"] == "adhoc"
                   and r["session_id"] == session_id]
        if len(matches) > 1:
            raise RuntimeError("Multiple hcom identities for this Claude Code session")
        return matches[0] if matches else None
    return None


def name_taken(rows, name):
    return any(name.casefold() == r[key].casefold() for r in rows for key in ("name", "base_name"))


def session(client):
    key = "CLAUDE_CODE_SESSION_ID" if client == "claude" else "ANTIGRAVITY_CONVERSATION_ID"
    return os.environ.get(key)


def local_dir():
    home = Path.home()
    override = os.environ.get("HCOM_DIR")
    state = Path(override.replace("~", str(home), 1) if override.startswith("~") else override) if override else home / ".hcom"
    root = state.resolve() / ".tmp" / "hcom-skill"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


@contextmanager
def lock(path):
    import fcntl

    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def digest(session_id):
    return hashlib.sha256(session_id.encode()).hexdigest()[:20]


def start(*args):
    result = hcom("start", *args)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "hcom start failed")
    return result.stdout


def connect_plain_agy(session_id):
    if not session_id or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", session_id):
        raise RuntimeError("AGY did not expose a reliable conversation ID; open it with `hcom agy` and retry")
    name = "agy_" + digest(session_id)
    root = local_dir()
    record = root / (name + ".owner")
    with lock(root / (name + ".lock")) as acquired:
        if not acquired:
            raise RuntimeError("AGY login already in progress; retry in a moment")
        rows = query("list")
        matches = [r for r in rows if r["base_name"] == name and local_root(r)
                   and r["tool"] == "adhoc" and not r["session_id"] and not r["process_bound"]]
        if matches and record.is_file() and json.loads(record.read_bytes()) == matches[0]["created_at"]:
            return matches[0], True
        if name_taken(rows, name):
            raise RuntimeError("AGY hcom name is already in use; open AGY with `hcom agy` instead")
        output = start("--name", name)
        if f"[hcom:{name}]" not in output.splitlines():
            raise RuntimeError("Could not verify that hcom created this AGY identity")
        matches = [r for r in query("list") if r["base_name"] == name and local_root(r)
                   and r["tool"] == "adhoc" and not r["session_id"] and not r["process_bound"]]
        if len(matches) != 1:
            raise RuntimeError("Could not verify the new AGY hcom row")
        with open(record, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)) as handle:
            json.dump(matches[0]["created_at"], handle)
        return matches[0], False


def connect(client):
    sid = session(client)
    if client == "claude" and not sid:
        raise RuntimeError("Run this skill from a Claude Code session")
    local_only()
    rows = query("list")
    row = own_row(rows, client, sid)
    reused = row is not None
    preferred = None
    if row is None and client == "antigravity":
        row, reused = connect_plain_agy(sid)
    elif row is None:
        preferred = preferred_name(sid)
        start(*(("--name", preferred) if preferred and not name_taken(rows, preferred) else ()))
        row = own_row(query("list"), client, sid)
        if row is None:
            raise RuntimeError("hcom start did not bind this Claude Code session; no messages sent")
    return {"name": row["name"], "base_name": row["base_name"], "preferred_name": preferred,
            "reused": reused, "auto_receive": row["tool"] == client,
            "client": client, "created_at": row["created_at"]}


class Cancelled(Exception):
    pass


def emit(kind, **data):
    print(json.dumps({"hcom_watch": kind, **data}), flush=True)


def listen_once(name, seconds):
    child = subprocess.Popen(["hcom", "listen", str(seconds), "--name", name, "--json"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, _ = child.communicate(timeout=seconds + 8)
        if child.returncode:
            raise RuntimeError(f"hcom listen exited with code {child.returncode}")
        return [json.loads(line) for line in out.splitlines() if line.strip()]
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()


def watch(duration):
    sid = session("claude")
    if not sid:
        raise RuntimeError("Inbox Monitor must run from the current Claude Code session")
    local_only()
    row = own_row(query("list"), "claude", sid)
    if not row or row["tool"] != "adhoc":
        raise RuntimeError("No plain Claude Code hcom identity to monitor")
    name = row["base_name"]
    with lock(local_dir() / ("cc_" + digest(sid) + ".lock")) as acquired:
        if not acquired:
            emit("already_running", name=name)
            return
        signal.signal(signal.SIGTERM, lambda *_: raise_cancelled())
        signal.signal(signal.SIGINT, lambda *_: raise_cancelled())
        deadline = time.monotonic() + duration
        first = True
        while first or time.monotonic() < deadline:
            local_only()
            current = own_row(query("list"), "claude", sid)
            if not current or any(current[key] != row[key] for key in ("base_name", "created_at", "tool")):
                raise RuntimeError("The monitored hcom identity changed or disconnected")
            messages = listen_once(name, 1 if first else max(1, min(25, int(deadline - time.monotonic()))))
            if first:
                emit("ready", name=name)
                first = False
            if messages:
                local_only()
                ids = [m["event_id"] for m in messages if type(m.get("event_id")) is int and m["event_id"] > 0]
                if ids:
                    emit("messages", name=name, ids=ids)
        emit("expired", name=name)


def raise_cancelled():
    raise Cancelled


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", nargs="?", choices=("join", "watch"), default="join")
    parser.add_argument("--client", choices=("claude", "antigravity"), default="claude")
    parser.add_argument("--seconds", type=int, default=1740)
    args = parser.parse_args()
    try:
        if args.action == "watch":
            if args.client != "claude" or not 1 <= args.seconds <= 1740:
                raise RuntimeError("Use watch only in CC with a duration between 1 and 1740 seconds")
            watch(args.seconds)
        else:
            print(json.dumps(connect(args.client)))
    except (Cancelled, KeyboardInterrupt):
        return 130
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        if args.action == "watch":
            emit("error", error=str(exc))
        else:
            print(f"/hcom: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
