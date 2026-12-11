"""sunshine-devvm core: pull the SunshineOS repository, assemble its filesystem, boot it in QEMU or a container.

Standard library only. The CLI, the TUI and the GUI are thin front ends: they build a `Settings`, call the functions here and
show the lines passed to the `log` callback. Nothing here installs software; missing tools raise `DevvmError` with a hint.
"""
from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

APP = "sunshine-devvm"
LABEL = "org.sunshine-devvm"          # every container, image and volume this tool creates carries LABEL=1
DEFAULT_URL = "https://github.com/tak0dan/SunshineOS"
DEFAULT_BRANCH = "main"
VOLUME = "sunshine-devvm-root"        # the Docker volume tools/devvm assembles the filesystem into
BUILDER_IMAGE = "sunshineos-builder"  # made by tools/devvm from the checkout's Dockerfile
IMAGE_REPO = "sunshine-devvm/rootfs"
DEFAULT_VM_PORT = 2223                # 2222 is tools/devvm, 2224 is test/qvm.py
DEFAULT_CT_PORT = 2225

Log = Callable[[str], None]


class DevvmError(Exception):
    """A problem the user can act on. `hint` says what to do (never an automatic install)."""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


def _noop(_line: str) -> None:
    pass


# ----------------------------------------------------------------------------------------------------------------- settings

@dataclass
class Settings:
    cache: Path = field(default_factory=lambda: cache_dir())
    # source
    url: str = DEFAULT_URL
    branch: str = DEFAULT_BRANCH
    path: str = ""                    # a local checkout: used as it is, nothing is pulled
    # build
    repo_dir: str = ""                # the [sunshine] package repository (default: $SUNSHINE_REPO or CHECKOUT/repo)
    fresh: bool = False               # build --fresh: assemble from nothing
    from_iso: bool = False            # build --from-iso: copy the tree of a make-iso.sh build
    # boot (common)
    name: str = "dev"
    ssh_port: int = 0                 # 0: the default of the target
    memory: str = "4G"
    cpus: int = 4
    dry_run: bool = False
    # vm
    firmware: str = "uefi"            # uefi | bios
    headless: bool = False
    console: bool = False             # serial console on this terminal (foreground), implies headless
    disk_size: str = ""               # virtual size of the system disk (empty: that of the image)
    blank_disk: str = "40G"           # a second, blank disk for installs ("none": no second disk)
    keep: bool = False                # keep the disk of the previous run of this name (default: overwrite it)
    kvm: bool = True
    wait: int = 0                     # seconds to wait for ssh after boot
    # docker
    engine: str = "auto"              # auto | docker | podman
    mode: str = "auto"                # auto | systemd | shell
    privileged: bool = False
    rootfs_dir: str = ""              # use this directory instead of the assembled filesystem
    rebuild_image: bool = False
    detach: bool = False
    publish: list = field(default_factory=list)

    def asdict(self) -> dict:
        d = dataclasses.asdict(self)
        d["cache"] = str(self.cache)
        return d


def cache_dir(env: Optional[dict] = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("SUNSHINE_DEVVM_DIR") or env.get("DEVVM_DIR") or Path.home() / ".cache" / "sunshine-devvm")


class Paths:
    def __init__(self, cache: Path):
        self.cache = Path(cache)
        self.out = self.cache / "out"
        self.key = self.cache / "key"
        self.state = self.cache / "state.json"
        self.instances = self.cache / "instances"
        self.vms = self.cache / "vms"
        self.src = self.cache / "src"

    def ensure(self) -> None:
        for d in (self.cache, self.instances, self.vms, self.src):
            d.mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------------------------------------------------------------ helpers

def which(tool: str) -> Optional[str]:
    return shutil.which(tool)


HINTS = {
    "git": "install git:  sudo pacman -S git",
    "qemu-system-x86_64": "install QEMU:  sudo pacman -S qemu-desktop   (qemu-base for headless only)",
    "qemu-img": "install QEMU:  sudo pacman -S qemu-desktop",
    "docker": "install Docker:  sudo pacman -S docker; sudo systemctl enable --now docker; sudo usermod -aG docker $USER  (then log in again)",
    "podman": "install Podman:  sudo pacman -S podman",
    "ssh": "install OpenSSH:  sudo pacman -S openssh",
    "ssh-keygen": "install OpenSSH:  sudo pacman -S openssh",
    "bash": "install bash:  sudo pacman -S bash",
}
OVMF_CODE = ["/usr/share/edk2/x64/OVMF_CODE.4m.fd", "/usr/share/edk2-ovmf/x64/OVMF_CODE.4m.fd", "/usr/share/OVMF/OVMF_CODE_4M.fd",
             "/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/edk2/x64/OVMF_CODE.fd", "/usr/share/edk2-ovmf/x64/OVMF_CODE.fd"]


def require(tool: str) -> str:
    p = which(tool)
    if not p:
        raise DevvmError(f"{tool} is not installed", HINTS.get(tool, f"install {tool} with your package manager"))
    return p


def find_ovmf() -> tuple[str, str]:
    for code in OVMF_CODE:
        if os.path.isfile(code):
            for vars_ in (code.replace("CODE", "VARS"), code.replace("_CODE", "_VARS")):
                if os.path.isfile(vars_):
                    return code, vars_
    raise DevvmError("UEFI firmware (OVMF) was not found", "install it:  sudo pacman -S edk2-ovmf     (or boot with --firmware bios)")


def run(cmd: list, log: Log = _noop, cwd=None, env: Optional[dict] = None, check: bool = False) -> int:
    """Run a command, pass every output line to `log`, return the exit code."""
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    log("$ " + " ".join(str(c) for c in cmd))
    try:
        p = subprocess.Popen([str(c) for c in cmd], cwd=cwd, env=full_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1)
    except FileNotFoundError:
        name = str(cmd[0])
        raise DevvmError(f"{name} is not installed", HINTS.get(name, ""))
    assert p.stdout is not None
    buf = ""
    last_progress = 0.0
    while True:                                        # split on \n and \r; progress bars (\r) are logged once a second
        ch = p.stdout.read(1)
        if ch == "":
            break
        if ch in "\r\n":
            if buf.strip() and (ch == "\n" or time.time() - last_progress >= 1.0):
                log(buf.rstrip())
                if ch == "\r":
                    last_progress = time.time()
            buf = ""
        else:
            buf += ch
    if buf.strip():
        log(buf.rstrip())
    p.stdout.close()
    rc = p.wait()
    if check and rc != 0:
        raise DevvmError(f"{cmd[0]} failed (exit {rc})")
    return rc


def capture(cmd: list, cwd=None, env: Optional[dict] = None, timeout: Optional[float] = 60) -> tuple[int, str]:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    try:
        p = subprocess.run([str(c) for c in cmd], cwd=cwd, env=full_env, capture_output=True, text=True, errors="replace",
                           stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return p.returncode, (p.stdout + p.stderr).strip()


def read_json(p: Path, default):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def write_json(p: Path, data) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, p)


_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}$")


def check_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise DevvmError(f"bad name {name!r}", "use letters, digits, '.', '_' or '-' (at most 41 characters)")
    return name


def mem_mb(value: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)[iI]?[bB]?\s*", str(value))
    if not m:
        raise DevvmError(f"bad memory size {value!r}", "write 2048, 2048M or 4G")
    n, unit = float(m.group(1)), m.group(2).lower()
    mb = n * {"": 1, "k": 1 / 1024, "m": 1, "g": 1024}[unit]
    if mb < 256:
        raise DevvmError(f"{value} of memory is too little", "give at least 256M (2G or more for the full system)")
    return int(mb)


def check_size(value: str, what: str = "size") -> str:
    if not re.fullmatch(r"\d+(\.\d+)?[kKmMgGtT]?", str(value or "")):
        raise DevvmError(f"bad {what} {value!r}", "write 20G, 512M ...")
    return value


def pid_alive(pid: int, needle: str = "") -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OverflowError):
        return False
    if needle:
        try:
            return needle.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
    return True


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


# ------------------------------------------------------------------------------------------------------------------- source

@dataclass
class PullResult:
    status: str                       # cloned | updated | up-to-date | ahead | local
    path: str
    branch: str
    head: str
    old: str = ""                     # the commit before this pull ("" when freshly cloned)
    commits: list = field(default_factory=list)   # one line each, newest first (at most 40)
    files: list = field(default_factory=list)     # "M path" lines (at most 200)
    ncommits: int = 0

    def asdict(self) -> dict:
        return dataclasses.asdict(self)


def src_slug(s: Settings) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", re.sub(r"\.git$", "", s.url.rstrip("/")))[-40:].strip("_")
    h = hashlib.sha1(f"{s.url}\0{s.branch}".encode()).hexdigest()[:8]
    return f"{base}-{re.sub(r'[^A-Za-z0-9._-]+', '_', s.branch)}-{h}"


def checkout_dir(s: Settings) -> Path:
    if s.path:
        return Path(s.path).expanduser().resolve()
    return Paths(s.cache).src / src_slug(s)


def git(d: Path, *args: str, timeout: Optional[float] = 120) -> tuple[int, str]:
    return capture(["git", "-C", str(d), *args], env={"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}, timeout=timeout)


def head_of(d: Path) -> str:
    rc, out = git(d, "rev-parse", "HEAD")
    return out if rc == 0 else ""


def pull(s: Settings, log: Log = _noop) -> PullResult:
    """Clone or fast-forward the repository cache. Never rebases, resets or discards anything."""
    if s.path:
        d = checkout_dir(s)
        if not d.is_dir():
            raise DevvmError(f"{d} is not a directory", "give the path of a SunshineOS checkout with --path")
        log(f"using the local checkout {d} (nothing is pulled)")
        return PullResult("local", str(d), "", head_of(d))
    require("git")
    P = Paths(s.cache)
    P.ensure()
    d = checkout_dir(s)
    env = {"GIT_TERMINAL_PROMPT": "0"}
    if not (d / ".git").exists():
        if d.exists() and any(d.iterdir()):
            raise DevvmError(f"{d} exists and is not a git checkout", "remove it or pick another cache with --cache")
        log(f"cloning {s.url} ({s.branch}) into {d}")
        if run(["git", "clone", "--progress", "--branch", s.branch, "--single-branch", s.url, str(d)], log, env=env) != 0:
            shutil.rmtree(d, ignore_errors=True)
            raise DevvmError(f"could not clone {s.url} branch {s.branch}", "check the URL, the branch name and the network")
        res = PullResult("cloned", str(d), s.branch, head_of(d), "")
        _remember(P, s, res)
        return res
    rc, cur = git(d, "symbolic-ref", "--short", "-q", "HEAD")
    if rc != 0 or cur != s.branch:
        raise DevvmError(f"the cached checkout {d} is on {cur or 'a detached HEAD'}, not on {s.branch}",
                         "its local state is kept; fix it with git or remove the directory")
    old = head_of(d)
    log(f"fetching {s.url} ({s.branch})")
    if run(["git", "-C", str(d), "fetch", "--progress", s.url, s.branch], log, env=env) != 0:
        raise DevvmError(f"could not fetch {s.url} branch {s.branch}", "check the URL, the branch name and the network")
    rc, new = git(d, "rev-parse", "FETCH_HEAD")
    if rc != 0:
        raise DevvmError("fetch gave no commit")
    if new == old:
        log(f"already up to date at {old[:10]}")
        res = PullResult("up-to-date", str(d), s.branch, old, old)
        _remember(P, s, res)
        return res
    if git(d, "merge-base", "--is-ancestor", new, old)[0] == 0:
        log(f"local {old[:10]} is ahead of {s.url} {new[:10]}: nothing to merge, local commits kept")
        return PullResult("ahead", str(d), s.branch, old, old)
    if git(d, "merge-base", "--is-ancestor", old, new)[0] != 0:
        raise DevvmError(f"the cached checkout has diverged from {s.url} ({old[:10]} vs {new[:10]}): nothing was changed",
                         f"resolve it with git in {d}, or remove that directory to start again")
    rc, out = git(d, "merge", "--ff-only", new)
    if rc != 0:
        raise DevvmError("fast-forward refused, nothing was changed:\n" + out,
                         f"your uncommitted changes in {d} overlap with the incoming ones; commit or stash them with git")
    _, commits = git(d, "log", "--oneline", "-n", "40", f"{old}..{new}")
    _, count = git(d, "rev-list", "--count", f"{old}..{new}")
    _, files = git(d, "diff", "--name-status", old, new)
    res = PullResult("updated", str(d), s.branch, new, old, commits.splitlines(), files.splitlines()[:200], int(count or 0))
    log(f"updated {old[:10]} -> {new[:10]}: {res.ncommits} commit(s), {len(files.splitlines())} file(s) changed")
    for line in res.commits[:15]:
        log("  " + line)
    _remember(P, s, res)
    return res


def _remember(P: Paths, s: Settings, res: PullResult) -> None:
    st = read_json(P.state, {})
    st.setdefault("pulled", {})[src_slug(s)] = {"head": res.head, "time": int(time.time()), "url": s.url, "branch": s.branch,
                                                "last_change": {"from": res.old, "to": res.head, "ncommits": res.ncommits,
                                                                "commits": res.commits[:15]}}
    write_json(P.state, st)


# ---------------------------------------------------------------------------------------------------------------- assemble

def volume_name() -> str:
    return os.environ.get("DEVVM_VOLUME") or VOLUME


def repo_packages_dir(s: Settings, checkout: Path) -> Path:
    cand = [s.repo_dir, os.environ.get("SUNSHINE_REPO", ""), str(checkout / "repo")]
    for c in cand:
        if c and list(Path(c).expanduser().glob("*.pkg.tar.zst")):
            return Path(c).expanduser()
    raise DevvmError("no [sunshine] package repository found (no *.pkg.tar.zst)",
                     f"pass --repo-dir DIR (or set SUNSHINE_REPO), or build one with {checkout}/make-iso.sh")


def build(s: Settings, log: Log = _noop) -> dict:
    """Assemble the filesystem the ISO is made from (overlay + airootfs + package list) by running the checkout's own
    tools/devvm build, so the assembly logic exists once, in the repository."""
    d = checkout_dir(s)
    script = d / "tools" / "devvm"
    if not script.is_file():
        raise DevvmError(f"{script} not found", "pull the repository first:  sunshine-devvm pull   (or fix --path)")
    require("bash")
    require("docker")
    require("ssh-keygen")
    rc, _ = capture(["docker", "info"], timeout=30)
    if rc != 0:
        raise DevvmError("Docker is installed but not usable by you",
                         "start it:  sudo systemctl enable --now docker;  join the group:  sudo usermod -aG docker $USER (log in again)")
    repo = repo_packages_dir(s, d)
    P = Paths(s.cache)
    P.ensure()
    vol = volume_name()
    if capture(["docker", "volume", "inspect", vol])[0] != 0:
        capture(["docker", "volume", "create", "--label", f"{LABEL}=1", vol])
    env = {"DEVVM_DIR": str(s.cache), "SUNSHINE_REPO": str(repo), "DEVVM_VOLUME": vol}
    cmd = ["bash", str(script), "build"]
    if s.fresh:
        cmd.append("--fresh")
    elif s.from_iso:
        cmd.append("--from-iso")
    if s.dry_run:
        log("would run: " + " ".join(cmd) + f"   env {env}")
        return {}
    log(f"assembling the filesystem from {d} (this downloads packages the first time; it can take a long time)")
    if run(cmd, log, cwd=d, env=env) != 0:
        raise DevvmError("tools/devvm build failed", "the lines above say why; `sunshine-devvm doctor` checks the prerequisites")
    info = {"commit": head_of(d), "checkout": str(d), "time": int(time.time()), "volume": vol, "repo": str(repo),
            "mode": "fresh" if s.fresh else "from-iso" if s.from_iso else "incremental"}
    st = read_json(P.state, {})
    st["assembled"] = info
    write_json(P.state, st)
    log("filesystem assembled: " + str(P.out))
    return info


def assembled_info(cache: Path) -> dict:
    P = Paths(cache)
    info = dict(read_json(P.state, {}).get("assembled", {}))
    files = {n: (P.out / n).is_file() for n in ("vmlinuz", "initramfs.img", "root.ext4")}
    info["files"] = files
    info["ready"] = all(files.values()) and P.key.is_file()
    if files["root.ext4"]:
        info["image_mtime"] = int((P.out / "root.ext4").stat().st_mtime)
    return info


# ------------------------------------------------------------------------------------------------------------------ instances

def instance_file(P: Paths, name: str) -> Path:
    return P.instances / f"{check_name(name)}.json"


def container_prefix() -> str:
    return "sunshine-devvm-"


def list_instances(cache: Path) -> list[dict]:
    P = Paths(cache)
    out = []
    for f in sorted(P.instances.glob("*.json")):
        inst = read_json(f, None)
        if not inst:
            continue
        inst["running"] = instance_running(inst)
        out.append(inst)
    return out


def instance_running(inst: dict) -> bool:
    if inst.get("kind") == "vm":
        return bool(inst.get("pid")) and pid_alive(int(inst["pid"]), "sunshine-devvm-" + inst["name"])
    eng = inst.get("engine")
    if inst.get("kind") == "docker" and eng and which(eng):
        rc, out = capture([eng, "inspect", "-f", "{{.State.Running}}", inst.get("container", "")], timeout=20)
        return rc == 0 and out.strip() == "true"
    return False


class _Guard:
    """Holds the per-name start lock and refuses a second instance of the same name (VM or container)."""

    def __init__(self, P: Paths, name: str):
        P.ensure()
        self.P, self.name = P, check_name(name)
        self.fd = os.open(P.instances / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            raise DevvmError(f"another sunshine-devvm is starting {name!r} right now")
        old = read_json(instance_file(P, name), None)
        if old and instance_running(old):
            self.release()
            what = f"pid {old.get('pid')}" if old.get("kind") == "vm" else f"container {old.get('container')}"
            raise DevvmError(f"{name!r} is already running ({old.get('kind')}, {what})",
                             f"stop it first:  sunshine-devvm stop {name}   (or use another --name)")

    def release(self) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.release()


# ------------------------------------------------------------------------------------------------------------------------ vm

def ssh_base(P: Paths, port: int) -> list:
    return ["ssh", "-i", str(P.key), "-p", str(port), "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", "root@127.0.0.1"]


def vm_dir(P: Paths, name: str) -> Path:
    return P.vms / check_name(name)


def vm_command(s: Settings, P: Paths, checkout: Optional[Path], ovmf: Optional[tuple], kvm: bool) -> list:
    """The qemu command line (a pure function: tests read it)."""
    d = vm_dir(P, s.name)
    port = s.ssh_port or DEFAULT_VM_PORT
    mem_mb(s.memory)
    headless = s.headless or s.console
    cmd = ["qemu-system-x86_64", "-name", f"sunshine-devvm-{s.name}", "-machine", "q35" + (",accel=kvm" if kvm else ""),
           "-cpu", "host" if kvm else "max", "-smp", str(int(s.cpus)), "-m", s.memory]
    if kvm:
        cmd.append("-enable-kvm")
    if s.firmware == "uefi" and ovmf:
        cmd += ["-drive", f"if=pflash,format=raw,readonly=on,file={ovmf[0]}", "-drive", f"if=pflash,format=raw,file={d / 'vars.fd'}"]
    append = "root=/dev/vda rw console=ttyS0" + ("" if headless else " console=tty0")
    cmd += ["-kernel", str(P.out / "vmlinuz"), "-initrd", str(P.out / "initramfs.img"), "-append", append,
            "-drive", f"file={d / 'system.qcow2'},if=virtio"]
    if s.blank_disk and s.blank_disk != "none":
        cmd += ["-drive", f"file={d / 'blank.qcow2'},if=virtio"]
    if checkout and checkout.is_dir():
        cmd += ["-virtfs", f"local,path={checkout},mount_tag=sunshine,security_model=none,readonly=on"]
    if (P.out / "media").is_dir():
        cmd += ["-virtfs", f"local,path={P.out / 'media'},mount_tag=media,security_model=none,readonly=on"]
    cmd += ["-netdev", f"user,id=n,hostfwd=tcp:127.0.0.1:{port}-:22", "-device", "virtio-net-pci,netdev=n"]
    cmd += ["-display", "none" if headless else "gtk"]
    if not headless:
        cmd += ["-vga", "virtio"]
    cmd += ["-qmp", f"unix:{d / 'qmp'},server,nowait", "-pidfile", str(d / "qemu.pid")]
    if s.console:
        cmd += ["-serial", "mon:stdio"]
    else:
        cmd += ["-serial", f"file:{d / 'serial.log'}", "-daemonize"]
    return cmd


def boot_vm(s: Settings, log: Log = _noop) -> dict:
    P = Paths(s.cache)
    check_name(s.name)
    if s.firmware not in ("uefi", "bios"):
        raise DevvmError("--firmware is uefi or bios")
    info = assembled_info(s.cache)
    if not info["ready"]:
        raise DevvmError("no assembled filesystem in " + str(P.out), "run:  sunshine-devvm pull && sunshine-devvm build")
    require("qemu-system-x86_64")
    require("qemu-img")
    ovmf = find_ovmf() if s.firmware == "uefi" else None
    for v in (s.disk_size,) + (() if s.blank_disk == "none" else (s.blank_disk,)):
        if v:
            check_size(v)
    kvm = s.kvm and os.access("/dev/kvm", os.R_OK | os.W_OK)
    if s.kvm and not kvm:
        log("warning: /dev/kvm is not usable, running without KVM (slow); fix: sudo modprobe kvm_intel (or kvm_amd), add yourself to the kvm group")
    if not (s.headless or s.console or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        log("no graphical session found: booting headless (serial log in the VM directory)")
        s.headless = True
    port = s.ssh_port or DEFAULT_VM_PORT
    checkout = checkout_dir(s) if (s.path or checkout_dir(s).is_dir()) else None
    d = vm_dir(P, s.name)
    with _Guard(P, s.name):
        if not port_free(port):
            raise DevvmError(f"port {port} is in use", "pick another with --ssh-port")
        d.mkdir(parents=True, exist_ok=True)
        root = P.out / "root.ext4"
        sysdisk = d / "system.qcow2"
        reuse = s.keep and sysdisk.exists()
        if reuse and sysdisk.stat().st_mtime < root.stat().st_mtime:
            log("the assembled image is newer than the kept disk: starting clean instead")
            reuse = False
        if s.dry_run:
            cmd = vm_command(s, P, checkout, ovmf, kvm)
            log("would run: " + " ".join(cmd))
            return {"command": cmd}
        if not reuse:                                  # overwrite mode: a new copy-on-write disk over the read-only image
            sysdisk.unlink(missing_ok=True)
            args = ["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(root), "-F", "raw", str(sysdisk)]
            if s.disk_size:
                args.append(s.disk_size)
            run(args, log, check=True)
            if s.blank_disk != "none":
                (d / "blank.qcow2").unlink(missing_ok=True)
                run(["qemu-img", "create", "-q", "-f", "qcow2", str(d / "blank.qcow2"), s.blank_disk], log, check=True)
            if ovmf:
                shutil.copyfile(ovmf[1], d / "vars.fd")
        (d / "serial.log").unlink(missing_ok=True)
        cmd = vm_command(s, P, checkout, ovmf, kvm)
        inst = {"name": s.name, "kind": "vm", "ssh_port": port, "dir": str(d), "started": int(time.time()), "headless": s.headless or s.console,
                "firmware": s.firmware, "memory": s.memory, "cpus": s.cpus, "pid": 0}
        write_json(instance_file(P, s.name), inst)
        if s.console:                                   # foreground: the serial console is this terminal
            log("serial console on this terminal; leave QEMU with Ctrl-A X")
            p = subprocess.Popen(cmd)
            inst["pid"] = p.pid
            write_json(instance_file(P, s.name), inst)
            p.wait()
            instance_file(P, s.name).unlink(missing_ok=True)
            return inst
        if run(cmd, log) != 0:
            instance_file(P, s.name).unlink(missing_ok=True)
            raise DevvmError("QEMU did not start", "the lines above say why")
        try:
            inst["pid"] = int((d / "qemu.pid").read_text().strip())
        except (OSError, ValueError):
            instance_file(P, s.name).unlink(missing_ok=True)
            raise DevvmError("QEMU left no pid file")
        write_json(instance_file(P, s.name), inst)
    log(f"VM {s.name!r} started (pid {inst['pid']}); serial log {d / 'serial.log'}; ssh port {port}")
    if s.wait:
        if wait_ssh(P, port, s.wait, log):
            log("ssh is up:  sunshine-devvm ssh " + s.name)
        else:
            log(f"ssh did not answer within {s.wait}s (the system may still be starting; see the serial log)")
    return inst


def wait_ssh(P: Paths, port: int, timeout: int, log: Log = _noop) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        rc, _ = capture(ssh_base(P, port) + ["true"], timeout=10)
        if rc == 0:
            return True
        time.sleep(3)
    return False


def qmp(sock: Path, command: str, arguments: Optional[dict] = None, timeout: float = 10) -> dict:
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(str(sock))
        f = s.makefile("rw")
        f.readline()
        for execute, args in (("qmp_capabilities", None), (command, arguments)):
            f.write(json.dumps({"execute": execute, **({"arguments": args} if args else {})}) + "\n")
            f.flush()
            while True:
                line = f.readline()
                if not line:
                    return {}
                reply = json.loads(line)
                if "return" in reply or "error" in reply:
                    break
            if "error" in reply:
                raise DevvmError(f"QEMU: {reply['error'].get('desc')}")
        return reply.get("return", {})
    except OSError as e:
        raise DevvmError(f"cannot talk to the VM ({e})")
    finally:
        s.close()


# ---------------------------------------------------------------------------------------------------------------------- docker

def pick_engine(want: str) -> str:
    if want not in ("auto", "docker", "podman"):
        raise DevvmError("--engine is auto, docker or podman")
    order = ["docker", "podman"] if want == "auto" else [want]
    for e in order:
        if which(e):
            return e
    raise DevvmError("neither docker nor podman is installed" if want == "auto" else f"{want} is not installed", HINTS["docker"] + "\n  or  " + HINTS["podman"])


def image_tag(cache: Path, rootfs_dir: str = "") -> str:
    if rootfs_dir:
        st = Path(rootfs_dir).stat()
        return "dir-" + hashlib.sha1(f"{Path(rootfs_dir).resolve()}{int(st.st_mtime)}".encode()).hexdigest()[:10]
    a = read_json(Paths(cache).state, {}).get("assembled", {})
    return f"{(a.get('commit') or 'local')[:10]}-{a.get('time', 0)}"


EXCLUDES = ["./boot", "./var/cache/pacman/pkg", "./var/lib/pacman/sync", "./root/.ssh/known_hosts"]


def rootfs_tar_cmd(s: Settings, engine: str) -> list:
    """The command that writes the assembled root as a tar stream on stdout."""
    ex = [f"--exclude={e}" for e in EXCLUDES]
    if s.rootfs_dir:
        return ["tar", "-C", str(Path(s.rootfs_dir).expanduser()), *ex, "-c", "."]
    return ["docker", "run", "--rm", "--label", f"{LABEL}=1", "-v", f"{volume_name()}:/vm:ro", BUILDER_IMAGE,
            "tar", "-C", "/vm/root", *ex, "-c", "."]


def import_cmd(engine: str, tag: str) -> list:
    return [engine, "import", "--change", f"LABEL {LABEL}=1", "--change", 'CMD ["/usr/lib/systemd/systemd"]', "-", f"{IMAGE_REPO}:{tag}"]


def ensure_image(s: Settings, engine: str, log: Log = _noop) -> str:
    tag = image_tag(s.cache, s.rootfs_dir)
    ref = f"{IMAGE_REPO}:{tag}"
    if not s.rebuild_image and capture([engine, "image", "inspect", ref])[0] == 0:
        log(f"image {ref} exists")
        return ref
    if s.rootfs_dir:
        if not (Path(s.rootfs_dir).expanduser() / "usr").is_dir():
            raise DevvmError(f"{s.rootfs_dir} does not look like a root filesystem (no usr/)")
    else:
        if not assembled_info(s.cache).get("commit") and not assembled_info(s.cache)["files"]["root.ext4"]:
            raise DevvmError("no assembled filesystem", "run:  sunshine-devvm pull && sunshine-devvm build   (or pass --rootfs DIR)")
        require("docker")
        if capture(["docker", "volume", "inspect", volume_name()])[0] != 0:
            raise DevvmError(f"the Docker volume {volume_name()} does not exist", "run:  sunshine-devvm build")
    log(f"importing the filesystem as {ref} (this copies the whole system; the first time takes minutes and disk space)")
    if s.dry_run:
        log("would run: " + " ".join(rootfs_tar_cmd(s, engine)) + " | " + " ".join(import_cmd(engine, tag)))
        return ref
    prod = subprocess.Popen(rootfs_tar_cmd(s, engine), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    cons = subprocess.Popen(import_cmd(engine, tag), stdin=prod.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert prod.stdout is not None
    prod.stdout.close()
    out, _ = cons.communicate()
    err = prod.stderr.read().decode(errors="replace") if prod.stderr else ""
    prod.wait()
    for line in out.splitlines():
        log(line)
    if prod.returncode != 0 or cons.returncode != 0:
        capture([engine, "rmi", ref])
        raise DevvmError(f"{engine} import failed", (err or out).strip()[-400:])
    return ref


def container_name(name: str) -> str:
    return container_prefix() + check_name(name)


def docker_run_cmd(s: Settings, engine: str, ref: str, mode: str) -> list:
    """The `docker|podman run` command (pure). Never --privileged unless asked."""
    name = container_name(s.name)
    cmd = [engine, "run", "--name", name, "--hostname", f"devvm-{s.name}", "--label", f"{LABEL}=1", "--label", f"{LABEL}.name={s.name}"]
    cmd += ["-m", f"{mem_mb(s.memory)}m", "--cpus", str(int(s.cpus))]
    port = s.ssh_port or DEFAULT_CT_PORT
    cmd += ["-p", f"127.0.0.1:{port}:22"]
    for p in s.publish:
        cmd += ["-p", p]
    if s.privileged:
        cmd.append("--privileged")
    if mode == "systemd":
        cmd += ["-d", "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp", "--stop-signal", "SIGRTMIN+3"]
        if engine == "podman":
            cmd += ["--systemd=always"]
        else:
            cmd += ["--cgroupns=host", "-v", "/sys/fs/cgroup:/sys/fs/cgroup:rw"]
        cmd += [ref, "/usr/lib/systemd/systemd"]
    else:
        if s.detach:
            cmd += ["--rm", "-d", ref, "sleep", "infinity"]
        else:
            cmd += ["--rm", "-it", ref, "/bin/bash", "-l"]
    return cmd


def boot_docker(s: Settings, log: Log = _noop) -> dict:
    P = Paths(s.cache)
    check_name(s.name)
    if s.mode not in ("auto", "systemd", "shell"):
        raise DevvmError("--mode is auto, systemd or shell")
    engine = pick_engine(s.engine)
    rc, _ = capture([engine, "info"], timeout=30)
    if rc != 0:
        raise DevvmError(f"{engine} is installed but not usable by you", HINTS["docker"] if engine == "docker" else "check `podman info`")
    port = s.ssh_port or DEFAULT_CT_PORT
    P.ensure()
    with _Guard(P, s.name):
        cname = container_name(s.name)
        if capture([engine, "container", "inspect", cname])[0] == 0:       # a stopped leftover of ours
            lab = capture([engine, "inspect", "-f", '{{index .Config.Labels "%s"}}' % LABEL, cname])[1]
            if lab.strip() != "1":
                raise DevvmError(f"a container named {cname} exists and was not made by sunshine-devvm", "use another --name")
            run([engine, "rm", "-f", cname], log)
        if not port_free(port) and not s.dry_run:
            raise DevvmError(f"port {port} is in use", "pick another with --ssh-port")
        ref = ensure_image(s, engine, log)
        mode = s.mode
        if mode == "auto":
            mode = "systemd"
        cmd = docker_run_cmd(s, engine, ref, mode)
        if s.dry_run:
            log("would run: " + " ".join(cmd))
            return {"command": cmd, "mode": mode}
        inst = {"name": s.name, "kind": "docker", "engine": engine, "container": cname, "image": ref, "mode": mode, "ssh_port": port,
                "started": int(time.time()), "privileged": s.privileged}
        write_json(instance_file(P, s.name), inst)
        if mode == "shell" and not s.detach:
            log("interactive shell on the assembled root (no init); exit to remove the container")
            rc = subprocess.call(cmd)
            instance_file(P, s.name).unlink(missing_ok=True)
            return {**inst, "exit": rc}
        rc = run(cmd, log)
        if rc != 0:
            instance_file(P, s.name).unlink(missing_ok=True)
            raise DevvmError(f"{engine} run failed", "the lines above say why")
        if mode == "systemd":
            state = _wait_systemd(engine, cname, 25, log)
            inst["systemd"] = state
            if state == "dead":
                logs = capture([engine, "logs", "--tail", "15", cname])[1]
                log(logs)
                run([engine, "rm", "-f", cname], log)
                if s.mode == "auto":
                    log("systemd could not start in this container (rootless or restricted engine); falling back to a shell")
                    s.mode = "shell"
                    instance_file(P, s.name).unlink(missing_ok=True)
                    cmd = docker_run_cmd(s, engine, ref, "shell")
                    inst["mode"] = "shell"
                    write_json(instance_file(P, s.name), inst)
                    rc = subprocess.call(cmd)
                    instance_file(P, s.name).unlink(missing_ok=True)
                    return {**inst, "exit": rc}
                instance_file(P, s.name).unlink(missing_ok=True)
                raise DevvmError("systemd did not start as PID 1 in the container",
                                 "use --mode shell, or --privileged (gives the container wide access to the host), or --engine podman")
        write_json(instance_file(P, s.name), inst)
    log(f"container {cname} started ({mode}); enter it:  sunshine-devvm shell {s.name}")
    return inst


def _wait_systemd(engine: str, cname: str, timeout: int, log: Log) -> str:
    end = time.time() + timeout
    state = "starting"
    while time.time() < end:
        rc, out = capture([engine, "inspect", "-f", "{{.State.Running}}", cname], timeout=15)
        if rc != 0 or out.strip() != "true":
            return "dead"
        rc, out = capture([engine, "exec", cname, "systemctl", "is-system-running"], timeout=15)
        state = out.strip().splitlines()[-1] if out.strip() else state
        if state in ("running", "degraded"):
            log(f"systemd is PID 1 ({state})")
            return state
        time.sleep(2)
    return state


# ----------------------------------------------------------------------------------------------------------------------- stop

def stop(cache: Path, name: str, log: Log = _noop) -> bool:
    P = Paths(cache)
    f = instance_file(P, name)
    inst = read_json(f, None)
    if not inst:
        raise DevvmError(f"no instance named {name!r}", "see:  sunshine-devvm list")
    if inst["kind"] == "vm":
        pid = int(inst.get("pid") or 0)
        sock = Path(inst["dir"]) / "qmp"
        if pid and pid_alive(pid, "sunshine-devvm-" + name):
            for how in ("system_powerdown", "quit"):
                try:
                    qmp(sock, how)
                except DevvmError:
                    break                                  # no monitor: go straight to the signals
                for _ in range(30 if how == "system_powerdown" else 10):
                    if not pid_alive(pid, "sunshine-devvm-" + name):
                        break
                    time.sleep(0.5)
                if not pid_alive(pid, "sunshine-devvm-" + name):
                    break
            if pid_alive(pid, "sunshine-devvm-" + name):
                os.kill(pid, signal.SIGTERM)
                time.sleep(2)
            if pid_alive(pid, "sunshine-devvm-" + name):
                os.kill(pid, signal.SIGKILL)
        log(f"VM {name} stopped")
    else:
        eng = inst.get("engine", "docker")
        if which(eng):
            run([eng, "rm", "-f", inst["container"]], log)
        log(f"container {inst['container']} removed")
    f.unlink(missing_ok=True)
    return True


# ----------------------------------------------------------------------------------------------------------------------- clean

def clean(s: Settings, vms: bool = True, containers: bool = True, images: bool = False, volume: bool = False, sources: bool = False,
          log: Log = _noop) -> list:
    """Remove only what this tool created. Containers, images and the volume are found by their label; VM disks live under
    CACHE/vms. Returns the list of actions (done, or planned with dry_run)."""
    P = Paths(s.cache)
    actions: list = []

    def do(desc: str, fn) -> None:
        actions.append(desc)
        log(("would " if s.dry_run else "") + desc)
        if not s.dry_run:
            fn()

    if vms or containers:
        for inst in list_instances(s.cache):
            do(f"stop {inst['kind']} instance {inst['name']}", lambda n=inst["name"]: stop(s.cache, n, log))
    if vms and P.vms.is_dir():
        for d in sorted(P.vms.iterdir()):
            do(f"delete VM disks {d}", lambda d=d: shutil.rmtree(d, ignore_errors=True))
    for eng in ("docker", "podman"):
        if not which(eng):
            continue
        if containers:
            rc, out = capture([eng, "ps", "-aq", "--filter", f"label={LABEL}=1"])
            for cid in out.split() if rc == 0 else []:
                do(f"remove {eng} container {cid}", lambda cid=cid, eng=eng: capture([eng, "rm", "-f", cid]))
        if images:
            rc, out = capture([eng, "images", "-q", "--filter", f"label={LABEL}=1"])
            for iid in sorted(set(out.split())) if rc == 0 else []:
                do(f"remove {eng} image {iid}", lambda iid=iid, eng=eng: capture([eng, "rmi", "-f", iid]))
        if volume and eng == "docker":
            rc, out = capture([eng, "volume", "ls", "-q", "--filter", f"label={LABEL}=1"])
            for v in out.split() if rc == 0 else []:
                do(f"remove docker volume {v}", lambda v=v: capture([eng, "volume", "rm", v]))
    if sources and P.src.is_dir():
        for d in sorted(P.src.iterdir()):
            do(f"delete cached clone {d}", lambda d=d: shutil.rmtree(d, ignore_errors=True))
    return actions


# --------------------------------------------------------------------------------------------------------------------- status

def status(s: Settings) -> dict:
    P = Paths(s.cache)
    d = checkout_dir(s)
    src = {"url": s.url, "branch": s.branch, "path": str(d), "present": d.is_dir() and (d / ".git").exists(), "local": bool(s.path)}
    if src["present"] and which("git"):
        src["head"] = head_of(d)
        rc, subj = git(d, "log", "-1", "--format=%h %s (%cr)")
        src["last"] = subj if rc == 0 else ""
    st = read_json(P.state, {})
    if not s.path:
        src["pulled"] = st.get("pulled", {}).get(src_slug(s))
    asm = assembled_info(s.cache)
    if asm.get("commit") and src.get("head") and asm["commit"] != src["head"] and src["present"]:
        rc, n = git(d, "rev-list", "--count", f"{asm['commit']}..HEAD")
        asm["behind"] = int(n) if rc == 0 and n.isdigit() else None
    return {"cache": str(s.cache), "source": src, "assembled": asm, "instances": list_instances(s.cache)}


# --------------------------------------------------------------------------------------------------------------------- doctor

@dataclass
class Check:
    name: str
    ok: Optional[bool]               # True ok, False missing/broken, None optional and missing
    detail: str
    hint: str = ""
    needed_for: str = ""

    def asdict(self) -> dict:
        return dataclasses.asdict(self)


def doctor(s: Optional[Settings] = None) -> list:
    s = s or Settings()
    out: list = []

    def tool(name: str, needed: str, optional: bool = False) -> bool:
        p = which(name)
        out.append(Check(name, True if p else (None if optional else False), p or "not found", "" if p else HINTS.get(name, ""), needed))
        return bool(p)

    tool("git", "pull")
    tool("bash", "build (runs tools/devvm)")
    tool("ssh", "ssh into the VM")
    tool("ssh-keygen", "build (creates the VM key)")
    if tool("docker", "build, and the container target", optional=False):
        rc, msg = capture(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30)
        out.append(Check("docker daemon", rc == 0, f"server {msg}" if rc == 0 else msg.splitlines()[-1][:120] if msg else "no answer",
                         "" if rc == 0 else "sudo systemctl enable --now docker;  sudo usermod -aG docker $USER (then log in again)", "build, container target"))
    if tool("podman", "alternative container engine", optional=True):
        rc, msg = capture(["podman", "info", "--format", "{{.Version.Version}}"], timeout=30)
        out.append(Check("podman usable", rc == 0 or None, f"version {msg}" if rc == 0 else "podman info failed", "", "container target"))
    have_q = tool("qemu-system-x86_64", "VM target")
    tool("qemu-img", "VM target")
    try:
        code, _ = find_ovmf()
        out.append(Check("OVMF (UEFI firmware)", True, code, "", "VM target, --firmware uefi"))
    except DevvmError as e:
        out.append(Check("OVMF (UEFI firmware)", False, "not found", e.hint, "VM target, --firmware uefi"))
    kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
    out.append(Check("KVM", True if kvm else None, "/dev/kvm usable" if kvm else "/dev/kvm not usable (the VM runs, slowly)",
                     "" if kvm else "enable virtualisation in the firmware; sudo usermod -aG kvm $USER", "VM speed"))
    try:
        import PyQt6  # noqa: F401
        out.append(Check("python-pyqt6", True, "available", "", "sunshine-devvm-gui"))
    except ImportError:
        out.append(Check("python-pyqt6", None, "missing (only the window is unavailable)", "sudo pacman -S python-pyqt6", "sunshine-devvm-gui"))
    try:
        free = shutil.disk_usage(s.cache if Path(s.cache).exists() else Path(s.cache).parent if Path(s.cache).parent.exists() else Path.home()).free
        out.append(Check("disk space", free > 30 * 2**30 or None, f"{free / 2**30:.0f} GB free at {s.cache}",
                         "" if free > 30 * 2**30 else "the assembled system takes about 20 GB", "build"))
    except OSError:
        pass
    asm = assembled_info(s.cache)
    out.append(Check("assembled filesystem", True if asm["ready"] else None, "ready" if asm["ready"] else "not built yet",
                     "" if asm["ready"] else "sunshine-devvm pull && sunshine-devvm build", "boot"))
    out.append(Check("tooling policy", True, "this tool never installs anything; every hint above is for you to run", "", ""))
    _ = have_q
    return out
