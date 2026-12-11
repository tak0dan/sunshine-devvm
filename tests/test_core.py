import os
import unittest
from pathlib import Path

from helpers import Env
from sunshine_devvm import core
from sunshine_devvm.core import DevvmError, Settings


class Pull(Env):
    def setUp(self):
        super().setUp()
        self.make_remote()
        self.s = Settings(cache=self.cache, url=str(self.origin))

    def test_clone_then_up_to_date(self):
        r = core.pull(self.s)
        self.assertEqual(r.status, "cloned")
        self.assertTrue((Path(r.path) / "a.txt").exists())
        self.assertEqual(core.pull(self.s).status, "up-to-date")

    def test_fast_forward_shows_what_changed(self):
        first = core.pull(self.s)
        self.commit("second", "b.txt")
        self.commit("third", "a.txt", "changed\n")
        r = core.pull(self.s)
        self.assertEqual((r.status, r.ncommits, r.old), ("updated", 2, first.head))
        self.assertTrue(r.commits[0].endswith("third"))
        self.assertIn("A\tb.txt", r.files)
        self.assertIn("M\ta.txt", r.files)
        st = core.read_json(core.Paths(self.cache).state, {})
        self.assertEqual(list(st["pulled"].values())[0]["last_change"]["ncommits"], 2)

    def test_local_work_is_never_discarded(self):
        r = core.pull(self.s)
        local = Path(r.path) / "scratch.txt"
        local.write_text("mine\n")                                     # untracked work
        (Path(r.path) / "a.txt").write_text("edited locally\n")        # uncommitted edit of a tracked file
        self.commit("remote", "b.txt")                                 # incoming change that does not touch a.txt
        self.assertEqual(core.pull(self.s).status, "updated")
        self.assertEqual(local.read_text(), "mine\n")
        self.assertEqual((Path(r.path) / "a.txt").read_text(), "edited locally\n")

    def test_conflicting_local_edit_refuses_and_keeps_it(self):
        r = core.pull(self.s)
        (Path(r.path) / "a.txt").write_text("edited locally\n")
        self.commit("remote", "a.txt", "remote text\n")
        with self.assertRaises(DevvmError) as cm:
            core.pull(self.s)
        self.assertIn("nothing was changed", str(cm.exception))
        self.assertEqual((Path(r.path) / "a.txt").read_text(), "edited locally\n")

    def test_diverged_is_refused(self):
        r = core.pull(self.s)
        d = Path(r.path)
        (d / "local.txt").write_text("x\n")
        self.git(d, "add", "-A")
        self.git(d, "commit", "-q", "-m", "local commit")
        self.commit("remote", "b.txt")
        with self.assertRaises(DevvmError) as cm:
            core.pull(self.s)
        self.assertIn("diverged", str(cm.exception))
        self.assertTrue((d / "local.txt").exists())
        self.assertEqual(self.git(d, "log", "-1", "--format=%s"), "local commit")

    def test_ahead_keeps_local_commits(self):
        r = core.pull(self.s)
        d = Path(r.path)
        (d / "local.txt").write_text("x\n")
        self.git(d, "add", "-A")
        self.git(d, "commit", "-q", "-m", "local commit")
        self.assertEqual(core.pull(self.s).status, "ahead")

    def test_other_branch_gets_its_own_cache(self):
        self.git(self.work, "push", "-q", "origin", "HEAD:refs/heads/dev")
        a = core.pull(self.s)
        b = core.pull(Settings(cache=self.cache, url=str(self.origin), branch="dev"))
        self.assertNotEqual(a.path, b.path)
        self.assertEqual(b.status, "cloned")

    def test_bad_url_is_friendly(self):
        with self.assertRaises(DevvmError) as cm:
            core.pull(Settings(cache=self.cache, url=str(self.tmp / "nope.git")))
        self.assertIn("could not clone", str(cm.exception))
        self.assertTrue(cm.exception.hint)

    def test_local_path_pulls_nothing(self):
        r = core.pull(Settings(cache=self.cache, path=str(self.work)))
        self.assertEqual((r.status, r.head), ("local", self.git(self.work, "rev-parse", "HEAD")))
        with self.assertRaises(DevvmError):
            core.pull(Settings(cache=self.cache, path=str(self.tmp / "missing")))

    def test_git_missing(self):
        os.environ["PATH"] = str(self.stub)
        with self.assertRaises(DevvmError) as cm:
            core.pull(self.s)
        self.assertIn("pacman -S git", cm.exception.hint)


class Options(Env):
    def test_memory(self):
        self.assertEqual([core.mem_mb(x) for x in ("2048", "2048M", "4G", "4g", "1.5G")], [2048, 2048, 4096, 4096, 1536])
        for bad in ("lots", "10", "-1G", ""):
            with self.assertRaises(DevvmError):
                core.mem_mb(bad)

    def test_names_and_sizes(self):
        core.check_name("dev-1.x")
        for bad in ("", "../x", "a b", "-x", "x" * 60):
            with self.assertRaises(DevvmError):
                core.check_name(bad)
        core.check_size("40G")
        with self.assertRaises(DevvmError):
            core.check_size("big")

    def test_vm_command_variants(self):
        P = core.Paths(self.cache)
        ovmf = ("/c.fd", "/v.fd")
        s = Settings(cache=self.cache, name="t", memory="2G", cpus=2, headless=True, ssh_port=2999)
        c = core.vm_command(s, P, None, ovmf, True)
        self.assertIn("-enable-kvm", c)
        self.assertEqual(c[c.index("-m") + 1], "2G")
        self.assertEqual(c[c.index("-smp") + 1], "2")
        self.assertEqual(c[c.index("-display") + 1], "none")
        self.assertIn("hostfwd=tcp:127.0.0.1:2999-:22", " ".join(c))
        self.assertIn("-daemonize", c)
        self.assertIn("if=pflash,format=raw,readonly=on,file=/c.fd", c)
        self.assertNotIn("console=tty0", c[c.index("-append") + 1])
        b = core.vm_command(Settings(cache=self.cache, name="t", firmware="bios", blank_disk="none"), P, None, None, False)
        self.assertFalse(any("pflash" in x for x in b))
        self.assertNotIn("-enable-kvm", b)
        self.assertEqual(sum("blank.qcow2" in x for x in b), 0)
        self.assertEqual(b[b.index("-display") + 1], "gtk")
        con = core.vm_command(Settings(cache=self.cache, name="t", console=True), P, None, ovmf, True)
        self.assertNotIn("-daemonize", con)
        self.assertEqual(con[con.index("-display") + 1], "none")

    def test_docker_command_never_privileged_by_default(self):
        s = Settings(cache=self.cache, name="t", memory="2G", cpus=2)
        c = core.docker_run_cmd(s, "docker", "img:1", "systemd")
        self.assertNotIn("--privileged", c)
        self.assertIn(f"{core.LABEL}=1", c)
        self.assertEqual(c[c.index("--name") + 1], "sunshine-devvm-t")
        self.assertIn("127.0.0.1:2225:22", c)
        self.assertEqual(c[-1], "/usr/lib/systemd/systemd")
        self.assertIn("--cgroupns=host", c)
        s.privileged = True
        self.assertIn("--privileged", core.docker_run_cmd(s, "docker", "img:1", "systemd"))
        p = core.docker_run_cmd(Settings(cache=self.cache, name="t"), "podman", "img:1", "systemd")
        self.assertIn("--systemd=always", p)
        sh = core.docker_run_cmd(Settings(cache=self.cache, name="t"), "docker", "img:1", "shell")
        self.assertEqual(sh[-3:], ["img:1", "/bin/bash", "-l"])
        self.assertIn("--rm", sh)

    def test_engine_choice(self):
        self.assertEqual(core.pick_engine("auto"), "docker")
        self.assertEqual(core.pick_engine("podman"), "podman")
        os.environ["PATH"] = str(self.tmp / "empty")
        with self.assertRaises(DevvmError) as cm:
            core.pick_engine("auto")
        self.assertIn("pacman -S", cm.exception.hint)


class Boot(Env):
    def setUp(self):
        super().setUp()
        self.assembled()
        self.port = 23100

    def s(self, name="a", **kw):
        return Settings(cache=self.cache, name=name, headless=True, ssh_port=self.port, **kw)

    def test_vm_boot_guard_and_stop(self):
        if not any(Path(p).is_file() for p in core.OVMF_CODE):
            self.skipTest("no OVMF")
        a = core.boot_vm(self.s("a"))
        self.assertTrue(core.pid_alive(a["pid"]))
        with self.assertRaises(DevvmError) as cm:                  # one VM per name
            core.boot_vm(self.s("a", ))
        self.assertIn("already running", str(cm.exception))
        self.assertIn("sunshine-devvm stop a", cm.exception.hint)
        b = core.boot_vm(Settings(cache=self.cache, name="b", headless=True, ssh_port=self.port + 1))
        self.assertEqual({i["name"] for i in core.list_instances(self.cache) if i["running"]}, {"a", "b"})
        core.stop(self.cache, "a")
        self.assertFalse(core.pid_alive(a["pid"]))
        core.stop(self.cache, "b")
        self.assertEqual(core.list_instances(self.cache), [])
        # the name is free again and the old disk is overwritten
        core.boot_vm(self.s("a"))
        creates = [c for c in self.calls() if c.startswith("qemu-img create") and "vms/a/system.qcow2" in c]
        self.assertEqual(len(creates), 2)

    def test_keep_reuses_the_disk(self):
        if not any(Path(p).is_file() for p in core.OVMF_CODE):
            self.skipTest("no OVMF")
        core.boot_vm(self.s("k", keep=True))
        core.stop(self.cache, "k")
        sysdisk = self.cache / "vms" / "k" / "system.qcow2"
        os.utime(sysdisk, (4102444800, 4102444800))               # newer than the image
        core.boot_vm(self.s("k", keep=True))
        self.assertEqual(len([c for c in self.calls() if c.startswith("qemu-img create") and "system.qcow2" in c]), 1)

    def test_port_in_use(self):
        import socket
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", self.port))
            with self.assertRaises(DevvmError) as cm:
                core.boot_vm(self.s("p", firmware="bios"))
        self.assertIn("in use", str(cm.exception))

    def test_no_assembled_filesystem(self):
        import shutil
        shutil.rmtree(self.cache / "out")
        with self.assertRaises(DevvmError) as cm:
            core.boot_vm(self.s("n"))
        self.assertIn("build", cm.exception.hint)

    def test_missing_qemu_and_docker(self):
        for tool in ("qemu-system-x86_64", "docker", "podman"):
            (self.stub / tool).unlink()
        os.environ["PATH"] = str(self.stub)
        with self.assertRaises(DevvmError) as cm:
            core.boot_vm(self.s("m", firmware="bios"))
        self.assertIn("qemu", cm.exception.hint)
        with self.assertRaises(DevvmError) as cm:
            core.boot_docker(self.s("m"))
        self.assertIn("docker", cm.exception.hint.lower())

    def test_missing_ovmf_hint(self):
        orig = core.OVMF_CODE
        core.OVMF_CODE = ["/nonexistent/OVMF_CODE.fd"]
        self.addCleanup(setattr, core, "OVMF_CODE", orig)
        with self.assertRaises(DevvmError) as cm:
            core.boot_vm(self.s("o"))
        self.assertIn("edk2-ovmf", cm.exception.hint)

    def test_docker_boot_imports_runs_and_labels(self):
        rootfs = self.tmp / "rootfs"
        (rootfs / "usr").mkdir(parents=True)
        # systemd answers "running" through the stub's `exec` (exit 0, empty output): make it explicit
        self.script("docker", (self.stub / "docker").read_text().replace('"container inspect") exit 1;;',
                    '"container inspect") exit 1;;\n  "exec "*) echo running; exit 0;;'))
        inst = core.boot_docker(self.s("c", rootfs_dir=str(rootfs)))
        self.assertEqual((inst["kind"], inst["mode"]), ("docker", "systemd"))
        calls = "\n".join(self.calls())
        self.assertIn(f"docker import --change LABEL {core.LABEL}=1", calls)
        run = [c for c in self.calls() if c.startswith("docker run --name")][0]
        self.assertIn(f"--label {core.LABEL}=1", run)
        self.assertNotIn("--privileged", run)
        self.assertEqual(core.list_instances(self.cache)[0]["container"], "sunshine-devvm-c")
        with self.assertRaises(DevvmError):                        # same name: guarded (the stub reports it running)
            core.boot_docker(self.s("c", rootfs_dir=str(rootfs)))

    def test_docker_dry_run_runs_nothing(self):
        rootfs = self.tmp / "rootfs"
        (rootfs / "usr").mkdir(parents=True)
        r = core.boot_docker(self.s("d", rootfs_dir=str(rootfs), dry_run=True, privileged=True))
        self.assertIn("--privileged", r["command"])
        self.assertFalse([c for c in self.calls() if c.startswith("docker run") or c.startswith("docker import")])


class Clean(Env):
    def test_only_labelled_things_are_removed(self):
        self.assembled()
        (self.stub / "containers").write_text("c1\nc2\n")
        (self.stub / "images").write_text("i1\n")
        (self.stub / "volumes").write_text("v1\n")
        vmd = self.cache / "vms" / "x"
        vmd.mkdir(parents=True)
        (vmd / "system.qcow2").write_text("d")
        src = self.cache / "src" / "clone"
        src.mkdir(parents=True)
        s = Settings(cache=self.cache)
        plan = core.clean(Settings(cache=self.cache, dry_run=True), images=True, volume=True)
        self.assertTrue(vmd.exists())                              # dry run removed nothing
        self.assertFalse([c for c in self.calls() if " rm" in c])
        self.assertTrue(any("container c1" in p for p in plan))
        core.clean(s, images=True, volume=True)
        calls = self.calls()
        for needle in ("ps -aq --filter label=org.sunshine-devvm=1", "images -q --filter label=org.sunshine-devvm=1",
                       "volume ls -q --filter label=org.sunshine-devvm=1", "docker rm -f c1", "docker rm -f c2", "docker rmi -f i1", "docker volume rm v1"):
            self.assertIn(needle, "\n".join(calls))
        self.assertFalse(vmd.exists())
        self.assertTrue(src.exists())                              # clones are kept unless --sources
        self.assertTrue((self.cache / "out" / "root.ext4").exists())   # the assembled filesystem is never part of clean
        core.clean(s, sources=True)
        self.assertFalse(src.exists())

    def test_default_clean_keeps_images_and_volume(self):
        (self.stub / "images").write_text("i1\n")
        (self.stub / "volumes").write_text("v1\n")
        core.clean(Settings(cache=self.cache))
        self.assertFalse([c for c in self.calls() if "rmi" in c or "volume rm" in c])


class Doctor(Env):
    def test_missing_tools_come_with_hints_and_nothing_is_installed(self):
        for t in ("docker", "podman", "qemu-system-x86_64", "qemu-img"):
            (self.stub / t).unlink()
        os.environ["PATH"] = str(self.stub) + ":" + str(Path("/usr/bin"))
        checks = {c.name: c for c in core.doctor(Settings(cache=self.cache))}
        for n in ("qemu-system-x86_64", "qemu-img"):
            self.assertIs(checks[n].ok, None if checks[n].ok is None else (checks[n].ok if which_present(n) else False))
        if not which_present("docker"):
            self.assertFalse(checks["docker"].ok)
            self.assertIn("pacman -S docker", checks["docker"].hint)


def which_present(n):
    import shutil
    return bool(shutil.which(n, path="/usr/bin:/usr/local/bin"))


class Build(Env):
    def setUp(self):
        super().setUp()
        self.make_remote()
        self.repo = self.tmp / "pkgrepo"
        self.repo.mkdir()
        (self.repo / "x-1-1-any.pkg.tar.zst").write_text("p")
        self.ssh = self.stub / "ssh-keygen"
        self.script("ssh-keygen", "#!/bin/bash\nexit 0\n")

    def test_build_calls_the_checkouts_devvm(self):
        s = Settings(cache=self.cache, path=str(self.work), repo_dir=str(self.repo), fresh=True)
        lines = []
        info = core.build(s, lines.append)
        self.assertTrue(any("devvm-stub build --fresh" in l for l in lines))
        self.assertTrue(any(f"DEVVM_DIR={self.cache}" in l and "VOL=sunshine-devvm-root" in l for l in lines))
        self.assertEqual(info["mode"], "fresh")
        self.assertEqual(core.read_json(core.Paths(self.cache).state, {})["assembled"]["commit"], self.git(self.work, "rev-parse", "HEAD"))

    def test_build_needs_packages_and_docker(self):
        with self.assertRaises(DevvmError) as cm:
            core.build(Settings(cache=self.cache, path=str(self.work)))
        self.assertIn("package repository", str(cm.exception))
        (self.stub / "docker").unlink()
        (self.stub / "bash").symlink_to("/usr/bin/bash")
        os.environ["PATH"] = str(self.stub)
        with self.assertRaises(DevvmError) as cm:
            core.build(Settings(cache=self.cache, path=str(self.work), repo_dir=str(self.repo)))
        self.assertIn("docker", cm.exception.hint.lower())

    def test_build_without_pull(self):
        with self.assertRaises(DevvmError) as cm:
            core.build(Settings(cache=self.cache, url=str(self.origin)))
        self.assertIn("pull", cm.exception.hint)


if __name__ == "__main__":
    unittest.main()
