import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "freehand_herdr.py"


def make_fake_herdr(tmp: Path) -> tuple[Path, Path]:
    log = tmp / "herdr.log"
    fake = tmp / "fake-herdr"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\nwith open(os.environ['FAKE_HERDR_LOG'], 'a', encoding='utf-8') as f:\n    f.write(json.dumps(sys.argv[1:]) + '\\n')\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return fake, log


def read_calls(log: Path) -> list[list[str]]:
    try:
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    except FileNotFoundError:
        return []


def wait_for(predicate, timeout: float = 6.0):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting for condition")


class PluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="herdr-freehand-test-"))
        self.home = self.tmp / "freehand"
        self.home.mkdir()
        self.fake, self.log = make_fake_herdr(self.tmp)

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def run_cli(self, *args, env=None):
        merged = {**os.environ, "FREEHAND_HOME": str(self.home), **(env or {})}
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=merged,
                              capture_output=True, text=True, timeout=10)

    def test_install_is_idempotent_and_preserves_other_hooks(self):
        settings = self.home / "config.json"
        settings.write_text(json.dumps({"model": "x", "hooks": {
            "on_session_start": [{"command": "/bin/true"}],
            "post_turn": ["/bin/echo done"],
        }}), encoding="utf-8")
        first = self.run_cli("install")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_cli("install")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len([e for e in json.loads(settings.read_text(encoding="utf-8"))
                              ["hooks"]["on_session_start"] if "herdr" in str(e)]), 1)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["hooks"]["post_turn"], ["/bin/echo done"])
        entries = data["hooks"]["on_session_start"]
        ours = [e for e in entries if "herdr" in str(e)]
        self.assertEqual(len(ours), 1, entries)
        self.assertIn("/bin/true", [e.get("command") if isinstance(e, dict) else e for e in entries])
        self.assertTrue(ours[0].endswith(" hook"), ours[0])
        hook = self.home / "herdr" / "hook.py"
        self.assertTrue(hook.is_file())
        self.assertTrue(os.access(hook, os.X_OK))

        status = self.run_cli("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        report = json.loads(status.stdout)
        self.assertTrue(report["hook_installed"])
        self.assertEqual(len(report["on_session_start"]), 1)

        removed = self.run_cli("uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["hooks"]["on_session_start"], [{"command": "/bin/true"}])
        self.assertFalse(hook.exists())

    def make_session(self, sid: str, interactive: bool, meta=None):
        session_dir = self.home / "sessions" / sid
        (session_dir / "log").mkdir(parents=True)
        (session_dir / ".state").mkdir()
        (session_dir / "session.json").write_text(json.dumps({"id": sid, "interactive": interactive}),
                                                  encoding="utf-8")
        (session_dir / "log" / "journal.jsonl").write_text("", encoding="utf-8")
        if meta is not None:
            (session_dir / ".state" / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return session_dir

    def start_watcher(self, sid: str, session_dir: Path, pid: int):
        env = {**os.environ, "FREEHAND_HOME": str(self.home),
               "FAKE_HERDR_LOG": str(self.log), "HERDR_BIN_PATH": str(self.fake),
               "HERDR_ENV": "1", "HERDR_SOCKET_PATH": "/tmp/fake.sock", "HERDR_PANE_ID": "w1:p1"}
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "_watch", "--pane", "w1:p1",
                                 "--session", sid, "--session-dir", str(session_dir),
                                 "--freehand-pid", str(pid)], env=env)
        self.addCleanup(proc.terminate)
        return proc

    def reports(self):
        return [c for c in read_calls(self.log) if c[:3] == ["pane", "report-agent", "w1:p1"]]

    def releases(self):
        return [c for c in read_calls(self.log) if c[:3] == ["pane", "release-agent", "w1:p1"]]

    def state_of(self, call):
        return call[call.index("--state") + 1]

    def test_interactive_watcher_reports_states_resume_and_release(self):
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.kill)
        sid = "20261224-000000-abc123"
        session_dir = self.make_session(sid, True, {"status": "running"})
        self.start_watcher(sid, session_dir, sleeper.pid)

        first = wait_for(lambda: self.reports() and self.reports()[0])
        self.assertEqual(self.state_of(first), "idle")
        self.assertIn("--source", first)
        self.assertIn("freehand", first)
        self.assertIn("--agent-session-id", first)
        self.assertEqual(first[first.index("--agent-session-id") + 1], sid)
        self.assertEqual(first[-4:], ["--", "freehand", "--resume", sid])

        with open(session_dir / "log" / "journal.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": 1, "turn": 1, "kind": "user", "text": "hi"}) + "\n")
        working = wait_for(lambda: next((c for c in self.reports() if self.state_of(c) == "working"), None))
        self.assertNotIn("--message", working)

        (session_dir / ".state" / "meta.json").write_text(
            json.dumps({"status": "error", "finish_summary": "upstream 500"}), encoding="utf-8")
        blocked = wait_for(lambda: next((c for c in self.reports() if self.state_of(c) == "blocked"), None))
        self.assertIn("upstream 500", blocked[blocked.index("--message") + 1])

        (session_dir / ".state" / "meta.json").write_text(json.dumps({"status": "idle"}), encoding="utf-8")
        wait_for(lambda: self.state_of(self.reports()[-1]) == "idle" and len(self.reports()) >= 4)

        seqs = [int(c[c.index("--seq") + 1]) for c in self.reports()]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))

        sleeper.terminate()
        sleeper.wait(timeout=3)
        wait_for(lambda: self.releases())

    def test_headless_watcher_starts_working_then_idle(self):
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.kill)
        sid = "20261224-000000-head01"
        session_dir = self.make_session(sid, False, None)
        self.start_watcher(sid, session_dir, sleeper.pid)
        first = wait_for(lambda: self.reports() and self.reports()[0])
        self.assertEqual(self.state_of(first), "working")
        (session_dir / ".state" / "meta.json").write_text(
            json.dumps({"status": "done", "finish_summary": ""}), encoding="utf-8")
        wait_for(lambda: any(self.state_of(c) == "idle" for c in self.reports()))

    def test_hook_requires_herdr_env_and_starts_watcher(self):
        sid = "20261224-000000-hook01"
        session_dir = self.make_session(sid, True, {"status": "idle"})
        # Not inside Herdr: no watcher, no files.
        env = {**os.environ, "FREEHAND_HOME": str(self.home), "FAKE_HERDR_LOG": str(self.log),
               "HERDR_BIN_PATH": str(self.fake)}
        env.pop("HERDR_ENV", None)
        payload = json.dumps({"event": "on_session_start", "session": sid, "cwd": str(self.tmp)})
        done = subprocess.run([sys.executable, str(SCRIPT), "hook"], input=payload, env=env,
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(done.returncode, 0, done.stderr)
        time.sleep(0.5)
        self.assertEqual(self.reports(), [])
        self.assertEqual(list((self.home / "herdr" / "run").glob("watch-*.pid")) if (self.home / "herdr" / "run").exists() else [], [])

        # Inside Herdr: starts a watcher that reports and is stopped by a new session start.
        env.update(HERDR_ENV="1", HERDR_SOCKET_PATH="/tmp/fake.sock", HERDR_PANE_ID="w1:p1")
        done = subprocess.run([sys.executable, str(SCRIPT), "hook"], input=payload, env=env,
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(done.returncode, 0, done.stderr)
        wait_for(lambda: self.reports())
        pid_file = self.home / "herdr" / "run" / "watch-w1_p1.pid"
        first_pid = int(pid_file.read_text(encoding="utf-8").strip())
        done = subprocess.run([sys.executable, str(SCRIPT), "hook"], input=payload, env=env,
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(done.returncode, 0, done.stderr)
        second_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertNotEqual(first_pid, second_pid)
        wait_for(lambda: not Path(f"/proc/{first_pid}").exists() or
                 Path(f"/proc/{first_pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z")
        os.kill(second_pid, signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
