#!/usr/bin/env python3
"""Herdr support for Freehand.

Installs one Freehand user hook (on_session_start). The hook starts a tiny
detached watcher that follows the session journal and .state/meta.json and
reports pane state, session identity, and a resume command to Herdr, then
releases the pane when the Freehand process exits.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

SOURCE = "freehand"
AGENT = "freehand"
EVENT = "on_session_start"
REPORT_TIMEOUT_S = 1.5
POLL_S = 0.3
PROTECTED = {"running", "idle", "interrupted", "done", "replied"}
BLOCKED = {"error", "context_full", "stopped_usage_limit", "stopped_max_turns",
           "stopped_max_cost", "stopped_refusal"}


def freehand_home() -> Path:
    return Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))


def hook_dir() -> Path:
    return freehand_home() / "herdr"


def hook_script() -> Path:
    return hook_dir() / "hook.py"


def run_dir() -> Path:
    return hook_dir() / "run"


def settings_path() -> Path:
    return freehand_home() / "config.json"


def hook_command() -> str:
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(hook_script()))} hook"


def _entries(raw: object) -> list[object]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, dict):
        return [raw]
    return list(raw) if isinstance(raw, list) else []


def _command_of(entry: object) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("command"), str):
        return entry["command"]
    return ""


def _is_ours(entry: object) -> bool:
    command = _command_of(entry)
    if not command:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    return str(hook_script()) in tokens


def _read_settings() -> dict:
    path = settings_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SystemExit(f"{path} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise SystemExit(f"{path} must hold a JSON object")
    return data


def _write_settings(data: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    tmp = path.with_name(f".{path.name}.herdr-{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _write_atomic(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _safe_pane(pane: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in pane)


def _pid_file(pane: str) -> Path:
    return run_dir() / f"watch-{_safe_pane(pane)}.pid"


def _seq_file(pane: str) -> Path:
    return run_dir() / f"seq-{_safe_pane(pane)}"


def _kill_watcher(pane: str) -> None:
    path = _pid_file(pane)
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def _watcher_pid(pane: str) -> int | None:
    try:
        return int(_pid_file(pane).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


# ---- install / uninstall / status ------------------------------------------------------------------------------- #

def cmd_install() -> int:
    data = _read_settings()
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        print(f"{settings_path()}: \"hooks\" must be a JSON object", file=sys.stderr)
        return 1
    _write_atomic(hook_script(), Path(__file__).resolve().read_bytes(), 0o755)
    entries = [e for e in _entries(hooks.get(EVENT)) if not _is_ours(e)]
    entries.append(hook_command())
    hooks[EVENT] = entries
    data["hooks"] = hooks
    _write_settings(data)
    print(f"Installed Freehand Herdr hook in {settings_path()} -> {hook_script()}")
    return 0


def cmd_uninstall() -> int:
    data = _read_settings()
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        entries = [e for e in _entries(hooks.get(EVENT)) if not _is_ours(e)]
        if entries:
            hooks[EVENT] = entries
        else:
            hooks.pop(EVENT, None)
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
        _write_settings(data)
    if run_dir().is_dir():
        for pidfile in run_dir().glob("watch-*.pid"):
            pane = pidfile.name[len("watch-"):-len(".pid")]
            _kill_watcher(pane)
    try:
        hook_script().unlink()
    except FileNotFoundError:
        pass
    print(f"Removed Freehand Herdr hook from {settings_path()}")
    return 0


def cmd_status() -> int:
    data = _read_settings()
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    entries = _entries(hooks.get(EVENT))
    watchers = []
    if run_dir().is_dir():
        for pidfile in sorted(run_dir().glob("watch-*.pid")):
            pane = pidfile.name[len("watch-"):-len(".pid")]
            watchers.append({"pane": pane, "pid": _watcher_pid(pane)})
    print(json.dumps({
        "hook_script": str(hook_script()),
        "hook_installed": hook_script().exists(),
        "settings": str(settings_path()),
        "on_session_start": [_command_of(e) for e in entries if _is_ours(e)],
        "watchers": watchers,
    }, indent=1, ensure_ascii=False))
    return 0


# ---- hook and watcher ------------------------------------------------------------------------------------------- #

def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=1.0)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _ppid(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rest = stat.rsplit(")", 1)[1].split()
        return int(rest[1])
    except (OSError, IndexError, ValueError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=1.0)
        return int(out.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _is_freehand_cmd(cmd: str) -> bool:
    norm = cmd.replace("\\", "/")
    if "freehand/herdr" in norm or "freehand_herdr.py" in norm or "/hook.py" in norm:
        return False
    tokens = norm.split()
    return any(tok == "freehand" or tok.endswith("/freehand") or tok == "freehand.cli"
               or tok.endswith("/freehand/cli.py") or "freehand-ai" in tok for tok in tokens)


def _freehand_pid() -> int:
    pid = os.getppid()
    fallback = pid
    for _ in range(12):
        if pid <= 1:
            break
        cmd = _cmdline(pid)
        if cmd and _is_freehand_cmd(cmd):
            return pid
        pid = _ppid(pid)
    return fallback


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _spawn_watcher(pane: str, session: str, session_dir: Path, freehand_pid: int) -> None:
    _kill_watcher(pane)
    run_dir().mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_watch", "--pane", pane,
         "--session", session, "--session-dir", str(session_dir),
         "--freehand-pid", str(freehand_pid)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )
    _write_atomic(_pid_file(pane), f"{proc.pid}\n".encode("ascii"), 0o644)


def cmd_hook() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        return 0
    if payload.get("event") != EVENT:
        return 0
    if os.environ.get("HERDR_ENV") != "1":
        return 0
    pane = os.environ.get("HERDR_PANE_ID")
    session = payload.get("session")
    if not pane or not session:
        return 0
    if not (os.environ.get("HERDR_SOCKET_PATH") or os.environ.get("HERDR_BIN_PATH")):
        return 0
    session_dir = freehand_home() / "sessions" / str(session)
    _spawn_watcher(str(pane), str(session), session_dir, _freehand_pid())
    return 0


def _next_seq(pane: str) -> int:
    path = _seq_file(pane)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    with open(path, "a+", encoding="utf-8") as handle:
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        raw = handle.read().strip()
        last = int(raw) if raw.isdigit() else 0
        seq = max(time.time_ns(), last + 1)
        handle.seek(0)
        handle.truncate()
        handle.write(str(seq))
        handle.flush()
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_UN)
    return seq


def _herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or "herdr"


def _report(pane: str, session: str, session_dir: Path, state: str, message: str | None) -> None:
    cmd = [_herdr_bin(), "pane", "report-agent", pane,
           "--source", SOURCE, "--agent", AGENT, "--state", state, "--seq", str(_next_seq(pane))]
    if message:
        cmd += ["--message", message[:500]]
    cmd += ["--agent-session-id", session, "--agent-session-path", str(session_dir),
            "--", "freehand", "--resume", session]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=REPORT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _release(pane: str) -> None:
    cmd = [_herdr_bin(), "pane", "release-agent", pane,
           "--source", SOURCE, "--agent", AGENT, "--seq", str(_next_seq(pane))]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=REPORT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _read_journal(journal: Path, pos: int) -> tuple[bool, int]:
    """Read new journal lines; True when a user message started or continued a turn."""
    try:
        size = journal.stat().st_size
    except OSError:
        return False, pos
    if size < pos:
        pos = 0
    if size == pos:
        return False, pos
    try:
        with open(journal, "rb") as handle:
            handle.seek(pos)
            data = handle.read(size - pos)
    except OSError:
        return False, pos
    new_user = False
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("kind") == "user":
            new_user = True
    return new_user, pos + len(data)


def _state_from_meta(meta: dict | None, *, interactive: bool, saw_user: bool) -> tuple[str, str | None]:
    if not meta:
        return ("idle" if interactive else "working"), None
    status = str(meta.get("status") or "")
    summary = str(meta.get("finish_summary") or "").strip()
    if status == "running":
        if interactive and not saw_user:
            return "idle", None       # stale running left by a previous interrupted process
        return "working", None
    if status in BLOCKED:
        return "blocked", (f"{status}: {summary}" if summary else status)
    return "idle", None


def _read_meta(path: Path) -> tuple[bytes | None, dict | None]:
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw, None
    return raw, data if isinstance(data, dict) else None


def cmd_watch(args: argparse.Namespace) -> int:
    pane, session = args.pane, args.session
    session_dir = Path(args.session_dir)
    info = _read_json(session_dir / "session.json") or {}
    interactive = info.get("interactive", True) is not False
    journal = session_dir / "log" / "journal.jsonl"
    meta_path = session_dir / ".state" / "meta.json"
    try:
        pos = journal.stat().st_size
    except OSError:
        pos = 0
    last_sent: tuple[str, str | None] | None = None
    saw_user = False
    turn_active = False
    turn_mark: bytes | None = None
    first = True
    reported_once = False
    while True:
        if not _pid_alive(args.freehand_pid):
            _release(pane)
            break
        new_user, pos = _read_journal(journal, pos)
        if new_user:
            saw_user = True
            turn_active = True
            turn_mark = None
        meta_raw, meta = _read_meta(meta_path)
        if turn_active:
            if turn_mark is None:
                turn_mark = meta_raw
            if meta_raw != turn_mark:
                status = str((meta or {}).get("status") or "")
                if status != "running":
                    turn_active = False
                turn_mark = meta_raw
        if turn_active:
            state, message = "working", None
        else:
            state, message = _state_from_meta(meta, interactive=interactive, saw_user=saw_user)
        if first or (state, message) != last_sent or new_user:
            _report(pane, session, session_dir, state, message)
            last_sent = (state, message)
            first = False
            reported_once = True
        time.sleep(POLL_S)
    if reported_once and _watcher_pid(pane) == os.getpid():
        try:
            _pid_file(pane).unlink()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="freehand-herdr")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install")
    sub.add_parser("uninstall")
    sub.add_parser("status")
    sub.add_parser("hook")
    watch = sub.add_parser("_watch")
    watch.add_argument("--pane", required=True)
    watch.add_argument("--session", required=True)
    watch.add_argument("--session-dir", required=True)
    watch.add_argument("--freehand-pid", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "install":
        return cmd_install()
    if args.command == "uninstall":
        return cmd_uninstall()
    if args.command == "status":
        return cmd_status()
    if args.command == "hook":
        return cmd_hook()
    return cmd_watch(args)


if __name__ == "__main__":
    sys.exit(main())
