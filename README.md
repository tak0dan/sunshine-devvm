# sunshine-devvm

Pull the latest SunshineOS repository, assemble the filesystem the ISO is made from, and boot it in a QEMU VM or a Docker/Podman
container, without building an ISO. Part of the Canopus edition of Sunshine OS (the edition for people who build Sunshine OS).

One core (Python 3, standard library), three front ends:

| front end | start with |
|---|---|
| command line | `sunshine-devvm COMMAND` |
| text interface (curses) | `sunshine-devvm tui` |
| window (PyQt6) | `sunshine-devvm-gui` (also in the application menu as "Sunshine DevVM") |

All three show the progress and the log of every step. The tool never installs anything: a missing program is named, with the
command you can run yourself.

## Commands

```
sunshine-devvm pull [--url URL] [--branch B] [--path DIR] [--json]
sunshine-devvm build [--pull] [--fresh | --from-iso] [--repo-dir DIR]
sunshine-devvm boot vm [--name N] [--memory 4G] [--cpus 4] [--firmware uefi|bios] [--headless | --console]
                       [--disk-size 30G] [--blank-disk 40G|none] [--keep] [--ssh-port 2223] [--wait SEC] [--dry-run]
sunshine-devvm boot docker [--name N] [--engine auto|docker|podman] [--mode auto|systemd|shell] [--privileged]
                           [--rootfs DIR] [-d] [-p HOST:CONT] [--ssh-port 2225] [--rebuild-image] [--dry-run]
sunshine-devvm shell [NAME] [COMMAND...]     (ssh into a VM, exec into a container; alias: ssh)
sunshine-devvm sync [NAME]                   (VM: copy the checkout's overlay into the running system)
sunshine-devvm shot FILE.png [NAME]          (VM: screenshot)
sunshine-devvm status [--json]   list [--json]   stop [NAME | --all]
sunshine-devvm clean [--dry-run] [--images] [--volume] [--sources] [--all] [--yes]
sunshine-devvm doctor [--json]
```

The cache is `$SUNSHINE_DEVVM_DIR` (or `$DEVVM_DIR`), default `~/.cache/sunshine-devvm`.

## What each step does

**pull** clones the repository (default https://github.com/tak0dan/SunshineOS, branch main) into `CACHE/src/`, one clone per
URL and branch. Later pulls fetch and `git merge --ff-only`: they never rebase, reset or discard anything. Your uncommitted edits in
the clone stay (a pull that would overwrite them is refused); a clone that has diverged is reported and left alone. The result lists
the new commits and the changed files. `--path DIR` uses a checkout of yours as it is.

**build** runs the checkout's own `tools/devvm build` (overlay sync, airootfs, the package list, an initramfs for direct boot) in the
Docker builder container, with the cache as its working directory. The assembly logic lives only in the repository, so a pull
brings its changes. It needs the packages of the `[sunshine]` repository (`--repo-dir`, `$SUNSHINE_REPO`, or `CHECKOUT/repo`).
The first build downloads the whole system (several GB); later builds update it.

**boot vm** starts QEMU on the assembled system: a copy-on-write disk over the read-only image, a second blank disk for install tests,
the checkout shared into the guest, ssh forwarded to 127.0.0.1. Every run overwrites the disk (`--keep` keeps it), and one instance
per name can run at a time. Headless runs write the serial console to `CACHE/vms/NAME/serial.log`; `--console` puts it on your terminal.

**boot docker** imports the assembled root as the image `sunshine-devvm/rootfs:TAG` (without /boot and the package caches) and runs it
with systemd as PID 1 (`--mode systemd`; no `--privileged`, tmpfs on /run and /tmp, cgroup namespace of the host). `auto` falls back to
an interactive bash on the root when systemd cannot start. `--privileged` is only passed when you ask for it.

**clean** removes only what the tool made: instances it started, containers/images/volumes carrying the label
`org.sunshine-devvm=1`, and `CACHE/vms/`. It never touches the assembled filesystem or your clones unless asked (`--sources`).

## Tests

`tests/run.sh` (unit tests with stub qemu, docker and podman, a local bare git repository, a curses stub and a real pty for the text
interface, and the window under `QT_QPA_PLATFORM=offscreen`).

GPL-3.0-or-later.
