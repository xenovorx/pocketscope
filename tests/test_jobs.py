"""Tests for the persistent JobManager, IdleInhibitor and detached extractor jobs."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope import jobs as jobs_mod  # noqa: E402
from pocketscope.archives import parse_progress_percent  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.jobs import IdleInhibitor, JobCancelled, JobManager  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402

# A stand-in for 7-Zip that speaks the same CLI and -bsp1 progress format
# (``NN% n - name`` redrawn with backspaces), so the suite needs no real 7z.
FAKE_7Z = """#!{python}
import os, subprocess, sys, time
args = sys.argv[1:]
mode = os.environ.get("FAKE7Z_MODE", "ok")
if args[0] == "l":
    sys.stdout.write("Path = hello.txt\\nSize = 5\\nAttributes = A\\n\\n")
    sys.exit(0)
out = next(a[2:] for a in args if a.startswith("-o"))
w = sys.stdout.buffer
def prog(p):
    s = ("%3d%% 1 - hello.txt" % p).encode()
    w.write(s); w.flush(); time.sleep(0.02)
    w.write(b"\\b" * len(s) + b" " * len(s) + b"\\b" * len(s)); w.flush()
if mode == "slow":
    child = subprocess.Popen(["sleep", "60"])
    with open(os.environ["FAKE7Z_PIDFILE"], "w") as fh:
        fh.write("%d %d" % (os.getpid(), child.pid))
    prog(10)
    with open(os.path.join(out, "partial.bin"), "wb") as fh:
        fh.write(b"x" * 10)
    time.sleep(60)
    sys.exit(0)
if mode == "fail":
    w.write(b"ERROR: Data Error : hello.txt\\n"); w.flush()
    sys.exit(2)
for p in (0, 37, 100):
    prog(p)
with open(os.path.join(out, "hello.txt"), "w") as fh:
    fh.write("hello")
w.write(b"- hello.txt\\nEverything is Ok\\n"); w.flush()
"""


def _pid_gone(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


async def _wait_for(pred, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


class TestParsing(unittest.TestCase):
    def test_7z_bsp1_and_unrar_percent(self) -> None:
        self.assertEqual(parse_progress_percent(" 45% 3 - Game/data.pak"), 45)
        self.assertEqual(parse_progress_percent("  0%"), 0)
        self.assertEqual(parse_progress_percent("100% 12"), 100)
        self.assertEqual(parse_progress_percent("  7%"), 7)
        self.assertIsNone(parse_progress_percent("- Game/data.pak"))
        self.assertIsNone(parse_progress_percent("Everything is Ok"))
        self.assertIsNone(parse_progress_percent("250% bogus"))


class TestJobManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_persistence_and_restart_marks_interrupted(self) -> None:
        jm = JobManager(self.dir)
        gate = asyncio.Event()

        async def runner(ctx):
            ctx.log("working")
            ctx.update(percent=40, bytes_done=40, bytes_total=100)
            await gate.wait()
            return {"target": "out"}

        done_job = jm.start("extract", "Done one", lambda ctx: asyncio.sleep(0, {"target": "x"}))
        await jm.wait(done_job["id"])
        running = jm.start("extract", "Running one", runner, root="home", path="a.zip")
        await asyncio.sleep(0.05)
        jm._save_now()  # what the throttled save would do

        data = json.loads((self.dir / "jobs.json").read_text())
        by_id = {j["id"]: j for j in data["jobs"]}
        self.assertEqual(by_id[done_job["id"]]["status"], "done")
        self.assertEqual(by_id[running["id"]]["status"], "running")
        self.assertEqual(by_id[running["id"]]["percent"], 40)
        self.assertEqual(oct((self.dir / "jobs.json").stat().st_mode & 0o777), "0o600")

        # "Plugin restarts" without a clean shutdown: a new manager reads the file.
        jm2 = JobManager(self.dir)
        j = jm2.get(running["id"])
        self.assertEqual(j["status"], "interrupted")
        self.assertTrue(j["finished_at"])
        self.assertEqual(jm2.get(done_job["id"])["status"], "done")
        self.assertEqual(jm2.active_count, 0)
        self.assertIn("working", "\n".join(jm.read_log(running["id"]) or []))

        gate.set()
        await jm.wait(running["id"])
        self.assertEqual(jm.get(running["id"])["status"], "done")
        self.assertEqual(jm.get(running["id"])["target"], "out")

    async def test_restart_kills_orphan_process_and_cleans_staging(self) -> None:
        staging = self.dir / ".pocketscope-extract-abc"
        staging.mkdir()
        (staging / "partial.bin").write_bytes(b"x")
        orphan = subprocess.Popen(["sleep", "60"], start_new_session=True)
        try:
            job = {
                "id": "orphan1", "kind": "extract", "title": "Extract big.7z", "status": "running",
                "created_at": 1, "updated_at": 1, "meta": {},
                "_pid": orphan.pid, "_proc": "sleep", "_cleanup": str(staging),
            }
            (self.dir / "jobs.json").write_text(json.dumps({"version": 1, "jobs": [job]}))
            jm = JobManager(self.dir)
            self.assertEqual(jm.get("orphan1")["status"], "interrupted")
            self.assertFalse(staging.exists())
            orphan.wait(timeout=5)
            self.assertIsNotNone(orphan.returncode)
            saved = json.loads((self.dir / "jobs.json").read_text())["jobs"][0]
            self.assertNotIn("_pid", saved)
        finally:
            if orphan.poll() is None:
                orphan.kill()
                orphan.wait()

    async def test_restart_keeps_live_job_with_resumer(self) -> None:
        live = subprocess.Popen(["sleep", "60"], start_new_session=True)
        try:
            job = {"id": "live1", "kind": "download", "title": "d", "status": "running",
                   "created_at": 1, "updated_at": 1, "meta": {}, "_pid": live.pid, "_proc": "sleep"}
            (self.dir / "jobs.json").write_text(json.dumps({"jobs": [job]}))
            jm = JobManager(self.dir, resumers={"download": lambda j: True})
            self.assertEqual(jm.get("live1")["status"], "running")
            self.assertIsNone(live.poll())
            # A PID that now belongs to another program is not trusted.
            job["_proc"] = "aria2c"
            (self.dir / "jobs.json").write_text(json.dumps({"jobs": [job]}))
            jm2 = JobManager(self.dir, resumers={"download": lambda j: True})
            self.assertEqual(jm2.get("live1")["status"], "interrupted")
            self.assertIsNone(live.poll())  # not ours any more → not killed
        finally:
            live.kill()
            live.wait()

    async def test_keeps_last_30_finished(self) -> None:
        jm = JobManager(self.dir)
        ids = []
        for i in range(35):
            j = jm.start("extract", f"j{i}", lambda ctx: asyncio.sleep(0))
            await jm.wait(j["id"])
            ids.append(j["id"])
        self.assertEqual(len(jm.list()), 30)
        self.assertIsNone(jm.get(ids[0]))
        self.assertIsNotNone(jm.get(ids[-1]))

    async def test_log_cap_and_tail(self) -> None:
        jm = JobManager(self.dir)
        gate = asyncio.Event()

        async def runner(ctx):
            await gate.wait()

        j = jm.start("extract", "noisy", runner)
        for i in range(6000):
            jm.log(j["id"], f"line {i:05d} " + "x" * 60)
        lines = jm.read_log(j["id"], tail=5)
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[-1].endswith("line 05999 " + "x" * 60))
        size = (self.dir / "job-logs" / f"{j['id']}.log").stat().st_size
        self.assertLessEqual(size, jobs_mod.LOG_CAP_BYTES)
        first = (self.dir / "job-logs" / f"{j['id']}.log").read_text().splitlines()[0]
        self.assertEqual(first, "[earlier output trimmed]")
        gate.set()
        await jm.wait(j["id"])
        self.assertTrue(jm.remove(j["id"]))
        self.assertFalse((self.dir / "job-logs" / f"{j['id']}.log").exists())

    async def test_pushes_are_throttled_but_status_changes_immediate(self) -> None:
        jm = JobManager(self.dir)
        frames: list[dict] = []

        async def listener(job):
            frames.append(job)

        jm.add_listener(listener)
        gate = asyncio.Event()

        async def runner(ctx):
            for i in range(200):
                ctx.update(percent=i // 2)
            await gate.wait()

        j = jm.start("extract", "fast", runner)
        await asyncio.sleep(0.05)
        self.assertLessEqual(len(frames), 3)  # created + at most one coalesced progress
        await asyncio.sleep(0.35)
        self.assertEqual(frames[-1]["percent"], 99)  # the coalesced frame carries the latest value
        gate.set()
        await jm.wait(j["id"])
        await asyncio.sleep(0)
        self.assertEqual(frames[-1]["status"], "done")

    async def test_runner_errors_and_cancel(self) -> None:
        jm = JobManager(self.dir)

        class Boom(Exception):
            message = "disk on fire"

        async def bad(ctx):
            raise Boom()

        j = jm.start("extract", "bad", bad)
        await jm.wait(j["id"])
        self.assertEqual(jm.get(j["id"])["status"], "error")
        self.assertEqual(jm.get(j["id"])["error"], "disk on fire")

        async def loop_until_cancel(ctx):
            while True:
                ctx.check_cancel()
                await asyncio.sleep(0.01)

        j2 = jm.start("extract", "long", loop_until_cancel)
        await asyncio.sleep(0.03)
        with self.assertRaises(ValueError):
            jm.remove(j2["id"])
        self.assertTrue(jm.cancel(j2["id"]))
        await jm.wait(j2["id"])
        self.assertEqual(jm.get(j2["id"])["status"], "cancelled")
        self.assertFalse(jm.cancel(j2["id"]))

    async def test_shutdown_now_is_synchronous_and_next_start_cleans_up(self) -> None:
        inh = IdleInhibitor(command=[sys.executable, "-c", "import time; time.sleep(60)"])
        jm = JobManager(self.dir, inhibitor=inh)
        staging = self.dir / ".pocketscope-extract-xyz"
        staging.mkdir()
        child = subprocess.Popen(["sleep", "60"], start_new_session=True)

        async def runner(ctx):
            ctx.update(_cleanup=str(staging))
            ctx.attach_process(child.pid, "sleep")
            ctx.log("half way")
            await asyncio.sleep(3600)

        j = jm.start("extract", "big", runner)
        await inh.wait_idle()
        await asyncio.sleep(0.02)
        self.assertTrue(inh.active)
        inh_pid = inh._proc.pid

        jm.shutdown_now()  # no awaiting: simulates a loop that never runs again
        child.wait(timeout=5)
        await _wait_for(lambda: _pid_gone(inh_pid))
        saved = json.loads((self.dir / "jobs.json").read_text())["jobs"][0]
        self.assertEqual(saved["status"], "interrupted")
        self.assertEqual(saved["_cleanup"], str(staging))
        self.assertNotIn("_pid", saved)
        self.assertIn("half way", (self.dir / "job-logs" / f"{j['id']}.log").read_text())
        self.assertTrue(staging.exists())

        jm2 = JobManager(self.dir)  # next plugin start
        self.assertFalse(staging.exists())
        self.assertEqual(jm2.get(j["id"])["status"], "interrupted")
        self.assertNotIn("_cleanup", json.loads((self.dir / "jobs.json").read_text())["jobs"][0])
        for rt in list(jm._runtime.values()):
            rt.task.cancel()
        await asyncio.sleep(0)

    async def test_shutdown_marks_interrupted(self) -> None:
        jm = JobManager(self.dir)

        async def forever(ctx):
            await asyncio.sleep(3600)

        j = jm.start("extract", "forever", forever)
        await asyncio.sleep(0.02)
        await jm.shutdown(timeout=0.2)
        self.assertEqual(jm.get(j["id"])["status"], "interrupted")
        saved = json.loads((self.dir / "jobs.json").read_text())["jobs"][0]
        self.assertEqual(saved["status"], "interrupted")


class TestIdleInhibitor(unittest.IsolatedAsyncioTestCase):
    async def test_holds_only_while_jobs_active(self) -> None:
        inh = IdleInhibitor(command=[sys.executable, "-c", "import time; time.sleep(60)"])
        inh.update(1)
        await inh.wait_idle()
        self.assertTrue(inh.active)
        pid = inh._proc.pid
        inh.update(2)
        await inh.wait_idle()
        self.assertEqual(inh._proc.pid, pid)  # one inhibitor, not one per job
        inh.update(0)
        await inh.wait_idle()
        self.assertFalse(inh.active)
        await _wait_for(lambda: _pid_gone(pid))
        await inh.close()

    async def test_disabled_setting_and_soft_failures(self) -> None:
        enabled = {"on": False}
        inh = IdleInhibitor(enabled=lambda: enabled["on"], command=[sys.executable, "-c", "import time; time.sleep(60)"])
        inh.update(1)
        await inh.wait_idle()
        self.assertFalse(inh.active)

        refused = IdleInhibitor(
            command=[sys.executable, "-c", "import sys; sys.stderr.write('Access denied'); sys.exit(1)"]
        )
        refused.update(1)
        await refused.wait_idle()
        self.assertFalse(refused.active)
        self.assertIn("Access denied", refused.error)

        with mock.patch("pocketscope.jobs.shutil.which", return_value=None):
            missing = IdleInhibitor()
            missing.update(1)
            await missing.wait_idle()
            self.assertFalse(missing.active)
            self.assertIn("not found", missing.error)

    async def test_pidfile_release_now_and_stale_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "inhibit.pid"
            inh = IdleInhibitor(command=[sys.executable, "-c", "import time; time.sleep(60)"], pidfile=pidfile)
            inh.update(1)
            await inh.wait_idle()
            pid = inh._proc.pid
            self.assertEqual(int(pidfile.read_text()), pid)
            inh.release_now()  # synchronous: the lock is gone even if unload is killed next
            self.assertFalse(pidfile.exists())
            await _wait_for(lambda: _pid_gone(pid))
            await inh.close()

            # A lock left by a SIGKILLed instance: only a PocketScope systemd-inhibit is killed.
            def fake_inhibit(who: str) -> subprocess.Popen:
                script = f"exec -a systemd-inhibit bash -c 'sleep 60; :' bash --who={who}"
                return subprocess.Popen(["bash", "-c", script], start_new_session=True)

            stale = fake_inhibit("PocketScope")
            other = fake_inhibit("SomeoneElse")
            try:
                for proc in (stale, other):  # wait until exec -a has renamed it
                    await _wait_for(lambda p=proc: jobs_mod._pid_matches(p.pid, "systemd-inhibit"))
                for proc in (other, stale):
                    pidfile.write_text(f"{proc.pid}\n")
                    IdleInhibitor(pidfile=pidfile)
                    self.assertFalse(pidfile.exists())
                stale.wait(timeout=5)
                self.assertIsNone(other.poll())
            finally:
                for proc in (stale, other):
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    async def test_real_command_line(self) -> None:
        with mock.patch("pocketscope.jobs.shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
            cmd = IdleInhibitor()._build_command()
        self.assertEqual(
            cmd,
            ["/usr/bin/systemd-inhibit", "--what=idle", "--who=PocketScope", "--why=Active background job",
             "--mode=block", "/usr/bin/sleep", "infinity"],
        )

    async def test_job_manager_drives_inhibitor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inh = IdleInhibitor(command=[sys.executable, "-c", "import time; time.sleep(60)"])
            jm = JobManager(tmp, inhibitor=inh)
            gate = asyncio.Event()

            async def runner(ctx):
                await gate.wait()

            j = jm.start("extract", "x", runner)
            await inh.wait_idle()
            self.assertTrue(inh.active)
            gate.set()
            await jm.wait(j["id"])
            await inh.wait_idle()
            self.assertFalse(inh.active)
            await jm.shutdown()


class TestDetachedExtraction(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_dir = self.base / "root"
        self.root_dir.mkdir()
        bindir = self.base / "bin"
        bindir.mkdir()
        self.fake7z = bindir / "7z"
        self.fake7z.write_text(FAKE_7Z.format(python=sys.executable))
        self.fake7z.chmod(0o755)
        self.pidfile = self.base / "pids"
        self._which = mock.patch(
            "pocketscope.archives.shutil.which",
            side_effect=lambda name: str(self.fake7z) if name == "7z" else None,
        )
        self._which.start()
        self.settings = SettingsStore(self.base / "settings")
        self.fm = FileManager(
            settings=self.settings,
            roots=[FileRoot(id="test", label="Test", path=self.root_dir)],
            min_free_bytes=1024,
        )
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=self.fm)
        self.server.jobs.inhibitor = None
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)
        (self.root_dir / "games").mkdir()
        (self.root_dir / "games" / "big.7z").write_bytes(b"7z\xbc\xaf\x27\x1c fake")

    async def asyncTearDown(self) -> None:
        self._which.stop()
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def _wait_job(self, job_id: str, timeout: float = 5.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            job = (await (await self.client.get(f"/api/jobs/{job_id}")).json())["job"]
            if job["status"] not in ("queued", "running"):
                return job
            await asyncio.sleep(0.05)
        self.fail("job did not finish")

    async def _extract(self) -> str:
        r = await self.client.post("/api/fs/extract", json={"root": "test", "path": "games/big.7z", "mode": "folder"})
        self.assertEqual(r.status, 202)
        return (await r.json())["job"]["id"]

    async def test_7z_progress_log_and_reconnect_listing(self) -> None:
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()  # hello
        job_id = await self._extract()

        percents = []
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
            if msg.get("type") != "job_update" or msg["job"]["id"] != job_id:
                continue
            percents.append(msg["job"]["percent"])
            if msg["job"]["status"] != "running":
                final = msg["job"]
                break
        await ws.close()

        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["percent"], 100)
        self.assertEqual(final["target"], "games/big")
        self.assertEqual(final["path"], "games/big.7z")
        self.assertEqual((self.root_dir / "games" / "big" / "hello.txt").read_text(), "hello")
        self.assertTrue(all(b >= a for a, b in zip(percents, percents[1:])), percents)
        self.assertEqual([p for p in self.root_dir.joinpath("games").iterdir() if p.name.startswith(".")], [])

        # A phone that was locked during the job reconnects and lists jobs.
        listing = await (await self.client.get("/api/jobs")).json()
        self.assertEqual(listing["active"], 0)
        self.assertEqual(listing["jobs"][0]["id"], job_id)
        log = await (await self.client.get(f"/api/jobs/{job_id}/log?tail=50")).json()
        text = "\n".join(log["lines"])
        self.assertIn("Extracting with 7z", text)
        self.assertIn("Everything is Ok", text)
        self.assertNotIn("37%", text)  # progress redraws are not logged
        compat = (await (await self.client.get(f"/api/fs/jobs/{job_id}")).json())["job"]
        self.assertEqual(compat["name"], "big.7z")
        self.assertEqual(compat["status"], "done")

        state = self.server.get_state()
        self.assertEqual(state["active_jobs"], 0)
        self.assertIsNone(state["top_job"])

        r = await self.client.delete(f"/api/jobs/{job_id}")
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.client.get(f"/api/jobs/{job_id}")).status, 404)

    async def test_failure_reports_extractor_output(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE7Z_MODE": "fail"}):
            job = await self._wait_job(await self._extract())
        self.assertEqual(job["status"], "error")
        self.assertIn("Data Error", job["error"])
        self.assertFalse((self.root_dir / "games" / "big").exists())

    async def test_cancel_kills_process_group_and_cleans_staging(self) -> None:
        env = {"FAKE7Z_MODE": "slow", "FAKE7Z_PIDFILE": str(self.pidfile)}
        with mock.patch.dict(os.environ, env):
            job_id = await self._extract()
            await _wait_for(lambda: self.pidfile.exists() and self.pidfile.read_text().strip())
        tool_pid, child_pid = map(int, self.pidfile.read_text().split())
        await _wait_for(lambda: self.server.jobs.get(job_id)["percent"] == 10)

        state = self.server.get_state()
        self.assertEqual(state["active_jobs"], 1)
        self.assertEqual(state["top_job"]["percent"], 10)
        self.assertEqual((await self.client.delete(f"/api/jobs/{job_id}")).status, 409)

        r = await self.client.post(f"/api/jobs/{job_id}/cancel")
        self.assertEqual(r.status, 200)
        job = await self._wait_job(job_id)
        self.assertEqual(job["status"], "cancelled")
        await _wait_for(lambda: _pid_gone(tool_pid) and _pid_gone(child_pid))
        games = self.root_dir / "games"
        self.assertEqual(sorted(p.name for p in games.iterdir()), ["big.7z"])  # no staging, no output
        self.assertEqual((await self.client.post(f"/api/jobs/{job_id}/cancel")).status, 409)

    async def test_routes_need_auth_and_same_origin(self) -> None:
        anon = TestClient(TestServer(self.server.build_app()))
        await anon.start_server()
        try:
            self.assertEqual((await anon.get("/api/jobs")).status, 401)
            self.assertEqual((await anon.post("/api/jobs/x/cancel")).status, 401)
        finally:
            await anon.close()
        r = await self.client.post("/api/jobs/x/cancel", headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        r = await self.client.delete("/api/jobs/x", headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        self.assertEqual((await self.client.get("/api/jobs/nope/log")).status, 404)



class InhibitorUnloadRaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_release_during_start_check_kills_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "inhibit.pid"
            inh = IdleInhibitor(command=["sleep", "30"], pidfile=pidfile)
            inh.update(1)
            await _wait_for(lambda: inh._proc is not None, timeout=2.0)
            proc = inh._proc
            self.assertTrue(pidfile.exists())  # recorded before the 0.5 s check ends
            inh.release_now()  # unload inside the 0.5 s window
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            await inh.wait_idle()
            self.assertFalse(inh.active)
            self.assertFalse(pidfile.exists())
            self.assertEqual(inh.error, "")


if __name__ == "__main__":
    unittest.main()
