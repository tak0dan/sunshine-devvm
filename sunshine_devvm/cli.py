"""sunshine-devvm command line."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__, core
from .core import DevvmError, Settings

DESCRIPTION = """Pull the SunshineOS repository, assemble the filesystem the ISO is made from, and boot it in a QEMU VM or a
Docker/Podman container, without building an ISO. The same functions are in `sunshine-devvm tui` and `sunshine-devvm-gui`."""

EPILOG = """examples:
  sunshine-devvm pull                       fetch the latest main (fast-forward only) and show what changed
  sunshine-devvm build                      assemble the filesystem (needs Docker and the [sunshine] package repository)
  sunshine-devvm boot vm --headless --wait 180      boot it in QEMU and wait for ssh
  sunshine-devvm boot docker --mode shell   a shell on the assembled root in a container
  sunshine-devvm shell dev                  ssh into the VM (or exec into the container) named dev
  sunshine-devvm clean --dry-run            show what would be removed
Cache: $SUNSHINE_DEVVM_DIR or ~/.cache/sunshine-devvm. Nothing is ever installed by this tool."""


def _source_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("source")
    g.add_argument("--url", default=None, help=f"repository to pull (default {core.DEFAULT_URL}; a local path or file:// URL works too)")
    g.add_argument("--branch", default=None, help="branch (default main)")
    g.add_argument("--path", default=None, help="use this local SunshineOS checkout as it is (nothing is pulled)")
    g.add_argument("--cache", default=None, help="cache directory (default $SUNSHINE_DEVVM_DIR or ~/.cache/sunshine-devvm)")


def _build_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("assembly")
    g.add_argument("--repo-dir", default=None, help="the [sunshine] package repository (default $SUNSHINE_REPO or CHECKOUT/repo)")
    g.add_argument("--fresh", action="store_true", help="assemble from nothing (tools/devvm build --fresh)")
    g.add_argument("--from-iso", action="store_true", help="copy the tree of a make-iso.sh build (tools/devvm build --from-iso)")


def _boot_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", default="dev", help="instance name; one instance per name at a time (default dev)")
    p.add_argument("--memory", default="4G", help="memory: 2048, 2048M or 4G (default 4G)")
    p.add_argument("--cpus", type=int, default=4, help="CPUs (default 4)")
    p.add_argument("--ssh-port", type=int, default=0, help="host port forwarded to the guest's ssh (default 2223 VM, 2225 container)")
    p.add_argument("--dry-run", action="store_true", help="print the command, run nothing")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sunshine-devvm", description=DESCRIPTION, epilog=EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"sunshine-devvm {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    p = sub.add_parser("pull", help="clone or fast-forward the repository cache and show what changed")
    _source_args(p)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("build", help="assemble the filesystem from the checkout (runs its tools/devvm build)")
    _source_args(p)
    _build_args(p)
    p.add_argument("--pull", action="store_true", help="pull first")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("boot", help="boot the assembled filesystem in a VM or a container")
    bs = p.add_subparsers(dest="target", metavar="vm|docker")
    v = bs.add_parser("vm", help="QEMU (direct kernel boot, UEFI or BIOS firmware)")
    _source_args(v)
    _boot_common(v)
    v.add_argument("--firmware", choices=["uefi", "bios"], default="uefi")
    v.add_argument("--headless", action="store_true", help="no window; serial log in CACHE/vms/NAME/serial.log")
    v.add_argument("--console", action="store_true", help="serial console on this terminal, in the foreground (implies --headless)")
    v.add_argument("--disk-size", default="", help="virtual size of the system disk (default: that of the image)")
    v.add_argument("--blank-disk", default="40G", help="size of the second blank disk for installs, or none (default 40G, sparse)")
    v.add_argument("--keep", action="store_true", help="keep the disk of the previous run of this name (default: start clean, overwrite)")
    v.add_argument("--no-kvm", action="store_true", help="do not use KVM")
    v.add_argument("--wait", type=int, default=0, metavar="SEC", help="wait up to SEC seconds for ssh")
    v.add_argument("--pull", action="store_true", help="pull first")
    d = bs.add_parser("docker", help="Docker or Podman container (systemd as PID 1 when possible, otherwise a shell)")
    _source_args(d)
    _boot_common(d)
    d.add_argument("--engine", choices=["auto", "docker", "podman"], default="auto")
    d.add_argument("--mode", choices=["auto", "systemd", "shell"], default="auto",
                   help="systemd: boot the init system detached; shell: interactive bash, no init; auto: systemd, else shell")
    d.add_argument("--privileged", action="store_true", help="run with --privileged (off by default; wide access to the host)")
    d.add_argument("--rootfs", default="", metavar="DIR", help="import this directory instead of the assembled filesystem")
    d.add_argument("--rebuild-image", action="store_true", help="import the image again")
    d.add_argument("-d", "--detach", action="store_true", help="shell mode: keep the container running in the background")
    d.add_argument("-p", "--publish", action="append", default=[], metavar="HOST:CONTAINER", help="publish another port (repeatable)")

    for name, h in (("shell", "a shell in a running instance: ssh into a VM, exec into a container"), ("ssh", "same as shell")):
        p = sub.add_parser(name, help=h)
        p.add_argument("name", nargs="?", default=None)
        p.add_argument("command", nargs="*", help="run this instead of an interactive shell")
        p.add_argument("--cache", default=None)

    p = sub.add_parser("sync", help="VM: copy the checkout's overlay into the running VM (devvm-sync)")
    p.add_argument("name", nargs="?", default=None)
    p.add_argument("--cache", default=None)
    p = sub.add_parser("shot", help="VM: save a screenshot (PNG) of the running VM")
    p.add_argument("file")
    p.add_argument("name", nargs="?", default=None)
    p.add_argument("--cache", default=None)

    p = sub.add_parser("status", help="source, assembled filesystem and running instances")
    _source_args(p)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("list", help="instances (VMs and containers)")
    p.add_argument("--cache", default=None)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("stop", help="stop an instance (VM: ACPI power-off, then quit; container: removed)")
    p.add_argument("name", nargs="?", default=None)
    p.add_argument("--all", action="store_true")
    p.add_argument("--cache", default=None)

    p = sub.add_parser("clean", help="remove what this tool created (found by label or under the cache's vms/ directory)")
    _source_args(p)
    p.add_argument("--dry-run", action="store_true", help="list, remove nothing")
    p.add_argument("--images", action="store_true", help="also the container images made from the filesystem")
    p.add_argument("--volume", action="store_true", help="also the Docker volume holding the assembled root (labelled ones only)")
    p.add_argument("--sources", action="store_true", help="also the cached repository clones (uncommitted work in them is lost: asked first)")
    p.add_argument("--all", action="store_true", help="--images --volume (not --sources)")
    p.add_argument("--yes", action="store_true", help="do not ask")

    p = sub.add_parser("doctor", help="check the prerequisites; says what to install, installs nothing")
    p.add_argument("--cache", default=None)
    p.add_argument("--json", action="store_true")

    sub.add_parser("tui", help="full-screen text interface")
    sub.add_parser("gui", help="open the window (sunshine-devvm-gui)")
    return ap


def settings_from(a: argparse.Namespace) -> Settings:
    s = Settings(cache=Path(getattr(a, "cache", None) or core.cache_dir()).expanduser())
    for k in ("url", "branch", "path"):
        v = getattr(a, k, None)
        if v:
            setattr(s, k, v)
    if getattr(a, "repo_dir", None):
        s.repo_dir = a.repo_dir
    for k in ("fresh", "from_iso", "dry_run", "headless", "console", "keep", "privileged", "rebuild_image", "detach"):
        if getattr(a, k, False):
            setattr(s, k, True)
    for k in ("name", "memory", "cpus", "ssh_port", "firmware", "disk_size", "blank_disk", "wait", "engine", "mode"):
        if getattr(a, k, None) not in (None, ""):
            setattr(s, k, getattr(a, k))
    if getattr(a, "no_kvm", False):
        s.kvm = False
    if getattr(a, "rootfs", ""):
        s.rootfs_dir = a.rootfs
    s.publish = list(getattr(a, "publish", []) or [])
    return s


def out(line: str) -> None:
    print(line, flush=True)


def _target(s: Settings, name):
    """The instance to act on: the given name, or the only one."""
    insts = core.list_instances(s.cache)
    if name:
        for i in insts:
            if i["name"] == name:
                return i
        raise DevvmError(f"no instance named {name!r}", "see:  sunshine-devvm list")
    running = [i for i in insts if i.get("running")]
    if len(running) == 1:
        return running[0]
    if not running:
        raise DevvmError("nothing is running", "start something:  sunshine-devvm boot vm|docker")
    raise DevvmError("several instances run: " + ", ".join(i["name"] for i in running), "name one:  sunshine-devvm shell NAME")


def cmd_pull(a, s: Settings) -> int:
    res = core.pull(s, (lambda _l: None) if a.json else out)
    if a.json:
        print(json.dumps(res.asdict(), indent=2))
        return 0
    out(f"{res.status}: {res.path} at {res.head[:10]}")
    if res.status == "updated":
        out(f"{res.ncommits} new commit(s) since {res.old[:10]}:")
        for c in res.commits:
            out("  " + c)
        out(f"{len(res.files)} changed file(s):")
        for f in res.files[:40]:
            out("  " + f)
        if len(res.files) > 40:
            out(f"  ... and {len(res.files) - 40} more")
        out("rebuild the filesystem to apply it:  sunshine-devvm build")
    return 0


def cmd_build(a, s: Settings) -> int:
    if a.pull:
        core.pull(s, out)
    core.build(s, out)
    return 0


def cmd_boot(a, s: Settings) -> int:
    if not a.target:
        raise DevvmError("boot what? vm or docker", "sunshine-devvm boot vm | boot docker")
    if getattr(a, "pull", False):
        core.pull(s, out)
    if a.target == "vm":
        core.boot_vm(s, out)
    else:
        core.boot_docker(s, out)
    return 0


def cmd_shell(a, s: Settings) -> int:
    inst = _target(s, a.name)
    if not inst.get("running"):
        raise DevvmError(f"{inst['name']!r} is not running", "start it:  sunshine-devvm boot ...")
    if inst["kind"] == "vm":
        core.require("ssh")
        if not core.Paths(s.cache).key.is_file():
            raise DevvmError("no ssh key", "run:  sunshine-devvm build")
        cmd = core.ssh_base(core.Paths(s.cache), inst["ssh_port"])
        i = cmd.index("BatchMode=yes")
        del cmd[i - 1:i + 1]                           # interactive: allow prompts
        if not a.command:
            cmd.insert(1, "-t")
        return subprocess.call(cmd + a.command)
    eng = inst["engine"]
    core.require(eng)
    cmd = a.command or ["/bin/bash", "-l"]
    if len(cmd) == 1 and " " in cmd[0]:                      # one quoted string: a shell line, as over ssh
        cmd = ["/bin/sh", "-c", cmd[0]]
    return subprocess.call([eng, "exec", "-it" if sys.stdin.isatty() else "-i", inst["container"], *cmd])


def cmd_sync(a, s: Settings) -> int:
    inst = _target(s, a.name)
    if inst["kind"] != "vm":
        raise DevvmError("sync works on a VM", "the container has the assembled filesystem only")
    return subprocess.call(core.ssh_base(core.Paths(s.cache), inst["ssh_port"]) + ["devvm-sync"])


def cmd_shot(a, s: Settings) -> int:
    inst = _target(s, a.name)
    if inst["kind"] != "vm":
        raise DevvmError("screenshots work on a VM")
    f = Path(a.file).expanduser().resolve()
    core.qmp(Path(inst["dir"]) / "qmp", "screendump", {"filename": str(f), "format": "png"})
    out(f"saved {f}")
    return 0


def cmd_status(a, s: Settings) -> int:
    st = core.status(s)
    if a.json:
        print(json.dumps(st, indent=2))
        return 0
    src, asm = st["source"], st["assembled"]
    out(f"cache:      {st['cache']}")
    out(f"source:     {src['url'] if not src['local'] else 'local checkout'} {src['branch']}  ->  {src['path']}")
    out(f"            {'at ' + src.get('last', '') if src.get('present') else 'not cloned: run  sunshine-devvm pull'}")
    if asm.get("ready"):
        age = asm.get("behind")
        out(f"filesystem: assembled from {asm['commit'][:10] if asm.get('commit') else 'an earlier tools/devvm build'}"
            + (f" ({asm['mode']})" if asm.get('mode') else "")
            + (f", {age} commit(s) behind the checkout: run  sunshine-devvm build" if age else ""))
    else:
        out("filesystem: not assembled: run  sunshine-devvm build")
    out("instances:  " + ("none" if not st["instances"] else ""))
    for i in st["instances"]:
        out(f"  {i['name']:<12} {i['kind']:<7} {'running' if i['running'] else 'stopped':<8} ssh port {i.get('ssh_port')}")
    return 0


def cmd_list(a, s: Settings) -> int:
    insts = core.list_instances(s.cache)
    if a.json:
        print(json.dumps(insts, indent=2))
        return 0
    if not insts:
        out("no instances")
    for i in insts:
        extra = f"pid {i.get('pid')}" if i["kind"] == "vm" else f"{i.get('engine')} {i.get('container')} ({i.get('mode')})"
        out(f"{i['name']:<12} {i['kind']:<7} {'running' if i['running'] else 'stopped':<8} ssh {i.get('ssh_port')}  {extra}")
    return 0


def cmd_stop(a, s: Settings) -> int:
    names = [i["name"] for i in core.list_instances(s.cache)] if a.all else [_target(s, a.name)["name"]]
    for n in names:
        core.stop(s.cache, n, out)
    return 0


def cmd_clean(a, s: Settings) -> int:
    images, volume = a.images or a.all, a.volume or a.all
    plan = core.clean(Settings(**{**s.__dict__, "dry_run": True}), images=images, volume=volume, sources=a.sources, log=lambda _l: None)
    if not plan:
        out("nothing to remove")
        return 0
    if a.dry_run:
        for p in plan:
            out("would " + p)
        return 0
    if not a.yes and sys.stdin.isatty():
        for p in plan:
            out("  " + p)
        if input("remove these? [y/N] ").strip().lower() not in ("y", "yes"):
            out("nothing removed")
            return 1
    elif not a.yes and a.sources:
        raise DevvmError("--sources deletes cached clones", "add --yes to confirm")
    core.clean(s, images=images, volume=volume, sources=a.sources, log=out)
    return 0


def cmd_doctor(a, s: Settings) -> int:
    checks = core.doctor(s)
    if a.json:
        print(json.dumps([c.asdict() for c in checks], indent=2))
    else:
        for c in checks:
            mark = {True: "ok     ", False: "MISSING", None: "optional"}[c.ok]
            out(f"{mark:<8} {c.name:<24} {c.detail}" + (f"   [{c.needed_for}]" if c.needed_for and c.ok is not True else ""))
            if c.hint and c.ok is not True:
                out(f"{'':9}-> {c.hint}")
    return 0 if all(c.ok is not False for c in checks) else 1


def main(argv=None) -> int:
    ap = parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        if a.cmd == "tui":
            from . import tui
            return tui.main()
        if a.cmd == "gui":
            from . import gui
            return gui.main([])
        s = settings_from(a)
        fn = {"pull": cmd_pull, "build": cmd_build, "boot": cmd_boot, "shell": cmd_shell, "ssh": cmd_shell, "sync": cmd_sync,
              "shot": cmd_shot, "status": cmd_status, "list": cmd_list, "stop": cmd_stop, "clean": cmd_clean, "doctor": cmd_doctor}[a.cmd]
        return fn(a, s)
    except DevvmError as e:
        print(f"sunshine-devvm: {e}", file=sys.stderr)
        if e.hint:
            print(f"  {e.hint}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
