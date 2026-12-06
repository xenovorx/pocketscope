"""Phase 9c: --user Flatpak manager, Flathub search, folder grants, Steam shortcut."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "py_modules"))
sys.path.insert(0, str(ROOT / "tests"))

from pocketscope import flatpaks as fp  # noqa: E402
from pocketscope import steam_games as sg  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileError, FileManager, FileRoot  # noqa: E402
from pocketscope.jobs import JobManager  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from test_steam_games import FakeProc, FakeSteam  # noqa: E402

# A stand-in ``flatpak``: state in a JSON file, every call logged with the
# bits of its environment the manager is supposed to set.
FAKE_FLATPAK = textwrap.dedent(
    r'''
    import json, os, sys, time
    state_path = os.environ["FAKE_FLATPAK_STATE"]
    st = json.load(open(state_path))
    argv = sys.argv[1:]
    with open(st["calls"], "a") as fh:
        fh.write(json.dumps({
            "argv": argv,
            "lc_all": os.environ.get("LC_ALL"),
            "ld": os.environ.get("LD_LIBRARY_PATH"),
            "stdin": os.path.realpath("/proc/self/fd/0"),
            "pid": os.getpid(),
        }) + "\n")

    def save():
        json.dump(st, open(state_path, "w"))

    def opt(name):
        for a in argv:
            if a.startswith(name + "="):
                return a.split("=", 1)[1]
        return None

    def scope():
        return "system" if "--system" in argv else "user"

    def positional():
        return [a for a in argv[1:] if not a.startswith("-")]

    def progress(verb):
        n = 2
        for i in (1, 2):
            for pct in range(0, 101, 5):
                print(f"{verb} {i}/{n}… ████ {pct:3d}%  1.0 MB/s", flush=True)

    cmd = argv[0]
    sc = st[scope()]
    if cmd == "remotes":
        for r in sc["remotes"]:
            print(f"{r}\thttps://dl.flathub.org/repo/")
    elif cmd == "list":
        key = "runtimes" if "--runtime" in argv else "apps"
        for a in sc[key]:
            print("\t".join([a, a.split(".")[-1], "1.0", "stable", "flathub", "10.0 MB"]))
    elif cmd == "ps":
        for a in st["ps"]:
            print(a)
    elif cmd == "remote-ls":
        for a in st["updates"][scope()]:
            print(f"{a}\t2.0\tstable\t216.1 MB")
    elif cmd == "remote-add":
        if "flathub" not in sc["remotes"]:
            sc["remotes"].append("flathub")
        save()
    elif cmd == "install":
        if st.get("hang"):
            print("Installing…", flush=True)
            time.sleep(30)
            sys.exit(0)
        if st.get("fail"):
            print("Installing 1/1… 0%", flush=True)
            print("error: No remote refs found for ‘x’", file=sys.stderr, flush=True)
            sys.exit(1)
        progress("Installing")
        if "--bundle" in argv:
            new = open(argv[argv.index("--bundle") + 1]).read().strip()
        elif "--from" in argv:
            ref = open(argv[argv.index("--from") + 1]).read()
            new = [l.split("=", 1)[1].strip() for l in ref.splitlines() if l.startswith("Name=")][0]
        else:
            new = positional()[-1]
        key = "runtimes" if ".GL." in new else "apps"
        sc[key].append(new)
        save()
        print("Installation complete.")
    elif cmd == "update":
        progress("Updating")
        print("Updates complete.")
    elif cmd == "uninstall":
        app = positional()[-1]
        sc["apps"].remove(app)
        save()
        print("Uninstall complete.")
    elif cmd == "override":
        app = positional()[-1]
        path = os.path.join(os.environ["FLATPAK_USER_DIR"], "overrides", app)
        fs = opt("--filesystem")
        if "--show" in argv:
            if os.path.exists(path):
                sys.stdout.write(open(path).read())
        elif fs:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            text = open(path).read() if os.path.exists(path) else ""
            if "filesystems=" in text:
                text = text.replace("filesystems=", "filesystems=" + fs + ";", 1)
            else:
                text += "[Context]\nfilesystems=" + fs + ";\n"
            open(path, "w").write(text)
    elif cmd == "info":
        print("[Context]\nshared=network;ipc;\nfilesystems=xdg-download;\n")
    else:
        print(f"error: unknown command {cmd}", file=sys.stderr)
        sys.exit(1)
    '''
)


class FakeFlatpak:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.exe = base / "bin" / "flatpak"
        self.exe.parent.mkdir(parents=True)
        self.exe.write_text(f"#!{sys.executable}\n" + FAKE_FLATPAK)
        self.exe.chmod(0o755)
        self.state_path = base / "flatpak-state.json"
        self.calls_path = base / "flatpak-calls.jsonl"
        self.user_dir = base / "flatpak-user"
        self.state: dict[str, Any] = {
            "calls": str(self.calls_path),
            "user": {"remotes": ["flathub"], "apps": ["com.microsoft.Edge"], "runtimes": []},
            "system": {
                "remotes": ["flathub"],
                "apps": ["info.cemu.Cemu", "it.mijorus.gearlever"],
                "runtimes": ["org.freedesktop.Platform", "org.freedesktop.Platform.GL.nvidia-620-73-04"],
            },
            "ps": [],
            "updates": {"user": ["com.microsoft.Edge"], "system": ["info.cemu.Cemu"]},
        }
        self.save()

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state))

    def load(self) -> dict[str, Any]:
        self.state = json.loads(self.state_path.read_text())
        return self.state

    def set(self, **kw: Any) -> None:
        self.load()
        self.state.update(kw)
        self.save()

    def calls(self) -> list[dict[str, Any]]:
        if not self.calls_path.exists():
            return []
        return [json.loads(l) for l in self.calls_path.read_text().splitlines() if l]

    def cli(self) -> fp.FlatpakCli:
        env = dict(os.environ)
        env.update(
            FAKE_FLATPAK_STATE=str(self.state_path),
            FLATPAK_USER_DIR=str(self.user_dir),
            LD_LIBRARY_PATH="/tmp/_MEIabc123:/opt/lib",
            LANG="de_DE.UTF-8",
        )
        return fp.FlatpakCli(exe=str(self.exe), env=env)


WRITE_CMDS = {"install", "update", "uninstall", "remote-add"}


class FlatpakBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        (self.home / "Downloads").mkdir(parents=True)
        self.drive = self.base / "drive"
        (self.drive / "Games" / "ROMs").mkdir(parents=True)
        self.fm = FileManager(
            roots=[
                FileRoot(id="home", label="Home", path=self.home),
                FileRoot(id="drive", label="Drive", path=self.drive),
            ],
            min_free_bytes=0,
        )
        self.jobs = JobManager(self.base / "state")
        self.fake = FakeFlatpak(self.base)
        self.nvidia = self.base / "nvidia-version"
        self.nvidia.write_text("620.73.04\n")
        self.mgr = fp.FlatpakManager(
            self.fm,
            self.jobs,
            cli=self.fake.cli(),
            home=self.home,
            nvidia_version_file=str(self.nvidia),
        )

    async def asyncTearDown(self) -> None:
        await self.jobs.shutdown(timeout=1.0)
        self._tmp.cleanup()

    async def run_job(self, job: dict[str, Any]) -> dict[str, Any]:
        await asyncio.wait_for(self.jobs.wait(job["id"]), timeout=15)
        return self.jobs.get(job["id"]) or {}


class TestPureHelpers(unittest.TestCase):
    def test_app_id_checks(self) -> None:
        for good in ("org.mozilla.firefox", "io.github.hedge_dev.unleashedrecomp", "com.valvesoftware.Steam", "org.foo.Bar-baz"):
            self.assertEqual(fp.check_app_id(good), good)
        for bad in ("../x", "--foo", "host", "org.foo", "-org.foo.bar", "org.foo.bar/../x", "org foo.bar.baz", "", "org.foo.bar;rm", "~/x.y.z", "a" * 300 + ".b.c"):
            with self.assertRaises(FileError, msg=bad):
                fp.check_app_id(bad)
        self.assertEqual(fp.app_id_from_input("https://flathub.org/apps/io.mgba.mGBA"), "io.mgba.mGBA")
        self.assertEqual(fp.app_id_from_input("https://flathub.org/en/apps/details/org.ppsspp.PPSSPP/"), "org.ppsspp.PPSSPP")
        with self.assertRaises(FileError):
            fp.app_id_from_input("https://flathub.org/apps/--foo")

    def test_nvidia_dots_to_hyphens(self) -> None:
        self.assertEqual(fp.gl_runtime_name("570.124.04"), "org.freedesktop.Platform.GL.nvidia-570-124-04")
        self.assertEqual(fp.gl_runtime_name("620.73.04\n"), "org.freedesktop.Platform.GL.nvidia-620-73-04")
        for bad in ("", "abc", "570", "570.1;x"):
            self.assertIsNone(fp.gl_runtime_name(bad))

    def test_progress_parse(self) -> None:
        self.assertEqual(fp.parse_progress("Installing 1/2… ██ 45%  1.2 MB/s"), (1, 2, 45))
        self.assertEqual(fp.parse_progress("Updating… 100%"), (1, 1, 100))
        self.assertEqual(fp.parse_progress("Installing 2/3... 10%"), (2, 3, 10))
        self.assertIsNone(fp.parse_progress("Info: org.x.y was skipped"))
        self.assertEqual(fp.overall_percent(2, 2, 50), 75)
        self.assertEqual(fp.overall_percent(1, 1, 100), 99)
        self.assertEqual(fp.parse_size("216.1 MB"), 216_100_000)

    def test_clean_env(self) -> None:
        env = fp.clean_env({"LD_LIBRARY_PATH": "/tmp/_MEI1/lib", "LC_MESSAGES": "de_DE", "HOME": "/h"}, uid=1)
        self.assertNotIn("LD_LIBRARY_PATH", env)
        self.assertNotIn("LC_MESSAGES", env)
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        env = fp.clean_env({"LD_LIBRARY_PATH": "/tmp/_MEI1", "LD_LIBRARY_PATH_ORIG": "/usr/local/lib", "HOME": "/h"}, uid=1)
        self.assertEqual(env["LD_LIBRARY_PATH"], "/usr/local/lib")

    def test_keyfile_list_and_entries(self) -> None:
        self.assertEqual(fp.split_keyfile_list("a;b\\;c;!d:ro;"), ["a", "b\\;c", "!d:ro"])
        e = fp.parse_filesystem_entry("!~/Games:ro")
        self.assertEqual((e["path"], e["mode"], e["negated"]), ("~/Games", "ro", True))


class TestStatusAndCli(FlatpakBase):
    async def test_user_vs_system_and_nvidia_ok(self) -> None:
        self.fake.set(ps=["info.cemu.Cemu"])
        st = await self.mgr.status()
        self.assertTrue(st["available"])
        self.assertEqual([a["app_id"] for a in st["apps"]], ["com.microsoft.Edge"])
        self.assertFalse(st["apps"][0]["read_only"])
        sys_apps = {a["app_id"]: a for a in st["system_apps"]}
        self.assertTrue(sys_apps["info.cemu.Cemu"]["read_only"])
        self.assertTrue(sys_apps["info.cemu.Cemu"]["running"])
        self.assertIn("Desktop Mode", sys_apps["info.cemu.Cemu"]["note"])
        # The matching GL runtime is in the system installation: no warning.
        self.assertTrue(st["nvidia"]["ok"])
        self.assertEqual(st["nvidia"]["found_in"], "system")
        self.assertIsNone(st["nvidia"]["warning"])
        self.assertTrue(st["flathub_user"])
        self.assertEqual(st["errors"], [])

    async def test_nvidia_mismatch_warns(self) -> None:
        self.nvidia.write_text("625.10.02\n")
        st = await self.mgr.status()
        nv = st["nvidia"]
        self.assertFalse(nv["ok"])
        self.assertEqual(nv["runtime"], "org.freedesktop.Platform.GL.nvidia-625-10-02")
        self.assertIn("625.10.02", nv["warning"])
        self.assertTrue(nv["can_fix"])
        job = await self.mgr.fix_gl()
        done = await self.run_job(job)
        self.assertEqual(done["status"], "done", done.get("error"))
        self.assertIn("org.freedesktop.Platform.GL.nvidia-625-10-02", self.fake.load()["user"]["runtimes"])
        self.assertTrue((await self.mgr.status())["nvidia"]["ok"])
        # Never --unused, never a bare "update all" for this.
        argv = [c["argv"] for c in self.fake.calls() if c["argv"][0] == "install"][-1]
        self.assertNotIn("--unused", argv)

    async def test_no_nvidia_no_check(self) -> None:
        self.nvidia.unlink()
        self.assertIsNone((await self.mgr.status())["nvidia"])

    async def test_updates_listed(self) -> None:
        up = await self.mgr.check_updates()
        self.assertEqual(up["user"][0]["app_id"], "com.microsoft.Edge")
        self.assertEqual(up["user"][0]["download_size"], 216_100_000)
        self.assertEqual(up["system"][0]["app_id"], "info.cemu.Cemu")

    async def test_cli_flags_on_every_write(self) -> None:
        self.fake.set(user={"remotes": [], "apps": ["com.microsoft.Edge"], "runtimes": []})
        await self.mgr.enable_flathub()
        await self.run_job(await self.mgr.install("io.mgba.mGBA"))
        await self.run_job(await self.mgr.update("io.mgba.mGBA"))
        await self.run_job(await self.mgr.update())
        await self.run_job(await self.mgr.uninstall("io.mgba.mGBA"))
        calls = self.fake.calls()
        writes = [c for c in calls if c["argv"][0] in WRITE_CMDS]
        self.assertEqual([c["argv"][0] for c in writes], ["remote-add", "install", "update", "update", "uninstall"])
        for c in calls:
            self.assertEqual(c["lc_all"], "C.UTF-8")
            self.assertEqual(c["stdin"], "/dev/null")
            self.assertEqual(c["ld"], "/opt/lib")  # Decky's _MEI path dropped
        for c in writes:
            self.assertIn("--user", c["argv"])
            self.assertNotIn("--system", c["argv"])
            if c["argv"][0] != "remote-add":
                self.assertIn("--noninteractive", c["argv"])
                self.assertIn("-y", c["argv"])
        self.assertEqual(writes[0]["argv"][-1], fp.FLATHUB_REPO)
        # No write command ever touches the system installation.
        self.assertFalse([c for c in calls if "--system" in c["argv"] and c["argv"][0] not in {"list", "remotes", "remote-ls"}])


class TestJobs(FlatpakBase):
    async def test_install_from_flathub(self) -> None:
        pcts: list[int] = []

        async def listen(job: dict[str, Any]) -> None:
            pcts.append(job["percent"])

        self.jobs.add_listener(listen)
        job = await self.mgr.install("https://flathub.org/apps/io.mgba.mGBA")
        self.assertEqual(job["kind"], "flatpak_install")
        done = await self.run_job(job)
        self.assertEqual(done["status"], "done", done.get("error"))
        self.assertEqual(done["meta"]["app_id"], "io.mgba.mGBA")
        self.assertEqual(done["meta"]["installed"], ["io.mgba.mGBA"])
        self.assertEqual(done["meta"]["source"], "flathub")
        log = "\n".join(self.jobs.read_log(job["id"]) or [])
        self.assertIn("Installation complete.", log)
        self.assertIn("Installing 2/2", log)  # progress lines parsed (and thinned) from the CLI
        self.assertLess(sum("Installing" in l for l in log.splitlines()), 12)  # 42 ticks printed
        self.assertTrue(pcts)
        argv = [c["argv"] for c in self.fake.calls() if c["argv"][0] == "install"][0]
        self.assertEqual(argv[-2:], ["flathub", "io.mgba.mGBA"])

    async def test_install_needs_user_flathub(self) -> None:
        self.fake.set(user={"remotes": [], "apps": [], "runtimes": []})
        with self.assertRaises(FileError) as cm:
            await self.mgr.install("io.mgba.mGBA")
        self.assertEqual(cm.exception.status, 409)
        self.assertTrue(cm.exception.payload().get("need_flathub"))
        self.assertFalse(await self.mgr.status() and self.fake.load()["user"]["remotes"])

    async def test_already_installed_refused(self) -> None:
        with self.assertRaises(FileError) as cm:
            await self.mgr.install("com.microsoft.Edge")
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(FileError) as cm:
            await self.mgr.install("info.cemu.Cemu")
        self.assertEqual(cm.exception.payload().get("installed"), "system")

    async def test_error_message_from_flatpak(self) -> None:
        self.fake.set(fail=True)
        done = await self.run_job(await self.mgr.install("io.mgba.mGBA"))
        self.assertEqual(done["status"], "error")
        self.assertIn("No remote refs found", done["error"])

    async def test_one_write_job_at_a_time_and_cancel(self) -> None:
        self.fake.set(hang=True)
        job = await self.mgr.install("io.mgba.mGBA")
        pid = 0
        for _ in range(200):
            pid = int((self.jobs.raw(job["id"]) or {}).get("_pid") or 0)
            if pid:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(pid, "attach_process was not called")
        self.assertEqual((self.jobs.raw(job["id"]) or {}).get("_proc"), "flatpak")
        for call in (self.mgr.install("org.ppsspp.PPSSPP"), self.mgr.update(), self.mgr.uninstall("com.microsoft.Edge"), self.mgr.enable_flathub()):
            with self.assertRaises(FileError) as cm:
                await call
            self.assertEqual(cm.exception.status, 409)
            self.assertEqual(cm.exception.message, fp.BUSY_MESSAGE)
        self.assertTrue(self.jobs.cancel(job["id"]))
        done = await self.run_job(job)
        self.assertEqual(done["status"], "cancelled")
        await asyncio.sleep(0.1)
        self.assertFalse(Path(f"/proc/{pid}").exists() and b"flatpak" in Path(f"/proc/{pid}/cmdline").read_bytes())

    async def test_shutdown_now_kills_running_flatpak(self) -> None:
        self.fake.set(hang=True)
        job = await self.mgr.install("io.mgba.mGBA")
        for _ in range(200):
            if (self.jobs.raw(job["id"]) or {}).get("_pid"):
                break
            await asyncio.sleep(0.02)
        pid = int(self.jobs.raw(job["id"])["_pid"])
        self.jobs.shutdown_now()
        self.assertEqual(self.jobs.get(job["id"])["status"], "interrupted")
        for _ in range(100):
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if not Path(f"/proc/{pid}").exists() or "Z" in Path(f"/proc/{pid}/stat").read_text().split()[2]:
                break
            await asyncio.sleep(0.02)
        alive = Path(f"/proc/{pid}").exists() and "Z" not in Path(f"/proc/{pid}/stat").read_text().split()[2]
        self.assertFalse(alive)

    async def test_system_app_is_read_only(self) -> None:
        for call in (self.mgr.update("info.cemu.Cemu"), self.mgr.uninstall("info.cemu.Cemu")):
            with self.assertRaises(FileError) as cm:
                await call
            self.assertEqual(cm.exception.status, 409)
            self.assertIn("Desktop Mode", cm.exception.message)
        self.assertFalse([c for c in self.fake.calls() if c["argv"][0] in WRITE_CMDS])

    async def test_uninstall_refused_while_running(self) -> None:
        self.fake.set(ps=["com.microsoft.Edge"])
        with self.assertRaises(FileError) as cm:
            await self.mgr.uninstall("com.microsoft.Edge")
        self.assertEqual(cm.exception.status, 409)
        self.assertTrue(cm.exception.payload().get("running"))
        self.assertIn("com.microsoft.Edge", self.fake.load()["user"]["apps"])

    async def test_uninstall_keeps_data_by_default(self) -> None:
        data = self.home / ".var/app/com.microsoft.Edge"
        (data / "config").mkdir(parents=True)
        (data / "config/prefs").write_bytes(b"x" * 5000)
        pre = await self.mgr.uninstall("com.microsoft.Edge", dry_run=True)
        self.assertGreaterEqual(pre["data_bytes"], 5000)
        self.assertEqual(pre["data_dir"], {"root": "home", "path": ".var/app/com.microsoft.Edge"})
        self.assertEqual(pre["installed"], "user")
        self.assertFalse([c for c in self.fake.calls() if c["argv"][0] == "uninstall"])
        done = await self.run_job(await self.mgr.uninstall("com.microsoft.Edge"))
        self.assertEqual(done["status"], "done", done.get("error"))
        self.assertTrue((data / "config/prefs").exists())
        argv = [c["argv"] for c in self.fake.calls() if c["argv"][0] == "uninstall"][0]
        self.assertNotIn("--delete-data", argv)

    async def test_uninstall_with_data_goes_to_trash(self) -> None:
        data = self.home / ".var/app/com.microsoft.Edge"
        data.mkdir(parents=True)
        (data / "f").write_text("x")
        done = await self.run_job(await self.mgr.uninstall("com.microsoft.Edge", delete_data=True))
        self.assertEqual(done["status"], "done", done.get("error"))
        self.assertFalse(data.exists())
        self.assertTrue(done["meta"]["data_trash_id"])
        trashed = list((self.home / ".local/share/Trash/files").iterdir())
        self.assertEqual([p.name for p in trashed], ["com.microsoft.Edge"])

    async def test_data_shared_with_system_install_is_kept(self) -> None:
        self.fake.set(user={"remotes": ["flathub"], "apps": ["info.cemu.Cemu"], "runtimes": []})
        (self.home / ".var/app/info.cemu.Cemu").mkdir(parents=True)
        with self.assertRaises(FileError) as cm:
            await self.mgr.uninstall("info.cemu.Cemu", delete_data=True)
        self.assertEqual(cm.exception.status, 409)

    async def test_local_flatpakref_and_bundle(self) -> None:
        ref = self.home / "Downloads/mgba.flatpakref"
        ref.write_text("[Flatpak Ref]\nName=io.mgba.mGBA\nBranch=stable\nUrl=https://dl.flathub.org/repo/\n")
        done = await self.run_job(await self.mgr.install(root="home", rel="Downloads/mgba.flatpakref"))
        self.assertEqual(done["status"], "done", done.get("error"))
        self.assertEqual((done["meta"]["app_id"], done["meta"]["source"]), ("io.mgba.mGBA", "flatpakref"))
        self.assertEqual((done["root"], done["path"]), ("home", "Downloads/mgba.flatpakref"))
        bundle = self.home / "Downloads/thing.flatpak"
        bundle.write_text("org.example.Thing\n")
        done = await self.run_job(await self.mgr.install(root="home", rel="Downloads/thing.flatpak"))
        self.assertEqual(done["meta"]["app_id"], "org.example.Thing")  # found by diffing the list
        argv = [c["argv"] for c in self.fake.calls() if c["argv"][0] == "install"]
        self.assertIn("--from", argv[0])
        self.assertIn("--bundle", argv[1])
        bad = self.home / "Downloads/bad.flatpakref"
        bad.write_text("[Flatpak Ref]\nName=--help\n")
        with self.assertRaises(FileError):
            await self.mgr.install(root="home", rel="Downloads/bad.flatpakref")
        (self.home / "Downloads/x.zip").write_text("z")
        with self.assertRaises(FileError):
            await self.mgr.install(root="home", rel="Downloads/x.zip")
        with self.assertRaises(FileError):
            await self.mgr.install(root="home", rel="../etc/passwd.flatpak")

    async def test_free_space_checked(self) -> None:
        self.fm.min_free_bytes = 1 << 62
        with self.assertRaises(FileError) as cm:
            await self.mgr.install("io.mgba.mGBA")
        self.assertEqual(cm.exception.status, 507)
        self.assertFalse([c for c in self.fake.calls() if c["argv"][0] == "install"])


class TestOverrides(FlatpakBase):
    async def test_grant_only_from_resolved_root_and_revoke(self) -> None:
        res = await self.mgr.grant("info.cemu.Cemu", "drive", "Games/ROMs")  # system app: user override is fine
        real = os.path.realpath(self.drive / "Games/ROMs")
        self.assertEqual([g["entry"] for g in res["grants"]], [real])
        self.assertEqual(res["grants"][0]["loc"], {"root": "drive", "path": "Games/ROMs"})
        self.assertEqual(res["app_filesystems"], ["xdg-download"])
        res = await self.mgr.grant("info.cemu.Cemu", "home", "Downloads", read_only=True)
        entries = [g["entry"] for g in res["grants"]]
        self.assertIn(os.path.realpath(self.home / "Downloads") + ":ro", entries)
        argv = [c["argv"] for c in self.fake.calls() if c["argv"][0] == "override" and "--show" not in c["argv"]]
        self.assertEqual(argv[0], ["override", "--user", f"--filesystem={real}", "info.cemu.Cemu"])
        # Other keys in the override file survive a revoke.
        f = self.fake.user_dir / "overrides/info.cemu.Cemu"
        f.write_text(f.read_text() + "[Environment]\nGDK_BACKEND=x11\n")
        res = await self.mgr.revoke("info.cemu.Cemu", real)
        self.assertEqual([g["entry"] for g in res["grants"]], [os.path.realpath(self.home / "Downloads") + ":ro"])
        self.assertIn("GDK_BACKEND=x11", f.read_text())
        res = await self.mgr.revoke("info.cemu.Cemu", os.path.realpath(self.home / "Downloads") + ":ro")
        self.assertEqual(res["grants"], [])
        self.assertNotIn("filesystems=", f.read_text())
        # Top folder of a separate drive is allowed even when rel is empty.
        res = await self.mgr.grant("info.cemu.Cemu", "drive", "")
        drive_real = os.path.realpath(self.drive)
        self.assertEqual([g["entry"] for g in res["grants"]], [drive_real])
        self.assertEqual(res["grants"][0]["loc"], {"root": "drive", "path": ""})
        await self.mgr.revoke("info.cemu.Cemu", drive_real)
        with self.assertRaises(FileError) as cm:
            await self.mgr.revoke("info.cemu.Cemu", "/nope")
        self.assertEqual(cm.exception.status, 404)

    async def test_grant_refusals(self) -> None:
        cases = [
            ("drive", "../home"),  # traversal
            ("home", ""),  # home itself
            ("nope", "x"),  # unknown root
        ]
        for root, rel in cases:
            with self.assertRaises(FileError, msg=(root, rel)):
                await self.mgr.grant("info.cemu.Cemu", root, rel)
        (self.drive / "file.bin").write_text("x")
        with self.assertRaises(FileError):
            await self.mgr.grant("info.cemu.Cemu", "drive", "file.bin")
        (self.drive / "a;b").mkdir()
        with self.assertRaises(FileError):
            await self.mgr.grant("info.cemu.Cemu", "drive", "a;b")
        os.symlink("/", self.drive / "escape")
        with self.assertRaises(FileError):
            await self.mgr.grant("info.cemu.Cemu", "drive", "escape")
        with self.assertRaises(FileError):
            await self.mgr.grant("host", "drive", "Games")
        with self.assertRaises(FileError) as cm:
            await self.mgr.grant("org.not.Installed", "drive", "Games")
        self.assertEqual(cm.exception.status, 404)
        self.assertFalse([c for c in self.fake.calls() if c["argv"][0] == "override" and "--show" not in c["argv"]])


class TestShortcut(FlatpakBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.steam_fake = FakeSteam(FakeProc(self.base / "proc"), self.base)
        self.games = sg.SteamGames(self.fm, self.jobs, steam_root=self.base, home=self.home, proc_dir=str(self.base / "proc"))
        self.games._js = self.steam_fake.js  # type: ignore[method-assign]
        self.mgr.steam = self.games

    async def test_flatpak_shortcut_args(self) -> None:
        res = await self.mgr.add_to_steam("info.cemu.Cemu")
        name, args = self.steam_fake.calls[-1]
        self.assertEqual(name, "_JS_ADD")
        self.assertEqual(args["exe"], os.path.realpath(self.fake.exe))
        self.assertEqual(args["launch_options"], "run info.cemu.Cemu")
        self.assertEqual((args["compat_tool"], args["default_tool"]), ("", False))  # never Proton
        self.assertEqual(args["name"], "Cemu")
        self.assertEqual(res["kind"], "linux")
        self.assertEqual(res["app_id"], "info.cemu.Cemu")
        await self.mgr.add_to_steam("com.microsoft.Edge", name="Edge", clear_ld_preload=True)
        self.assertEqual(self.steam_fake.calls[-1][1]["launch_options"], 'LD_PRELOAD="" %command% run com.microsoft.Edge')

    async def test_guards(self) -> None:
        with self.assertRaises(FileError):
            await self.games.add_command_shortcut("X", str(self.fake.exe), "%command% run x.y.z")
        with self.assertRaises(FileError):
            await self.games.add_command_shortcut("X", "relative/flatpak", "run x.y.z")
        with self.assertRaises(FileError):
            await self.games.add_command_shortcut("X", str(self.fake.exe), "run x\nrm -rf")
        with self.assertRaises(FileError):
            await self.mgr.add_to_steam("--command=sh")
        with self.assertRaises(FileError) as cm:
            await self.mgr.add_to_steam("org.not.Installed")
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(self.steam_fake.calls, [])


class FakeFlathub:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []

    def app(self) -> web.Application:
        app = web.Application()

        async def search(request: web.Request) -> web.StreamResponse:
            if request.method != "POST":
                return web.Response(status=405)
            body = await request.json()
            self.requests.append(("POST", request.path, body))
            return web.json_response({
                "hits": [
                    {"app_id": "io.mgba.mGBA", "name": "mGBA", "summary": "GBA", "icon": "https://dl.flathub.org/i.png", "arches": ["x86_64", "aarch64"], "installs_last_month": 6072, "verification_verified": False, "developer_name": "endrift", "main_categories": "game"},
                    {"app_id": "info.cemu.Cemu", "name": "Cemu", "icon": "http://insecure/i.png"},
                    {"app_id": "--evil", "name": "Evil"},
                    {"app_id": "org.arm.Only", "name": "ARM", "arches": ["aarch64"]},
                ],
                "totalHits": 4,
            })

        async def appstream(request: web.Request) -> web.StreamResponse:
            self.requests.append(("GET", request.path, None))
            if request.match_info["app_id"] != "io.mgba.mGBA":
                return web.Response(status=404)
            return web.json_response({
                "id": "io.mgba.mGBA", "name": "mGBA", "summary": "GBA", "developer_name": "endrift",
                "icon": "https://dl.flathub.org/i.png", "project_license": "MPL-2.0",
                "releases": [{"version": "0.10.5"}], "urls": {"homepage": "https://mgba.io"},
            })

        app.router.add_route("*", "/api/v2/search", search)
        app.router.add_get("/api/v2/appstream/{app_id}", appstream)
        return app


class TestFlathub(FlatpakBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.hub = FakeFlathub()
        self.srv = TestServer(self.hub.app())
        await self.srv.start_server()
        self.mgr.api_base = str(self.srv.make_url("/api/v2")).rstrip("/")
        self.mgr._ssl = False

    async def asyncTearDown(self) -> None:
        await self.srv.close()
        await super().asyncTearDown()

    async def test_search_posts_and_filters(self) -> None:
        res = await self.mgr.search("  mgba ")
        self.assertEqual(self.hub.requests[0], ("POST", "/api/v2/search", {"query": "mgba"}))
        ids = [h["app_id"] for h in res["hits"]]
        self.assertEqual(ids, ["io.mgba.mGBA", "info.cemu.Cemu"])
        self.assertEqual(res["hits"][0]["icon"], "https://dl.flathub.org/i.png")
        self.assertEqual(res["hits"][1]["icon"], "")  # http icon dropped
        self.assertIsNone(res["hits"][0]["installed"])
        self.assertEqual(res["hits"][1]["installed"], "system")
        with self.assertRaises(FileError):
            await self.mgr.search("")

    async def test_details_and_link(self) -> None:
        res = await self.mgr.search("https://flathub.org/apps/io.mgba.mGBA")
        self.assertEqual(res["app"]["version"], "0.10.5")
        self.assertEqual(res["app"]["homepage"], "https://mgba.io")
        with self.assertRaises(FileError) as cm:
            await self.mgr.details("org.not.There")
        self.assertEqual(cm.exception.status, 404)

    async def test_ca_bundle_used(self) -> None:
        self.mgr._ssl = None
        sentinel = object()
        with mock.patch.object(fp, "tls_context", return_value=sentinel) as tc:
            self.assertIs(self.mgr._ssl_ctx(), sentinel)
            tc.assert_called_once()


class TestRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "root/Games").mkdir(parents=True)
        self.settings = SettingsStore(self.base / "settings")
        fm = FileManager(settings=self.settings, roots=[FileRoot(id="t", label="T", path=self.base / "root")], min_free_bytes=0)
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=fm)
        self.fake = FakeFlatpak(self.base)
        self.steam_fake = FakeSteam(FakeProc(self.base / "proc"), self.base)
        self.server.steam._js = self.steam_fake.js  # type: ignore[method-assign]
        self.server.flatpaks = fp.FlatpakManager(
            fm, self.server.jobs, steam=self.server.steam, cli=self.fake.cli(),
            nvidia_version_file=str(self.base / "no-nvidia"),
        )
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def test_routes(self) -> None:
        r = await self.client.get("/api/flatpak/status")
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["apps"][0]["app_id"], "com.microsoft.Edge")
        r = await self.client.post("/api/flatpak/install", json={"app_id": "../x"})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/flatpak/install", json={"app_id": "io.mgba.mGBA"})
        self.assertEqual(r.status, 202, await r.text())
        job = (await r.json())["job"]
        await self.server.jobs.wait(job["id"])
        self.assertEqual(self.server.jobs.get(job["id"])["status"], "done")
        r = await self.client.post("/api/flatpak/uninstall", json={"app_id": "io.mgba.mGBA", "dry_run": True})
        self.assertEqual((await r.json())["installed"], "user")
        r = await self.client.post("/api/flatpak/overrides", json={"app_id": "io.mgba.mGBA", "action": "grant", "root": "t", "path": "Games"})
        self.assertEqual(r.status, 200, await r.text())
        r = await self.client.get("/api/flatpak/overrides?app_id=io.mgba.mGBA")
        self.assertEqual(len((await r.json())["grants"]), 1)
        r = await self.client.post("/api/flatpak/overrides", json={"app_id": "io.mgba.mGBA", "action": "grant", "root": "t", "path": "../../etc"})
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/flatpak/shortcut", json={"app_id": "io.mgba.mGBA"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["shortcut"]["launch_options"], "run io.mgba.mGBA")
        r = await self.client.post("/api/flatpak/shortcut", json={"app_id": "host"})
        self.assertEqual(r.status, 400)

    async def test_shortcut_steam_error_returns_503_json(self) -> None:
        from pocketscope.steam_cef import SteamError

        async def boom(*_a: object, **_kw: object) -> dict[str, object]:
            raise SteamError(503, "Steam is not reachable")

        self.server.steam.add_command_shortcut = boom  # type: ignore[method-assign]
        r = await self.client.post("/api/flatpak/shortcut", json={"app_id": "com.microsoft.Edge"})
        self.assertEqual(r.status, 503)
        self.assertEqual((await r.json())["error"], "Steam is not reachable")

    async def test_auth_and_same_origin(self) -> None:
        posts = ["search", "remotes/enable-flathub", "install", "update", "uninstall", "overrides", "shortcut"]
        for p in posts:
            r = await self.client.post(f"/api/flatpak/{p}", json={}, headers={"Origin": "http://evil.example"})
            self.assertEqual(r.status, 403, p)
        self.client.session.cookie_jar.clear()
        for p in posts:
            r = await self.client.post(f"/api/flatpak/{p}", json={})
            self.assertEqual(r.status, 401, p)
        for p in ("status", "overrides?app_id=a.b.c"):
            r = await self.client.get(f"/api/flatpak/{p}")
            self.assertEqual(r.status, 401, p)
        self.assertFalse([c for c in self.fake.calls() if c["argv"][0] in WRITE_CMDS])


if __name__ == "__main__":
    unittest.main()
