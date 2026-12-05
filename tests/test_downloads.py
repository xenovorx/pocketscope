"""Tests for direct URL and torrent/magnet downloads (downloads.py)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope import downloads as dl  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.downloads import (  # noqa: E402
    DownloadManager,
    GuardedResolver,
    blocked_address,
    check_url,
    game_running,
    inspect_torrent,
    parse_selection,
    split_name,
    unique_name,
)
from pocketscope.files import FileError, FileManager, FileRoot  # noqa: E402
from pocketscope.jobs import JobManager, redact_text  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402


def bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    if isinstance(value, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in value.items())
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(value)


def make_torrent(name="payload.bin", files=None, length=1000) -> bytes:
    info = {"name": name, "piece length": 16384, "pieces": b"\x00" * 20}
    if files is None:
        info["length"] = length
    else:
        info["files"] = files
    return bencode({"announce": "http://tracker.example/announce?passkey=SECRET", "info": info})


# A stand-in for aria2c: JSON-RPC over HTTP on the port from --conf-path,
# finishing a download after a few tellStatus polls.
FAKE_ARIA2C = r'''#!{python}
import base64, json, os, signal, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
conf = {}
args = sys.argv[1:]
for a in args:
    if a.startswith("--conf-path="):
        for line in open(a.split("=", 1)[1]):
            k, _, v = line.strip().partition("=")
            conf[k] = v
session = next(a.split("=", 1)[1] for a in args if a.startswith("--save-session="))
record = os.environ["FAKE_ARIA2_RECORD"]
polls_needed = int(os.environ.get("FAKE_ARIA2_POLLS", "2"))
name = os.environ.get("FAKE_ARIA2_NAME", "payload.bin")
size = int(os.environ.get("FAKE_ARIA2_SIZE", "1000"))
seed = os.environ.get("FAKE_ARIA2_SEED") == "1"
state = {"downloads": {}, "calls": [], "global": {}}
lock = threading.Lock()
def dump():
    with open(record, "w") as fh:
        json.dump({"argv": sys.argv, "conf": conf, "calls": state["calls"], "global": state["global"],
                   "pid": os.getpid()}, fh)
def save_session():
    with open(session, "w") as fh:
        for gid, d in state["downloads"].items():
            if d["status"] not in ("complete", "removed"):
                fh.write("magnet:?xt=urn:btih:abc\n gid=%s\n" % gid)
def on_term(*_):
    with lock:
        state["calls"].append(["SIGTERM"])
        save_session()
        dump()
    if os.environ.get("FAKE_ARIA2_IGNORE_TERM") != "1":
        os._exit(0)
signal.signal(signal.SIGTERM, on_term)
def status(gid):
    d = state["downloads"].get(gid)
    if d is None:
        raise KeyError("GID %s is not found" % gid)
    if d["status"] == "active":
        d["polls"] += 1
        if d.get("magnet") and d["polls"] >= 1:
            d["status"] = "complete"
            child = "c" * 16
            state["downloads"][child] = {"status": "active", "polls": 0, "opts": d["opts"], "name": "magnetfile.bin"}
            d["followedBy"] = [child]
        elif polls_needed >= 0 and d["polls"] >= polls_needed:
            path = os.path.join(d["opts"]["dir"], d.get("name", name))
            with open(path, "wb") as fh:
                fh.write(b"t" * size)
            d["done"] = size
            # Real aria2 shows "active + seeder" for a moment even with seed-time=0.
            d["status"] = "active" if (seed and d["opts"].get("seed-time") != "0") or os.environ.get("FAKE_ARIA2_LINGER") == "1" else "complete"
        else:
            d["done"] = min(size - 1, d.get("done", 0) + size // 4)
    nm = d.get("name", name)
    partial = os.environ.get("FAKE_ARIA2_PARTIAL") == "1"
    out = {"gid": gid, "status": d["status"], "totalLength": str(size), "completedLength": str(d.get("done", 0)),
           "downloadSpeed": "100", "connections": "3", "numSeeders": "1",
           "seeder": "true" if d.get("done", 0) >= size else "false",
           "files": [{"index": "1", "path": os.path.join(d["opts"]["dir"], nm), "selected": "true"}],
           "bittorrent": {"info": {"name": nm}}}
    if partial:
        # Real aria2 with --select-file: totalLength stays the whole torrent,
        # completedLength counts only the selected file, status ends "complete".
        out["totalLength"] = str(size * 4)
        out["files"] = [
            {"index": "1", "path": os.path.join(d["opts"]["dir"], nm), "selected": "true",
             "length": str(size), "completedLength": str(d.get("done", 0))},
            {"index": "2", "path": os.path.join(d["opts"]["dir"], "big.bin"), "selected": "false",
             "length": str(size * 3), "completedLength": "0"},
        ]
    if d.get("magnet"):
        out["bittorrent"] = {}
        out["files"] = [{"index": "1", "path": "[METADATA]abc", "selected": "true"}]
        out["totalLength"] = "0"
    if d.get("followedBy"):
        out["followedBy"] = d["followedBy"]
    return out
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method, params = body["method"], body["params"]
        res, err = None, None
        with lock:
            if params[:1] != ["token:" + conf["rpc-secret"]]:
                err = "Unauthorized"
            else:
                p = params[1:]
                state["calls"].append([method] + [x for x in p if not (isinstance(x, str) and len(x) > 200)])
                try:
                    if method == "aria2.getVersion": res = {"version": "fake"}
                    elif method == "aria2.addTorrent":
                        state["downloads"][p[2]["gid"]] = {"status": "active", "polls": 0, "opts": p[2]}
                        res = p[2]["gid"]
                    elif method == "aria2.addUri":
                        state["downloads"][p[1]["gid"]] = {"status": "active", "polls": 0, "opts": p[1], "magnet": True}
                        res = p[1]["gid"]
                    elif method == "aria2.tellStatus": res = status(p[0])
                    elif method in ("aria2.forceRemove", "aria2.remove"):
                        status(p[0]); state["downloads"][p[0]]["status"] = "removed"; res = p[0]
                    elif method == "aria2.removeDownloadResult":
                        state["downloads"].pop(p[0]); res = "OK"
                    elif method in ("aria2.forcePause", "aria2.pause"):
                        status(p[0]); state["downloads"][p[0]]["status"] = "paused"; res = p[0]
                    elif method == "aria2.unpause":
                        status(p[0]); state["downloads"][p[0]]["status"] = "active"; res = p[0]
                    elif method == "aria2.tellActive":
                        res = [{"gid": g} for g, d in state["downloads"].items() if d["status"] == "active"]
                    elif method == "aria2.tellWaiting": res = []
                    elif method == "aria2.changeGlobalOption": state["global"].update(p[0]); res = "OK"
                    elif method == "aria2.saveSession": save_session(); res = "OK"
                    elif method == "aria2.shutdown":
                        res = "OK"; threading.Timer(0.05, lambda: os._exit(0)).start()
                    else: err = "unknown method " + method
                except KeyError as exc:
                    err = str(exc)
            dump()
        out = {"jsonrpc": "2.0", "id": body["id"]}
        if err: out["error"] = {"code": 1, "message": err}
        else: out["result"] = res
        data = json.dumps(out).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)
dump()
ThreadingHTTPServer(("127.0.0.1", int(conf["rpc-listen-port"])), H).serve_forever()
'''


async def _wait_for(pred, timeout: float = 8.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


class PureHelpersTest(unittest.TestCase):
    def test_inspect_single_and_multi(self) -> None:
        info = inspect_torrent(make_torrent())
        self.assertEqual(info["name"], "payload.bin")
        self.assertEqual(info["files"], [{"index": 1, "path": "payload.bin", "size": 1000}])
        multi = make_torrent(
            "Game",
            files=[
                {"path": ["data", "a.bin"], "length": 10},
                {"path": [".pad", "0"], "length": 5, "attr": "p"},
                {"path": ["b.rar"], "length": 20},
            ],
        )
        info = inspect_torrent(multi)
        self.assertEqual([f["index"] for f in info["files"]], [1, 3])  # padding hidden, index kept
        self.assertEqual(info["files"][0]["path"], "Game/data/a.bin")
        self.assertEqual(info["total_size"], 30)
        raw_info = multi[multi.index(b"4:info") + 6 : -1]
        self.assertEqual(info["info_hash"], hashlib.sha1(raw_info).hexdigest())

    def test_inspect_rejects_traversal_and_garbage(self) -> None:
        for bad in (["..", "etc", "passwd"], ["/abs"], ["a\\..\\b"], [""]):
            with self.subTest(bad=bad), self.assertRaises(FileError):
                inspect_torrent(make_torrent("x", files=[{"path": bad, "length": 1}]))
        with self.assertRaises(FileError):
            inspect_torrent(make_torrent(".."))
        with self.assertRaises(FileError):
            inspect_torrent(b"not bencode")
        with self.assertRaises(FileError):
            inspect_torrent(b"d4:infoi1ee")

    def test_selection(self) -> None:
        files = [{"index": 1}, {"index": 3}]
        self.assertEqual(parse_selection(None, files), [])
        self.assertEqual(parse_selection([3], files), [3])
        self.assertEqual(parse_selection([1, 3], files), [])  # all = no --select-file
        with self.assertRaises(FileError):
            parse_selection([2], files)
        with self.assertRaises(FileError):
            parse_selection("1", files)

    def test_redaction(self) -> None:
        text = "GET https://user:pw@cdn.example/file.zip?sig=SECRET&x=1#frag failed"
        out = redact_text(text)
        self.assertNotIn("SECRET", out)
        self.assertNotIn("pw", out)
        self.assertIn("https://cdn.example/file.zip?…", out)
        mag = redact_text("magnet:?xt=urn:btih:ABCDEF&dn=x&tr=http%3A%2F%2Ft%2Fa%3Fpasskey%3DSECRET")
        self.assertEqual(mag, "magnet:?xt=urn:btih:ABCDEF")
        self.assertEqual(redact_text("plain line"), "plain line")

    def test_check_url(self) -> None:
        self.assertEqual(str(check_url("https://example.com/a.zip")), "https://example.com/a.zip")
        for bad in ("ftp://example.com/a", "file:///etc/passwd", "javascript:alert(1)", "http://localhost:8795/",
                    "http://127.0.0.1/", "http://127.9.9.9/", "http://[::1]/", "http://0.0.0.0/",
                    "http://[::ffff:127.0.0.1]/", "http://foo.localhost/", "https:///nohost"):
            with self.subTest(url=bad), self.assertRaises(FileError):
                check_url(bad)
        self.assertFalse(blocked_address("192.168.1.23"))
        self.assertTrue(blocked_address("::1"))

    def test_guarded_resolver_blocks_loopback_names(self) -> None:
        async def run() -> None:
            res = GuardedResolver(blocked_address)
            with self.assertRaises(OSError):
                await res.resolve("localhost", 80)
            await res.close()

        asyncio.run(run())

    def test_names(self) -> None:
        self.assertEqual(split_name("game.tar.gz"), ("game", ".tar.gz"))
        self.assertEqual(split_name("setup.exe"), ("setup", ".exe"))
        self.assertEqual(split_name(".bashrc"), (".bashrc", ""))
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.assertEqual(unique_name(d, "a.tar.gz"), "a.tar.gz")
            (d / "a.tar.gz").write_text("x")
            (d / "a (2).tar.gz").write_text("x")
            self.assertEqual(unique_name(d, "a.tar.gz"), "a (3).tar.gz")
        self.assertEqual(dl.safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(dl.safe_filename("a\x00b\x07c"), "abc")
        self.assertEqual(dl.safe_filename(""), "download")
        self.assertFalse(dl.safe_filename(".pocketscope-dl-x.part").startswith(".pocketscope-"))

    def test_tls_context_has_cas(self) -> None:
        self.assertIsNotNone(dl.ca_bundle())
        self.assertGreater(len(dl.tls_context().get_ca_certs()) + dl.tls_context().cert_store_stats()["x509_ca"], 0)

    def test_game_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "12").mkdir()
            (Path(tmp) / "12" / "cmdline").write_bytes(b"/usr/bin/bash\x00-c\x00SteamLaunch\x00")
            self.assertFalse(game_running(tmp))
            (Path(tmp) / "13").mkdir()
            (Path(tmp) / "13" / "cmdline").write_bytes(
                b"/home/u/.local/share/Steam/ubuntu12_32/reaper\x00SteamLaunch\x00AppId=1\x00--\x00game\x00"
            )
            self.assertTrue(game_running(tmp))


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.state = base / "state"
        self.root = base / "root"
        self.root.mkdir()
        self.settings = SettingsStore(self.state)
        self.files = FileManager(roots=[FileRoot("home", "Home", self.root)], min_free_bytes=0)
        self.jobs = JobManager(self.state)
        self.blocked = lambda ip: ip == "127.0.0.2"
        self.mgr = DownloadManager(self.files, self.jobs, self.settings, blocked=self.blocked,
                                   game_check=lambda: False)

    async def asyncTearDown(self) -> None:
        self.mgr.shutdown_now()
        await self.mgr.aria2.close_http()
        await self.jobs.shutdown(timeout=1.0)
        self._tmp.cleanup()

    async def wait_job(self, job_id: str, statuses=("done", "error", "cancelled", "paused", "interrupted")):
        await _wait_for(lambda: self.jobs.get(job_id)["status"] in statuses)
        return self.jobs.get(job_id)


class HttpDownloadTest(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.payload = os.urandom(512 * 1024)
        self.ranges: list[str | None] = []
        self.slow = False
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("inner/readme.txt", "hi")
        self.zip_bytes = zbuf.getvalue()

        async def file_handler(request: web.Request) -> web.StreamResponse:
            rng = request.headers.get("Range")
            self.ranges.append(rng)
            start = 0
            status = 200
            if rng and request.headers.get("If-Range") == '"v1"':
                start = int(rng.split("=")[1].split("-")[0])
                status = 206
            body = self.payload[start:]
            resp = web.StreamResponse(status=status, headers={
                "ETag": '"v1"',
                "Content-Disposition": 'attachment; filename="game data.bin"',
                "Content-Length": str(len(body)),
            })
            if status == 206:
                resp.headers["Content-Range"] = f"bytes {start}-{len(self.payload) - 1}/{len(self.payload)}"
            await resp.prepare(request)
            for i in range(0, len(body), 32 * 1024):
                await resp.write(body[i : i + 32 * 1024])
                if self.slow:
                    await asyncio.sleep(0.05)
            return resp

        async def zip_handler(_request: web.Request) -> web.StreamResponse:
            return web.Response(body=self.zip_bytes)

        async def redirect_handler(request: web.Request) -> web.StreamResponse:
            raise web.HTTPFound(request.query["to"])

        app = web.Application()
        app.router.add_get("/file", file_handler)
        app.router.add_get("/pack.zip", zip_handler)
        app.router.add_get("/redirect", redirect_handler)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.base = f"http://127.0.0.1:{self.server.port}"

    async def asyncTearDown(self) -> None:
        await self.server.close()
        await super().asyncTearDown()

    async def test_download_with_name_collision_and_redacted_log(self) -> None:
        (self.root / "game data.bin").write_text("old")
        job = await self.mgr.start_url("home", "", f"{self.base}/file?token=SECRET")
        final = await self.wait_job(job["id"])
        self.assertEqual(final["status"], "done", final)
        self.assertEqual((self.root / "game data (2).bin").read_bytes(), self.payload)
        self.assertEqual((self.root / "game data.bin").read_text(), "old")
        self.assertEqual(final["title"], "Download game data.bin")
        self.assertEqual(final["meta"]["added"], "game data (2).bin")  # the job card's Add to Steam…
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [])
        log = "\n".join(self.jobs.read_log(job["id"]) or [])
        self.assertNotIn("SECRET", log)
        self.assertNotIn("SECRET", (self.state / "jobs.json").read_text().split('"_url"')[0])
        self.assertEqual(os.stat(self.state / "job-logs").st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.state / "job-logs" / f"{job['id']}.log").st_mode & 0o777, 0o600)

    async def test_pause_and_range_resume(self) -> None:
        self.slow = True
        job = await self.mgr.start_url("home", "", f"{self.base}/file", filename="custom.bin")
        await _wait_for(lambda: self.jobs.get(job["id"])["bytes_done"] > 64 * 1024)
        self.mgr.pause(job["id"])
        paused = await self.wait_job(job["id"])
        self.assertEqual(paused["status"], "paused")
        part = self.root / f".pocketscope-dl-{job['id']}.part"
        self.assertTrue(part.is_file())
        have = part.stat().st_size
        self.assertGreater(have, 0)
        self.assertEqual(self.jobs.active_count, 0)  # paused holds no idle lock
        self.slow = False
        self.mgr.resume(job["id"])
        final = await self.wait_job(job["id"], ("done", "error"))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(self.ranges[-1], f"bytes={have}-")
        self.assertEqual((self.root / "custom.bin").read_bytes(), self.payload)
        self.assertFalse(part.exists())

    async def test_cancel_removes_partial(self) -> None:
        self.slow = True
        job = await self.mgr.start_url("home", "", f"{self.base}/file")
        await _wait_for(lambda: self.jobs.get(job["id"])["bytes_done"] > 0)
        self.jobs.cancel(job["id"])
        final = await self.wait_job(job["id"])
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_interrupted_keeps_partial_and_remove_discards_it(self) -> None:
        self.slow = True
        job = await self.mgr.start_url("home", "", f"{self.base}/file")
        await _wait_for(lambda: self.jobs.get(job["id"])["bytes_done"] > 0)
        self.jobs.shutdown_now()  # unload
        part = self.root / f".pocketscope-dl-{job['id']}.part"
        self.assertEqual(self.jobs.get(job["id"])["status"], "interrupted")
        await asyncio.sleep(0.1)
        self.assertTrue(part.exists())
        self.jobs._shutting_down = False
        self.jobs.remove(job["id"])
        self.assertFalse(part.exists())

    async def test_redirect_to_blocked_host_is_refused(self) -> None:
        job = await self.mgr.start_url("home", "", f"{self.base}/redirect?to=http://127.0.0.2:{self.server.port}/file")
        final = await self.wait_job(job["id"])
        self.assertEqual(final["status"], "error")
        self.assertIn("loopback", final["error"])
        job = await self.mgr.start_url("home", "", f"{self.base}/redirect?to=http://localhost:{self.server.port}/file")
        final = await self.wait_job(job["id"])
        self.assertEqual(final["status"], "error")
        self.assertIn("localhost", final["error"])
        with self.assertRaises(FileError):
            await self.mgr.start_url("home", "", "http://127.0.0.2/x")

    async def test_free_space_guard(self) -> None:
        self.files.min_free_bytes = 1 << 62
        with self.assertRaises(FileError) as cm:
            await self.mgr.start_url("home", "", f"{self.base}/file")
        self.assertEqual(cm.exception.status, 507)

    async def test_auto_extract_and_delete(self) -> None:
        job = await self.mgr.start_url("home", "", f"{self.base}/pack.zip", auto_extract="folder", delete_archive=True)
        final = await self.wait_job(job["id"])
        self.assertEqual(final["status"], "done", final)
        self.assertEqual((self.root / "pack" / "inner" / "readme.txt").read_text(), "hi")
        self.assertFalse((self.root / "pack.zip").exists())
        self.assertIn("extracted 1", final["detail"])
        self.assertEqual(final["meta"]["added"], "pack")  # the extracted folder, not the deleted zip
        self.assertTrue(final["meta"]["added_dir"])

    async def test_throttle_applies_while_gaming(self) -> None:
        self.settings.update_user_settings({"speed_limit_kbps": 0, "throttle_limit_kbps": 128})
        self.assertEqual(self.mgr.effective_limit_kbps(), 0)
        self.mgr.game_check = lambda: True
        self.slow = True
        job = await self.mgr.start_url("home", "", f"{self.base}/file")
        await _wait_for(lambda: self.mgr.gaming)
        self.assertEqual(self.mgr.limiter.limit_bps, 128 * 1024)
        self.settings.update_user_settings({"throttle_while_gaming": False})
        self.mgr.settings_changed()
        self.assertEqual(self.mgr.limiter.limit_bps, 0)
        self.jobs.cancel(job["id"])
        await self.wait_job(job["id"])
        await asyncio.sleep(0)
        self.assertIsNone(self.mgr._game_task)  # no polling once idle


class Aria2Test(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        base = Path(self._tmp.name)
        self.fake = base / "bin" / "aria2c"
        self.fake.parent.mkdir()
        self.fake.write_text(FAKE_ARIA2C.replace("{python}", sys.executable))
        self.fake.chmod(0o755)
        self.record = base / "record.json"
        self.env = mock.patch.dict(os.environ, {"FAKE_ARIA2_RECORD": str(self.record)})
        self.env.start()
        self.mgr._aria2_binary = str(self.fake)
        self.mgr.settings.update_user_settings({"speed_limit_kbps": 0})

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self.env.stop()

    def rec(self) -> dict:
        return json.loads(self.record.read_text())

    async def test_torrent_lifecycle_select_and_idle_shutdown(self) -> None:
        torrent = make_torrent()
        info = self.mgr.inspect(torrent, "home", "")
        self.assertEqual(info["files"][0]["path"], "payload.bin")
        self.assertTrue(info["aria2c"])
        with mock.patch.object(dl, "ARIA2_IDLE_SHUTDOWN", 0.3), mock.patch.object(dl, "ARIA2_POLL", 0.05):
            job = await self.mgr.start_torrent("home", "", torrent=torrent, select=[1])
            final = await self.wait_job(job["id"])
            self.assertEqual(final["status"], "done", final)
            self.assertEqual((self.root / "payload.bin").read_bytes(), b"t" * 1000)
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["payload.bin"])
            rec = self.rec()
            secret = rec["conf"]["rpc-secret"]
            self.assertGreaterEqual(len(secret), 32)
            self.assertNotIn(secret, " ".join(rec["argv"]))
            self.assertEqual(rec["conf"]["rpc-listen-all"], "false")
            self.assertEqual(rec["conf"]["rpc-allow-origin-all"], "false")
            self.assertFalse((self.state / "aria2" / "aria2.conf").exists())  # secret no longer on disk
            self.assertEqual(os.stat(self.state / "aria2").st_mode & 0o777, 0o700)
            self.assertEqual(rec["conf"]["rpc-save-upload-metadata"], "false")
            add = next(c for c in rec["calls"] if c[0] == "aria2.addTorrent")
            self.assertEqual(add[-1]["seed-time"], "0")
            self.assertNotIn("select-file", add[-1])  # [1] of 1 file = all
            self.assertFalse(list(self.mgr.torrent_dir.iterdir()))
            pid = rec["pid"]
            await _wait_for(lambda: not self.mgr.aria2.running, timeout=5)
            self.assertFalse(Path(f"/proc/{pid}").exists() and "aria2c" in Path(f"/proc/{pid}/cmdline").read_text())

    async def test_magnet_follows_metadata(self) -> None:
        with mock.patch.object(dl, "ARIA2_POLL", 0.05):
            job = await self.mgr.start_torrent(
                "home", "", magnet="magnet:?xt=urn:btih:ABCDEF0123&dn=My+Game&tr=http://t/a?passkey=SECRET"
            )
            self.assertEqual(job["title"], "Magnet My Game")
            final = await self.wait_job(job["id"])
            self.assertEqual(final["status"], "done", final)
            self.assertTrue((self.root / "magnetfile.bin").is_file())
            log = "\n".join(self.jobs.read_log(job["id"]) or [])
            self.assertNotIn("SECRET", log)

    async def test_pause_resume_and_unload_flushes_session(self) -> None:
        os.environ["FAKE_ARIA2_POLLS"] = "-1"  # never finishes
        try:
            with mock.patch.object(dl, "ARIA2_POLL", 0.05):
                job = await self.mgr.start_torrent("home", "", torrent=make_torrent())
                await _wait_for(lambda: self.jobs.get(job["id"])["bytes_done"] > 0)
                self.mgr.pause(job["id"])
                self.assertEqual((await self.wait_job(job["id"]))["status"], "paused")
                self.assertTrue(any(c[0] == "aria2.forcePause" for c in self.rec()["calls"]))
                self.mgr.resume(job["id"])
                await _wait_for(lambda: any(c[0] == "aria2.unpause" for c in self.rec()["calls"]))
                proc = self.mgr.aria2.proc
                started = time.monotonic()
                self.mgr.shutdown_now()  # the synchronous unload step
                self.jobs.shutdown_now()
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.5)
            self.assertIsNotNone(proc.returncode)
            calls = [c[0] for c in self.rec()["calls"]]
            self.assertIn("aria2.saveSession", calls)
            self.assertIn("SIGTERM", calls)
            self.assertTrue((self.state / "aria2" / "session").read_text().strip())
            self.assertEqual(self.jobs.get(job["id"])["status"], "interrupted")
            self.assertTrue((self.root / f".pocketscope-dl-{job['id']}").is_dir())  # kept for Resume
        finally:
            os.environ.pop("FAKE_ARIA2_POLLS", None)

    async def test_unload_is_bounded_when_aria2_ignores_sigterm(self) -> None:
        os.environ["FAKE_ARIA2_IGNORE_TERM"] = "1"
        try:
            await self.mgr.aria2.ensure_running()
            proc = self.mgr.aria2.proc
            started = time.monotonic()
            self.mgr.shutdown_now()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.6)
            self.assertGreater(elapsed, 1.5)
            self.assertIsNotNone(proc.returncode)  # SIGKILLed at the deadline
        finally:
            os.environ.pop("FAKE_ARIA2_IGNORE_TERM", None)

    async def test_seeding_keeps_hidden_copy_until_seed_ends(self) -> None:
        os.environ["FAKE_ARIA2_SEED"] = "1"
        self.settings.update_user_settings({"allow_seeding": True})
        try:
            with mock.patch.object(dl, "ARIA2_POLL", 0.05):
                job = await self.mgr.start_torrent("home", "", torrent=make_torrent())
                final = await self.wait_job(job["id"])
            self.assertEqual(final["status"], "done", final)
            self.assertIn("seeding", final["detail"])
            staging = self.root / f".pocketscope-dl-{job['id']}"
            self.assertTrue(staging.is_dir())
            self.assertEqual(os.stat(self.root / "payload.bin").st_ino, os.stat(staging / "payload.bin").st_ino)
            add = next(c for c in self.rec()["calls"] if c[0] == "aria2.addTorrent")
            self.assertNotEqual(add[-1]["seed-time"], "0")
            self.jobs.remove(job["id"])
            self.assertFalse(staging.exists())
            self.assertTrue((self.root / "payload.bin").is_file())
        finally:
            os.environ.pop("FAKE_ARIA2_SEED", None)

    async def test_completion_blip_is_not_seeding_when_seeding_is_off(self) -> None:
        os.environ["FAKE_ARIA2_LINGER"] = "1"
        try:
            with mock.patch.object(dl, "ARIA2_POLL", 0.05):
                job = await self.mgr.start_torrent("home", "", torrent=make_torrent())
                final = await self.wait_job(job["id"])
            self.assertEqual(final["status"], "done", final)
            self.assertNotIn("seeding", final["detail"])
            self.assertFalse((self.root / f".pocketscope-dl-{job['id']}").exists())
            self.assertTrue((self.root / "payload.bin").is_file())
            self.assertTrue(any(c[0] == "aria2.forceRemove" for c in self.rec()["calls"]))
        finally:
            os.environ.pop("FAKE_ARIA2_LINGER", None)

    async def test_partial_selection_finishes_and_checks_selected_size(self) -> None:
        os.environ["FAKE_ARIA2_PARTIAL"] = "1"
        needed: list[int] = []
        real_check = self.files.check_free_space

        def spy(target_dir, needed_bytes=0):
            needed.append(int(needed_bytes))
            return real_check(target_dir, needed_bytes)

        try:
            with mock.patch.object(dl, "ARIA2_POLL", 0.05), mock.patch.object(self.files, "check_free_space", spy):
                torrent = make_torrent("T", files=[{"path": ["payload.bin"], "length": 1000},
                                                   {"path": ["big.bin"], "length": 3000}])
                job = await self.mgr.start_torrent("home", "", torrent=torrent, select=[1])
                final = await self.wait_job(job["id"])
            self.assertEqual(final["status"], "done", final)
            self.assertEqual(final["bytes_total"], 1000)
            self.assertLessEqual(max(needed), 1000)  # never the whole 4000-byte torrent
            add = next(c for c in self.rec()["calls"] if c[0] == "aria2.addTorrent")
            self.assertEqual(add[-1]["select-file"], "1")
        finally:
            os.environ.pop("FAKE_ARIA2_PARTIAL", None)

    async def test_missing_aria2c(self) -> None:
        self.mgr._aria2_binary = None
        with mock.patch.object(self.mgr, "find_aria2c", return_value=None):
            with self.assertRaises(FileError) as cm:
                await self.mgr.start_torrent("home", "", torrent=make_torrent())
        self.assertEqual(cm.exception.status, 501)


class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        (base / "root").mkdir()
        self.root = base / "root"
        self.settings = SettingsStore(base / "state")
        self.server = PocketScopeServer(
            settings=self.settings,
            pwa_dir=ROOT / "defaults" / "pwa",
            file_manager=FileManager(roots=[FileRoot("home", "Home", self.root)], min_free_bytes=0),
        )
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        from pocketscope.auth import SessionSigner

        self.client.session.cookie_jar.update_cookies(
            {"ps_session": SessionSigner.sign_session(self.settings.signing_key, self.settings.token_epoch)}
        )
        self.origin = {"Origin": str(self.client.make_url("")).rstrip("/")}

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.stop()
        self._tmp.cleanup()

    async def test_settings_roundtrip_hides_secrets(self) -> None:
        resp = await self.client.get("/api/settings")
        data = await resp.json()
        self.assertEqual(data["settings"]["throttle_limit_kbps"], 5120)
        self.assertFalse(data["settings"]["allow_seeding"])
        self.assertNotIn("token", json.dumps(data))
        resp = await self.client.post("/api/settings", json={"speed_limit_kbps": 2048, "allow_seeding": True},
                                      headers=self.origin)
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["settings"]["speed_limit_kbps"], 2048)
        self.assertEqual(self.server.downloads.limiter.limit_bps, 2048 * 1024)
        for bad in ({"token": "x"}, {"speed_limit_kbps": -1}, {"allow_seeding": "yes"}):
            resp = await self.client.post("/api/settings", data='{"speed_limit_kbps": Infinity}',
                                          headers={**self.origin, "Content-Type": "application/json"})
            self.assertEqual(resp.status, 400)
            resp = await self.client.post("/api/settings", json=bad, headers=self.origin)
            self.assertEqual(resp.status, 400, bad)
        resp = await self.client.post("/api/settings", json={"speed_limit_kbps": 1},
                                      headers={"Origin": "http://evil.example"})
        self.assertEqual(resp.status, 403)  # cross-origin guard

    async def test_inspect_upload_and_console_torrent(self) -> None:
        torrent = make_torrent("Game", files=[{"path": ["a.bin"], "length": 10}])
        form = __import__("aiohttp").FormData()
        form.add_field("torrent", torrent, filename="x.torrent", content_type="application/x-bittorrent")
        form.add_field("options", json.dumps({"root": "home", "path": ""}))
        resp = await self.client.post("/api/downloads/torrent/inspect", data=form, headers=self.origin)
        self.assertEqual(resp.status, 200, await resp.text())
        data = await resp.json()
        self.assertEqual(data["files"], [{"index": 1, "path": "Game/a.bin", "size": 10}])
        self.assertIn("free_bytes", data)
        (self.root / "g.torrent").write_bytes(torrent)
        resp = await self.client.post("/api/downloads/torrent/inspect",
                                      json={"src_root": "home", "src_path": "g.torrent", "root": "home"},
                                      headers=self.origin)
        self.assertEqual(resp.status, 200)
        resp = await self.client.post("/api/downloads/torrent/inspect",
                                      json={"src_root": "home", "src_path": "../x.torrent", "root": "home"},
                                      headers=self.origin)
        self.assertEqual(resp.status, 403)

    async def test_url_endpoint_validation_and_listing_hides_partials(self) -> None:
        resp = await self.client.post("/api/downloads/url", json={"root": "home", "url": "file:///etc/passwd"},
                                      headers=self.origin)
        self.assertEqual(resp.status, 400)
        resp = await self.client.post("/api/downloads/url", json={"root": "home", "url": "http://127.0.0.1:1/"},
                                      headers=self.origin)
        self.assertEqual(resp.status, 403)
        (self.root / ".pocketscope-dl-abc.part").write_text("x")
        (self.root / "seed.torrent").write_text("x")
        listing = await (await self.client.get("/api/fs/list?root=home")).json()
        names = {e["name"]: e for e in listing["entries"]}
        self.assertEqual(set(names), {"seed.torrent"})
        self.assertTrue(names["seed.torrent"]["is_torrent"])
        resp = await self.client.post("/api/downloads/nope/pause", headers=self.origin)
        self.assertEqual(resp.status, 404)


if __name__ == "__main__":
    unittest.main()
