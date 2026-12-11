"""sunshine-devvm tui: a stdlib-curses front end over the same core as the CLI and the GUI."""
from __future__ import annotations

import curses
import queue
import threading
import time
from pathlib import Path

from . import core
from .core import DevvmError, Settings

MENU = [
    ("p", "Pull", "fetch the latest repository (fast-forward only)"),
    ("b", "Build", "assemble the filesystem"),
    ("v", "Boot VM", "QEMU"),
    ("d", "Boot container", "Docker / Podman"),
    ("s", "Shell", "ssh / exec into an instance"),
    ("x", "Stop", "stop an instance"),
    ("c", "Clean", "remove what this tool created"),
    ("o", "Doctor", "check prerequisites"),
    ("u", "Source", "change URL, branch or local path"),
    ("r", "Refresh", "status"),
    ("q", "Quit", ""),
]
MAXLOG = 2000


class App:
    def __init__(self, stdscr, settings: Settings | None = None):
        self.scr = stdscr
        self.s = settings or Settings()
        self.lines: list[str] = []
        self.q: "queue.Queue[str]" = queue.Queue()
        self.job: threading.Thread | None = None
        self.job_name = ""
        self.status_lines: list[str] = []
        self.message = "press a key from the menu"
        self.scroll = 0
        self.refresh_status()

    # -- log and jobs
    def log(self, line: str) -> None:        # may be called from the job thread
        self.q.put(line)

    def busy(self) -> bool:
        return bool(self.job and self.job.is_alive())

    def start(self, name: str, fn) -> None:
        if self.busy():
            self.message = f"{self.job_name} is still running"
            return

        def runner():
            try:
                fn()
                self.log(f"--- {name}: done")
            except DevvmError as e:
                self.log(f"--- {name}: {e}")
                if e.hint:
                    self.log("    " + e.hint)
            except Exception as e:           # a bug must not kill the screen
                self.log(f"--- {name}: unexpected error: {e!r}")
            self.q.put("\0refresh")
        self.job_name = name
        self.job = threading.Thread(target=runner, daemon=True)
        self.job.start()

    def drain(self) -> None:
        try:
            while True:
                line = self.q.get_nowait()
                if line == "\0refresh":
                    self.refresh_status()
                    continue
                self.lines.append(line)
                if len(self.lines) > MAXLOG:
                    del self.lines[:200]
        except queue.Empty:
            pass

    def refresh_status(self) -> None:
        try:
            st = core.status(self.s)
        except Exception as e:
            self.status_lines = [f"status failed: {e}"]
            return
        src, asm = st["source"], st["assembled"]
        self.status_lines = [
            f"source     {'local ' + src['path'] if src['local'] else src['url'] + ' ' + src['branch']}",
            f"checkout   {src.get('last') or 'not cloned yet (press p)'}",
            f"filesystem {'assembled from ' + asm.get('commit', '?')[:10] if asm.get('ready') else 'not assembled (press b)'}"
            + (f", {asm['behind']} commit(s) behind" if asm.get("behind") else ""),
        ]
        insts = st["instances"]
        self.status_lines.append("instances  " + ("none" if not insts else "  ".join(
            f"{i['name']}:{i['kind']}:{'up' if i['running'] else 'down'}" for i in insts)))

    # -- prompts
    def ask(self, label: str, default: str = "") -> str | None:
        h, w = self.scr.getmaxyx()
        buf = list(default)
        self.scr.timeout(-1)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                self.scr.move(h - 1, 0)
                self.scr.clrtoeol()
                self.scr.addnstr(h - 1, 0, f"{label}: {''.join(buf)}", w - 1)
                ch = self.scr.getch()
                if ch in (10, 13, curses.KEY_ENTER):
                    return "".join(buf)
                if ch == 27:
                    return None
                if ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                elif 32 <= ch < 127:
                    buf.append(chr(ch))
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.scr.timeout(200)

    def choose(self, label: str, options: list[str]) -> str | None:
        v = self.ask(f"{label} ({'/'.join(options)})", options[0])
        if v is None:
            return None
        if v not in options:
            self.message = f"{v!r} is not one of {options}"
            return None
        return v

    def running_names(self) -> list[str]:
        return [i["name"] for i in core.list_instances(self.s.cache)]

    def pick_instance(self) -> str | None:
        names = self.running_names()
        if not names:
            self.message = "no instances"
            return None
        if len(names) == 1:
            return names[0]
        return self.ask("instance (" + ", ".join(names) + ")", names[0])

    # -- actions
    def do(self, key: str) -> bool:
        """Handle one menu key; return False to quit."""
        s = self.s
        if key == "q":
            if not self.busy():
                return False
            return self.ask("a job is running; quit anyway? (y/N)", "") not in ("y", "Y")
        if key == "p":
            self.start("pull", lambda: core.pull(s, self.log))
        elif key == "b":
            fresh = self.ask("assemble from scratch? (y/N)", "n")
            if fresh is None:
                return True
            s.fresh = fresh.lower().startswith("y")
            self.start("build", lambda: core.build(s, self.log))
        elif key == "v":
            name = self.ask("name", s.name)
            if name is None:
                return True
            s.name = name
            mem = self.ask("memory", s.memory)
            if mem is None:
                return True
            s.memory = mem
            head = self.ask("headless? (y/N)", "y" if s.headless else "n")
            if head is None:
                return True
            s.headless = head.lower().startswith("y")
            fw = self.choose("firmware", ["uefi", "bios"])
            if fw:
                s.firmware = fw
            s.console = False
            self.start("boot vm", lambda: core.boot_vm(s, self.log))
        elif key == "d":
            name = self.ask("name", s.name)
            if name is None:
                return True
            s.name = name
            mode = self.choose("mode", ["auto", "systemd", "shell"])
            if mode is None:
                return True
            s.mode = mode
            priv = self.ask("privileged? (y/N)", "n")
            s.privileged = bool(priv and priv.lower().startswith("y"))
            if s.mode == "shell":
                s.detach = True                      # a full-screen interface cannot host an interactive container shell
                self.message = "shell mode runs detached here; use Shell to enter it"
            else:
                s.detach = False
            self.start("boot container", lambda: core.boot_docker(s, self.log))
        elif key == "s":
            n = self.pick_instance()
            if n:
                self.shell(n)
        elif key == "x":
            n = self.pick_instance()
            if n:
                self.start("stop", lambda: core.stop(s.cache, n, self.log))
        elif key == "c":
            imgs = self.ask("also remove images and the volume? (y/N)", "n")
            if imgs is None:
                return True
            allv = imgs.lower().startswith("y")
            self.start("clean", lambda: core.clean(s, images=allv, volume=allv, log=self.log))
        elif key == "o":
            def doc():
                for c in core.doctor(s):
                    mark = {True: "ok", False: "MISSING", None: "optional"}[c.ok]
                    self.log(f"{mark:<8} {c.name:<24} {c.detail}")
                    if c.hint and c.ok is not True:
                        self.log("         -> " + c.hint)
            self.start("doctor", doc)
        elif key == "u":
            url = self.ask("URL", s.url)
            if url:
                s.url = url
                br = self.ask("branch", s.branch)
                s.branch = br or s.branch
                path = self.ask("local checkout path (empty: use the URL)", s.path)
                s.path = path or ""
            self.refresh_status()
        elif key == "r":
            self.refresh_status()
        return True

    def shell(self, name: str) -> None:
        """Leave curses, run the CLI's shell, come back."""
        import subprocess
        import sys
        curses.endwin()
        try:
            subprocess.call([sys.executable, "-m", "sunshine_devvm.cli", "shell", name, "--cache", str(self.s.cache)],
                            env={**__import__("os").environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
        finally:
            self.scr.refresh()

    # -- drawing
    def draw(self) -> None:
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 12 or w < 50:
            scr.addnstr(0, 0, "terminal too small (needs 50x12)", w - 1)
            scr.refresh()
            return
        scr.addnstr(0, 0, f" sunshine-devvm {core_version()}  ".ljust(w - 1), w - 1, curses.A_REVERSE)
        for i, line in enumerate(self.status_lines[:5]):
            scr.addnstr(1 + i, 1, line, w - 2)
        row = 1 + max(len(self.status_lines), 4) + 1
        menu = "  ".join(f"[{k}]{n}" for k, n, _ in MENU)
        scr.addnstr(row, 1, menu, w - 2, curses.A_BOLD)
        scr.hline(row + 1, 0, curses.ACS_HLINE, w)
        top, bottom = row + 2, h - 2
        shown = self.lines[-(bottom - top):] if self.scroll == 0 else self.lines[max(0, len(self.lines) - (bottom - top) - self.scroll):len(self.lines) - self.scroll]
        for i, line in enumerate(shown):
            scr.addnstr(top + i, 1, line, w - 2)
        state = f"running: {self.job_name} " + "|/-\\"[int(time.time() * 4) % 4] if self.busy() else "idle"
        scr.addnstr(h - 2, 0, f" {state}   {self.message}".ljust(w - 1), w - 1, curses.A_REVERSE)
        scr.refresh()

    def loop(self) -> None:
        self.scr.timeout(200)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        while True:
            self.drain()
            self.draw()
            ch = self.scr.getch()
            if ch == -1:
                continue
            if ch == curses.KEY_PPAGE:
                self.scroll = min(self.scroll + 5, max(0, len(self.lines) - 1))
            elif ch == curses.KEY_NPAGE:
                self.scroll = max(0, self.scroll - 5)
            elif 0 < ch < 256 and chr(ch).lower() in {k for k, _, _ in MENU}:
                self.message = ""
                try:
                    if not self.do(chr(ch).lower()):
                        return
                except DevvmError as e:
                    self.message = str(e)


def core_version() -> str:
    from . import __version__
    return __version__


def _curses_main(stdscr) -> None:
    App(stdscr).loop()


def main() -> int:
    import sys
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("sunshine-devvm tui needs a terminal", file=sys.stderr)
        return 1
    curses.wrapper(_curses_main)
    return 0
