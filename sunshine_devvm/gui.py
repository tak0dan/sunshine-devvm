"""sunshine-devvm-gui: a PyQt6 window over the same core as the CLI and the TUI."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__, core
from .core import DevvmError, Settings

try:
    from PyQt6.QtCore import QThread, QTimer, pyqtSignal
    from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                                 QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter,
                                 QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)
    from PyQt6.QtCore import Qt
except ImportError:                                   # pragma: no cover
    QApplication = None

TERMINALS = ["foot", "kitty", "konsole", "alacritty", "gnome-terminal", "xfce4-terminal", "xterm"]


if QApplication is not None:
    class Worker(QThread):
        line = pyqtSignal(str)
        failed = pyqtSignal(str, str)

        def __init__(self, fn):
            super().__init__()
            self.fn = fn

        def run(self) -> None:
            try:
                self.fn(self.line.emit)
            except DevvmError as e:
                self.failed.emit(str(e), e.hint)
            except Exception as e:                      # a bug must not close the window
                self.failed.emit(f"unexpected error: {e!r}", "")

    class Window(QMainWindow):
        def __init__(self, settings: Settings | None = None):
            super().__init__()
            self.s = settings or Settings()
            self.worker: Worker | None = None
            self.setWindowTitle(f"Sunshine devvm {__version__}")
            self.resize(1000, 720)
            root = QWidget()
            self.setCentralWidget(root)
            top = QHBoxLayout()

            src = QGroupBox("Source")
            f = QFormLayout(src)
            self.url = QLineEdit(self.s.url)
            self.branch = QLineEdit(self.s.branch)
            self.path = QLineEdit(self.s.path)
            self.path.setPlaceholderText("local checkout (empty: pull the URL)")
            self.repo_dir = QLineEdit(self.s.repo_dir)
            self.repo_dir.setPlaceholderText("[sunshine] package repository (default CHECKOUT/repo)")
            f.addRow("URL", self.url)
            f.addRow("Branch", self.branch)
            f.addRow("Local path", self.path)
            f.addRow("Packages", self.repo_dir)

            boot = QGroupBox("Boot")
            g = QFormLayout(boot)
            self.target = QComboBox()
            self.target.addItems(["VM (QEMU)", "Container (Docker/Podman)"])
            self.name = QLineEdit(self.s.name)
            self.memory = QLineEdit(self.s.memory)
            self.cpus = QSpinBox()
            self.cpus.setRange(1, 64)
            self.cpus.setValue(self.s.cpus)
            self.firmware = QComboBox()
            self.firmware.addItems(["uefi", "bios"])
            self.headless = QCheckBox("headless (serial log, no window)")
            self.keep = QCheckBox("keep the previous disk (default: overwrite)")
            self.mode = QComboBox()
            self.mode.addItems(["auto", "systemd", "shell"])
            self.engine = QComboBox()
            self.engine.addItems(["auto", "docker", "podman"])
            self.privileged = QCheckBox("privileged container (wide host access)")
            for label, w in (("Target", self.target), ("Name", self.name), ("Memory", self.memory), ("CPUs", self.cpus),
                             ("Firmware", self.firmware), ("", self.headless), ("", self.keep),
                             ("Container mode", self.mode), ("Engine", self.engine), ("", self.privileged)):
                g.addRow(label, w)
            top.addWidget(src, 1)
            top.addWidget(boot, 1)

            row = QHBoxLayout()
            self.buttons: dict[str, QPushButton] = {}
            for key, text, fn in (("pull", "Pull", self.do_pull), ("build", "Build", self.do_build), ("boot", "Boot", self.do_boot),
                                  ("shell", "Shell", self.do_shell), ("stop", "Stop", self.do_stop), ("clean", "Clean", self.do_clean),
                                  ("doctor", "Doctor", self.do_doctor), ("refresh", "Refresh", self.refresh)):
                b = QPushButton(text)
                b.clicked.connect(lambda _=False, fn=fn: fn())
                self.buttons[key] = b
                row.addWidget(b)
            self.progress = QProgressBar()
            self.progress.setRange(0, 1)
            self.progress.setMaximumWidth(160)
            row.addWidget(self.progress)

            self.status = QLabel()
            self.status.setWordWrap(True)
            self.table = QTableWidget(0, 5)
            self.table.setHorizontalHeaderLabels(["Name", "Kind", "State", "SSH port", "Detail"])
            self.table.horizontalHeader().setStretchLastSection(True)
            self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.table.setMaximumHeight(130)
            self.log = QPlainTextEdit()
            self.log.setReadOnly(True)
            self.log.setMaximumBlockCount(5000)
            self.log.setStyleSheet("font-family: monospace;")

            lay = QVBoxLayout(root)
            lay.addLayout(top)
            lay.addLayout(row)
            lay.addWidget(self.status)
            lay.addWidget(self.table)
            lay.addWidget(self.log, 1)
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.refresh_instances)
            self.timer.start(5000)
            self.refresh()

        # -- settings from the form
        def collect(self) -> Settings:
            s = self.s
            s.url, s.branch, s.path = self.url.text().strip() or core.DEFAULT_URL, self.branch.text().strip() or "main", self.path.text().strip()
            s.repo_dir = self.repo_dir.text().strip()
            s.name, s.memory, s.cpus = self.name.text().strip() or "dev", self.memory.text().strip() or "4G", self.cpus.value()
            s.firmware, s.headless, s.keep = self.firmware.currentText(), self.headless.isChecked(), self.keep.isChecked()
            s.mode, s.engine, s.privileged = self.mode.currentText(), self.engine.currentText(), self.privileged.isChecked()
            s.detach = s.mode == "shell"          # no terminal inside the window: the container keeps running, Shell enters it
            return s

        # -- jobs
        def run_job(self, title: str, fn) -> None:
            if self.worker and self.worker.isRunning():
                QMessageBox.information(self, "Busy", "Another job is still running.")
                return
            self.append(f"=== {title}")
            self.progress.setRange(0, 0)
            self.worker = Worker(fn)
            self.worker.line.connect(self.append)
            self.worker.failed.connect(self.on_failed)
            self.worker.finished.connect(self.on_finished)
            self.worker.start()

        def append(self, line: str) -> None:
            self.log.appendPlainText(line)

        def on_failed(self, msg: str, hint: str) -> None:
            self.append("ERROR: " + msg)
            if hint:
                self.append("  " + hint)

        def on_finished(self) -> None:
            self.progress.setRange(0, 1)
            self.append("=== finished")
            self.refresh()

        def do_pull(self):
            s = self.collect()
            self.run_job("pull", lambda log: core.pull(s, log))

        def do_build(self):
            s = self.collect()
            self.run_job("build", lambda log: core.build(s, log))

        def do_boot(self):
            s = self.collect()
            if self.target.currentIndex() == 0:
                self.run_job("boot VM", lambda log: core.boot_vm(s, log))
            else:
                self.run_job("boot container", lambda log: core.boot_docker(s, log))

        def selected(self) -> str | None:
            rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
            if rows:
                return self.table.item(rows[0].row(), 0).text()
            insts = core.list_instances(self.s.cache)
            return insts[0]["name"] if len(insts) == 1 else None

        def do_stop(self):
            n = self.selected()
            if not n:
                QMessageBox.information(self, "Stop", "Select an instance in the table.")
                return
            cache = self.s.cache
            self.run_job(f"stop {n}", lambda log: core.stop(cache, n, log))

        def do_shell(self):
            n = self.selected()
            if not n:
                QMessageBox.information(self, "Shell", "Select an instance in the table.")
                return
            term = next((t for t in TERMINALS if shutil.which(t)), None)
            if not term:
                self.append("no terminal emulator found; run:  sunshine-devvm shell " + n)
                return
            exe = shutil.which("sunshine-devvm") or str(Path(__file__).resolve().parent.parent / "bin" / "sunshine-devvm")
            flag = "-e" if term != "gnome-terminal" else "--"
            subprocess.Popen([term, flag, exe, "shell", n, "--cache", str(self.s.cache)])

        def do_clean(self):
            s = self.collect()
            plan = core.clean(Settings(**{**s.__dict__, "dry_run": True}), log=lambda _l: None)
            if not plan:
                self.append("nothing to clean")
                return
            if QMessageBox.question(self, "Clean", "Remove:\n\n" + "\n".join(plan[:20])) != QMessageBox.StandardButton.Yes:
                return
            self.run_job("clean", lambda log: core.clean(s, log=log))

        def do_doctor(self):
            s = self.collect()

            def doc(log):
                for c in core.doctor(s):
                    mark = {True: "ok", False: "MISSING", None: "optional"}[c.ok]
                    log(f"{mark:<8} {c.name:<24} {c.detail}")
                    if c.hint and c.ok is not True:
                        log("         -> " + c.hint)
            self.run_job("doctor", doc)

        # -- state
        def refresh(self):
            s = self.collect()
            try:
                st = core.status(s)
            except Exception as e:
                self.status.setText(f"status failed: {e}")
                return
            src, asm = st["source"], st["assembled"]
            self.status.setText(
                f"Checkout: {src.get('last') or 'not cloned yet (Pull)'}\n"
                f"Filesystem: {'assembled from ' + asm.get('commit', '?')[:10] if asm.get('ready') else 'not assembled (Build)'}"
                + (f", {asm['behind']} commit(s) behind" if asm.get("behind") else ""))
            self.fill_table(st["instances"])

        def refresh_instances(self):
            if not (self.worker and self.worker.isRunning()):
                self.fill_table(core.list_instances(self.s.cache))

        def fill_table(self, insts: list) -> None:
            self.table.setRowCount(len(insts))
            for r, i in enumerate(insts):
                detail = f"pid {i.get('pid')}" if i["kind"] == "vm" else f"{i.get('engine')} {i.get('mode')}"
                for c, v in enumerate([i["name"], i["kind"], "running" if i["running"] else "stopped", str(i.get("ssh_port", "")), detail]):
                    self.table.setItem(r, c, QTableWidgetItem(v))


def main(argv: list) -> int:
    if QApplication is None:
        print("sunshine-devvm-gui needs PyQt6", file=sys.stderr)
        print("  install it:  sudo pacman -S python-pyqt6   (the CLI and `sunshine-devvm tui` work without it)", file=sys.stderr)
        return 1
    app = QApplication.instance() or QApplication([sys.argv[0]] + list(argv))
    app.setApplicationName("sunshine-devvm")
    w = Window()
    w.show()
    if os.environ.get("SUNSHINE_DEVVM_GUI_SMOKE") == "1":      # start, show, quit: used by the tests
        QTimer.singleShot(300, app.quit)
    return app.exec()
