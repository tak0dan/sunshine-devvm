"""Shared test fixtures: a temporary cache, stub docker/podman/qemu binaries first in PATH, a local bare git repository."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}

DOCKER = r"""#!/bin/bash
# stub for docker/podman: logs every call to $STUB_LOG, answers from files in $STUB_DIR
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$1 $2" in
  "info "*) exit 0;;
  "volume inspect") exit 0;;
  "image inspect") [ -f "$STUB_DIR/image-exists" ] && exit 0 || exit 1;;
  "container inspect") exit 1;;
  "inspect -f") echo true; exit 0;;
  "ps -aq") cat "$STUB_DIR/containers" 2>/dev/null; exit 0;;
  "images -q") cat "$STUB_DIR/images" 2>/dev/null; exit 0;;
  "volume ls") cat "$STUB_DIR/volumes" 2>/dev/null; exit 0;;
esac
[ "$1" = import ] && { cat > /dev/null; echo sha256:abc; exit 0; }
exit 0
"""
QEMU = r"""#!/bin/bash
echo "qemu $*" >> "$STUB_LOG"
name=""; pidfile=""
while [ $# -gt 0 ]; do case "$1" in -name) name=$2; shift;; -pidfile) pidfile=$2; shift;; esac; shift; done
bash -c 'sleep 300; true' "$name" >/dev/null 2>&1 </dev/null &
for _ in $(seq 100); do grep -q "$name" /proc/$!/cmdline 2>/dev/null && break; sleep 0.02; done
echo $! > "$pidfile"
"""
QEMU_IMG = r"""#!/bin/bash
echo "qemu-img $*" >> "$STUB_LOG"
for a in "$@"; do case "$a" in *.qcow2) touch "$a";; esac; done
"""


class Env(unittest.TestCase):
    """setUp: tmp dir with cache/, stubs/, a fake assembled filesystem and PATH = stubs + the system."""
    with_stubs = True

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="devvm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cache = self.tmp / "cache"
        self.stub = self.tmp / "stubs"
        self.stub.mkdir()
        self.log = self.tmp / "stub.log"
        self.log.touch()
        self.saved = dict(os.environ)
        self.addCleanup(self._restore)
        os.environ.update(GIT_ENV)
        os.environ.update({"STUB_LOG": str(self.log), "STUB_DIR": str(self.stub), "SUNSHINE_DEVVM_DIR": str(self.cache)})
        os.environ.pop("SUNSHINE_REPO", None)
        os.environ.pop("DEVVM_VOLUME", None)
        if self.with_stubs:
            for n, body in (("docker", DOCKER), ("podman", DOCKER), ("qemu-system-x86_64", QEMU), ("qemu-img", QEMU_IMG)):
                self.script(n, body)
        os.environ["PATH"] = f"{self.stub}:{os.environ['PATH']}"
        os.environ["DISPLAY"] = ""
        os.environ["WAYLAND_DISPLAY"] = ""

    def _restore(self):
        os.environ.clear()
        os.environ.update(self.saved)
        for pidf in self.cache.glob("vms/*/qemu.pid"):
            try:
                os.kill(int(pidf.read_text()), 9)
            except (OSError, ValueError):
                pass

    def script(self, name, body):
        p = self.stub / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def calls(self):
        return self.log.read_text().splitlines()

    def assembled(self):
        out = self.cache / "out"
        out.mkdir(parents=True, exist_ok=True)
        for n in ("vmlinuz", "initramfs.img", "root.ext4"):
            (out / n).write_bytes(b"x")
        (self.cache / "key").write_text("k")

    def git(self, d, *a):
        return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()

    def make_remote(self):
        """A bare repo 'origin.git' and a working clone 'work' to push new commits from."""
        self.origin = self.tmp / "origin.git"
        self.work = self.tmp / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.work)], check=True, capture_output=True)
        (self.work / "tools").mkdir()
        (self.work / "tools" / "devvm").write_text("#!/bin/bash\necho devvm-stub \"$@\"; echo env DEVVM_DIR=$DEVVM_DIR VOL=$DEVVM_VOLUME\n")
        (self.work / "a.txt").write_text("one\n")
        self.commit("first")

    def commit(self, msg, name="a.txt", text=None):
        (self.work / name).write_text(text if text is not None else msg + "\n")
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", msg)
        self.git(self.work, "push", "-q", "origin", "HEAD:main")
