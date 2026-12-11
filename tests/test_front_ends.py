"""CLI smoke tests, a TUI test (fake screen and a real pty), a GUI offscreen smoke test."""
import contextlib
import io
import json
import os
import pty
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path

from helpers import ROOT, Env
from sunshine_devvm import cli, core, tui


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class Cli(Env):
    def test_no_command_prints_help(self):
        rc, out, _ = run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("pull", out)

    def test_every_subcommand_has_help(self):
        for sub in ("pull", "build", "boot", "boot vm", "boot docker", "shell", "ssh", "sync", "shot", "status", "list", "stop", "clean", "doctor"):
            with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
                cli.main(sub.split() + ["--help"])
            self.assertEqual(cm.exception.code, 0, sub)

    def test_pull_status_list_json(self):
        self.make_remote()
        rc, out, _ = run_cli("pull", "--url", str(self.origin), "--json")
        self.assertEqual((rc, json.loads(out)["status"]), (0, "cloned"))
        self.commit("more", "b.txt")
        rc, out, _ = run_cli("pull", "--url", str(self.origin))
        self.assertIn("1 new commit(s)", out)
        self.assertIn("more", out)
        rc, out, _ = run_cli("status", "--url", str(self.origin), "--json")
        st = json.loads(out)
        self.assertTrue(st["source"]["present"])
        self.assertEqual(st["instances"], [])
        self.assertEqual(run_cli("list", "--json")[1].strip(), "[]")

    def test_doctor_json(self):
        rc, out, _ = run_cli("doctor", "--json")
        names = {c["name"] for c in json.loads(out)}
        self.assertTrue({"git", "docker", "qemu-system-x86_64", "OVMF (UEFI firmware)", "KVM"} <= names)

    def test_boot_dry_runs(self):
        self.assembled()
        rc, out, _ = run_cli("boot", "vm", "--dry-run", "--headless", "--memory", "2G", "--cpus", "3", "--firmware", "bios", "--ssh-port", "2999")
        self.assertEqual(rc, 0)
        self.assertIn("would run: qemu-system-x86_64 -name sunshine-devvm-dev", out)
        self.assertIn("-smp 3 -m 2G", out)
        self.assertNotIn("pflash", out)
        rootfs = self.tmp / "rootfs"
        (rootfs / "usr").mkdir(parents=True)
        rc, out, _ = run_cli("boot", "docker", "--dry-run", "--rootfs", str(rootfs), "--mode", "shell")
        self.assertEqual(rc, 0)
        self.assertIn("/bin/bash -l", out)
        self.assertNotIn("--privileged", out)

    def test_errors_are_friendly_not_tracebacks(self):
        rc, _, err = run_cli("boot", "vm")
        self.assertEqual(rc, 1)
        self.assertIn("sunshine-devvm: no assembled filesystem", err)
        self.assertIn("sunshine-devvm build", err)
        rc, _, err = run_cli("boot", "vm", "--name", "../x")
        self.assertEqual(rc, 1)
        self.assertIn("bad name", err)
        rc, _, err = run_cli("shell")
        self.assertEqual(rc, 1)
        self.assertIn("nothing is running", err)
        rc, _, err = run_cli("stop", "ghost")
        self.assertEqual(rc, 1)

    def test_clean_dry_run_and_yes(self):
        vm = self.cache / "vms" / "z"
        vm.mkdir(parents=True)
        rc, out, _ = run_cli("clean", "--dry-run")
        self.assertIn("would delete VM disks", out)
        self.assertTrue(vm.exists())
        self.assertEqual(run_cli("clean", "--yes")[0], 0)
        self.assertFalse(vm.exists())

    def test_script_runs(self):
        p = subprocess.run([sys.executable, str(ROOT / "bin" / "sunshine-devvm"), "--version"], capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "sunshine-devvm 1.0.0"))


class FakeScreen:
    """Just enough of a curses window for tui.App."""
    def __init__(self, keys=()):
        self.keys = list(keys)
        self.drawn = []

    def getmaxyx(self): return (30, 100)
    def erase(self): self.drawn = []
    def refresh(self): pass
    def timeout(self, _): pass
    def move(self, *a): pass
    def clrtoeol(self): pass
    def hline(self, *a): pass
    def addnstr(self, y, x, s, n, *a): self.drawn.append(s)
    def getch(self): return self.keys.pop(0) if self.keys else 10


class Tui(Env):
    def setUp(self):
        super().setUp()
        import curses
        self.patches = [(curses, name, getattr(curses, name, None)) for name in ("curs_set", "ACS_HLINE", "A_REVERSE", "A_BOLD")]
        curses.curs_set = lambda *_: None
        for name in ("ACS_HLINE", "A_REVERSE", "A_BOLD"):
            setattr(curses, name, 0)
        self.addCleanup(lambda: [setattr(m, n, v) for m, n, v in self.patches if v is not None])

    def wait(self, app):
        while app.busy():
            time.sleep(0.05)
        app.drain()

    def test_doctor_and_pull_jobs_show_progress_in_the_log(self):
        self.make_remote()
        app = tui.App(FakeScreen(), core.Settings(cache=self.cache, url=str(self.origin)))
        app.do("o")
        self.wait(app)
        self.assertTrue(any("git" in l for l in app.lines))
        app.do("p")
        self.wait(app)
        self.assertTrue(any("cloning" in l for l in app.lines), app.lines)
        self.assertTrue(any("pull: done" in l for l in app.lines))
        app.refresh_status()
        self.assertTrue(any("checkout" in l and "first" in l for l in app.status_lines), app.status_lines)
        app.draw()
        self.assertTrue(any("[p]Pull" in l for l in app.scr.drawn))

    def test_errors_land_in_the_log(self):
        app = tui.App(FakeScreen([10, 10, 10, 10]), core.Settings(cache=self.cache))   # Enter accepts each default
        app.do("v")
        self.wait(app)
        self.assertTrue(any("no assembled filesystem" in l for l in app.lines), app.lines)
        self.assertTrue(any("sunshine-devvm build" in l for l in app.lines))

    def test_pty(self):
        env = dict(os.environ, TERM="xterm", PYTHONPATH=str(ROOT), COLUMNS="100", LINES="30")
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe(sys.executable, [sys.executable, str(ROOT / "bin" / "sunshine-devvm"), "tui"], env)
        seen = b""

        def pump(seconds):
            nonlocal seen
            end = time.time() + seconds
            while time.time() < end:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try:
                        seen += os.read(fd, 65536)
                    except OSError:
                        return

        pump(2)
        os.write(fd, b"o")                              # run the doctor
        pump(6)
        os.write(fd, b"q")
        pump(1)
        try:
            os.write(fd, b"y")                          # in case a job was still running and asked
        except OSError:
            pass
        pump(1)
        for _ in range(50):
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            self.fail("the TUI did not quit on q")
        self.assertIn(b"sunshine-devvm", seen)
        self.assertIn(b"Pull", seen)
        self.assertTrue(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status)

    def test_needs_a_terminal(self):
        p = subprocess.run([sys.executable, str(ROOT / "bin" / "sunshine-devvm"), "tui"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 1)
        self.assertIn("needs a terminal", p.stderr)


class Gui(Env):
    def test_offscreen_start(self):
        try:
            import PyQt6  # noqa: F401
        except ImportError:
            self.skipTest("PyQt6 is not installed")
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", SUNSHINE_DEVVM_GUI_SMOKE="1")
        p = subprocess.run([sys.executable, str(ROOT / "bin" / "sunshine-devvm-gui")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_window_runs_a_job_and_fills_the_table(self):
        try:
            import PyQt6  # noqa: F401
        except ImportError:
            self.skipTest("PyQt6 is not installed")
        code = f"""
import os, sys
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, {str(ROOT)!r})
from PyQt6.QtWidgets import QApplication
from sunshine_devvm import gui
app = QApplication([])
w = gui.Window()
w.run_job('doctor', lambda log: [log('line one'), log('line two')])
w.worker.wait(5000)
app.processEvents()
text = w.log.toPlainText()
assert 'line two' in text and '=== finished' in text, text
w.fill_table([{{'name': 'a', 'kind': 'vm', 'running': True, 'ssh_port': 1, 'pid': 5}}])
w.table.selectRow(0)
assert w.table.rowCount() == 1 and w.selected() == 'a'
w.run_job('bad', lambda log: (_ for _ in ()).throw(__import__('sunshine_devvm.core', fromlist=['x']).DevvmError('boom', 'try this')))
w.worker.wait(5000); app.processEvents()
assert 'ERROR: boom' in w.log.toPlainText()
print('gui ok')
"""
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60, env=dict(os.environ))
        self.assertIn("gui ok", p.stdout, p.stderr)


if __name__ == "__main__":
    unittest.main()
