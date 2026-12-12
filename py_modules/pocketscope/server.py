"""Embedded aiohttp LAN HTTP + WebSocket server for PocketScope."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
import socket
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import WSMsgType, web

from . import __version__
from . import apps as apps_routes
from .archives import ArchiveJobManager
from .clipboard import ClipboardBridge, ClipboardError
from .downloads import MAX_TORRENT_BYTES, DownloadManager
from .auth import PinRateLimiter, SessionSigner, SettingsStore, is_same_origin
from . import flatpaks as flatpak_routes
from .files import FileError, FileManager
from .jobs import IdleInhibitor, JobManager
from .moves import NO_CANCEL_MESSAGE, MoveJobManager
from .net import list_interfaces
from .steam_cef import SteamError
from .steam_games import ART_KINDS, SteamGames
from .steamgriddb import KINDS as SGDB_KINDS
from .steamgriddb import SteamGridDB
from .telemetry import TelemetryCollector, TelemetryHub
from .uinput_hid import InputError, VirtualInput
from .updater import UpdateChecker

SESSION_COOKIE = "ps_session"
_STATIC_ALLOWLIST = {
    "app.js": "application/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}

_LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>PocketScope — Pair</title>
<style>
  body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0B0C10; color:#E6E6EE; display:grid; place-items:center; min-height:100vh; padding:20px; }
  .card { width:100%; max-width:340px; background:#13141A; border:1px solid #2A2C38; border-radius:16px; padding:24px; box-sizing:border-box; }
  h1 { margin:0 0 8px; font-size:20px; }
  p { margin:0 0 18px; color:#9E9FB0; font-size:14px; line-height:1.4; }
  input { width:100%; box-sizing:border-box; font-size:24px; letter-spacing:8px; text-align:center; padding:12px; border-radius:12px; border:1px solid #2A2C38; background:#07080B; color:#E6E6EE; }
  button { margin-top:14px; width:100%; padding:12px; border:0; border-radius:999px; background:#6C63FF; color:#FFFFFF; font-weight:600; font-size:15px; cursor:pointer; }
  .err { margin-top:12px; color:#FFB4AB; font-size:13px; min-height:18px; }
</style>
</head>
<body>
<div class="card">
  <h1>PocketScope</h1>
  <p>Enter the 4-digit PIN shown in Decky Quick Access Menu.</p>
  <form id="f">
    <input id="pin" type="password" inputmode="numeric" pattern="[0-9]{4}" maxlength="4" autocomplete="one-time-code" placeholder="••••" required autofocus>
    <button type="submit">Pair Device</button>
    <div id="err" class="err"></div>
  </form>
</div>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = document.getElementById('err');
  err.textContent = '';
  const pin = document.getElementById('pin').value.trim();
  const res = await fetch('/api/pair/pin', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pin }),
  });
  if (res.ok) { location.replace('/'); return; }
  const data = await res.json().catch(() => ({}));
  err.textContent = data.error || 'Pairing failed';
});
</script>
</body>
</html>
"""

_UNPAIRED_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PocketScope — Pairing Required</title>
<style>
  body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0B0C10; color:#E6E6EE; display:grid; place-items:center; min-height:100vh; padding:24px; }
  .card { max-width:360px; background:#13141A; border:1px solid #2A2C38; border-radius:16px; padding:24px; text-align:center; }
  h1 { margin:0 0 10px; font-size:20px; }
  p { margin:0; color:#9E9FB0; font-size:14px; line-height:1.5; }
</style>
</head>
<body>
<div class="card">
  <h1>PocketScope</h1>
  <p>Scan the QR code in Decky Quick Access Menu to pair this browser.</p>
</div>
</body>
</html>
"""


class PocketScopeServer:
    """Manages aiohttp AppRunner, session auth, and WebSocket clients."""

    def __init__(
        self,
        settings: SettingsStore,
        pwa_dir: Path,
        logger: logging.Logger | None = None,
        file_manager: FileManager | None = None,
        telemetry: TelemetryHub | None = None,
        virtual_input: VirtualInput | None = None,
        clipboard: ClipboardBridge | None = None,
        jobs: JobManager | None = None,
        downloads: DownloadManager | None = None,
        plugin_dir: Path | None = None,
        steam: SteamGames | None = None,
        steamgriddb: SteamGridDB | None = None,
        updater: UpdateChecker | None = None,
        check_updates_on_start: bool = True,
    ) -> None:
        self.settings = settings
        self.pwa_dir = Path(pwa_dir)
        self.logger = logger or logging.getLogger("pocketscope")
        self.rate_limiter = PinRateLimiter(max_attempts=5, window_seconds=60.0)
        self.files = file_manager or FileManager(settings=self.settings)
        self.jobs = jobs or JobManager(
            self.settings.dir,
            logger=self.logger,
            inhibitor=IdleInhibitor(
                enabled=lambda: bool(self.settings.data.get("inhibit_sleep", True)),
                logger=self.logger,
                pidfile=self.settings.dir / "inhibit.pid",
            ),
        )
        self.jobs.add_listener(self._push_job)
        self.archives = ArchiveJobManager(self.files, self.jobs)
        self.moves = MoveJobManager(self.files, self.jobs)
        self.downloads = downloads or DownloadManager(
            self.files, self.jobs, self.settings, plugin_dir=plugin_dir, logger=self.logger
        )
        self.telemetry = telemetry or TelemetryHub(
            TelemetryCollector(storage_paths=self._storage_paths, logger=self.logger),
            logger=self.logger,
        )
        self.input = virtual_input or VirtualInput(logger=self.logger)
        self.clipboard = clipboard or ClipboardBridge(logger=self.logger)
        self.steam = steam or SteamGames(self.files, self.jobs, logger=self.logger)
        self.sgdb = steamgriddb or SteamGridDB(lambda: self.settings.steamgriddb_api_key, logger=self.logger)
        self.updater = updater or UpdateChecker(
            current_version=__version__,
            logger=self.logger,
            active_jobs_fn=lambda: len(self.jobs.active_jobs()),
            gaming_fn=self.downloads.game_check,
        )
        self._check_updates_on_start = check_updates_on_start
        self._bg: set[asyncio.Task[Any]] = set()
        self._steam_cleanup: asyncio.Task[Any] | None = None
        self.steam.on_cleanup_needed = self._ensure_steam_cleanup
        self._ws_clients: set[web.WebSocketResponse] = set()
        self._ws_buttons: dict[web.WebSocketResponse, set[str]] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.running = False
        self.last_error = ""

    def build_app(self) -> web.Application:
        """Create configured aiohttp Application (usable by tests too)."""
        app = web.Application(
            middlewares=[self._auth_middleware],
            client_max_size=2 * 1024 * 1024,
        )
        app.router.add_get("/pair", self._handle_pair)
        app.router.add_get("/login", self._handle_login)
        app.router.add_post("/api/pair/pin", self._handle_pin_pair)
        app.router.add_get("/manifest.json", self._handle_manifest)
        app.router.add_get("/icon.svg", self._handle_icon)

        app.router.add_get("/", self._handle_index)
        app.router.add_get("/static/{filename}", self._handle_static)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_post("/api/auth/logout", self._handle_logout)
        app.router.add_get("/api/fs/list", self._handle_fs_list)
        app.router.add_post("/api/fs/upload", self._handle_fs_upload)
        app.router.add_get("/api/fs/download", self._handle_fs_download)
        app.router.add_post("/api/fs/mkdir", self._handle_fs_mkdir)
        app.router.add_post("/api/fs/rename", self._handle_fs_rename)
        app.router.add_post("/api/fs/move", self._handle_fs_move)
        app.router.add_post("/api/fs/delete", self._handle_fs_delete)
        app.router.add_post("/api/fs/restore", self._handle_fs_restore)
        app.router.add_get("/api/fs/trash", self._handle_fs_trash)
        app.router.add_post("/api/fs/trash/empty", self._handle_fs_trash_empty)
        app.router.add_post("/api/fs/extract", self._handle_fs_extract)
        app.router.add_get("/api/fs/jobs/{job_id}", self._handle_fs_job)
        app.router.add_get("/api/jobs", self._handle_jobs_list)
        app.router.add_get("/api/jobs/{job_id}", self._handle_job_get)
        app.router.add_get("/api/jobs/{job_id}/log", self._handle_job_log)
        app.router.add_post("/api/jobs/{job_id}/cancel", self._handle_job_cancel)
        app.router.add_delete("/api/jobs/{job_id}", self._handle_job_delete)
        app.router.add_post("/api/downloads/url", self._handle_dl_url)
        app.router.add_post("/api/downloads/torrent/inspect", self._handle_dl_inspect)
        app.router.add_post("/api/downloads/torrent", self._handle_dl_torrent)
        app.router.add_post("/api/downloads/{job_id}/pause", self._handle_dl_pause)
        app.router.add_post("/api/downloads/{job_id}/resume", self._handle_dl_resume)
        app.router.add_get("/api/settings", self._handle_settings_get)
        app.router.add_post("/api/settings", self._handle_settings_post)
        app.router.add_get("/api/update", self._handle_update_get)
        app.router.add_post("/api/update/check", self._handle_update_check)
        app.router.add_get("/api/input/status", self._handle_input_status)
        app.router.add_post("/api/input/text", self._handle_input_text)
        app.router.add_post("/api/input/key", self._handle_input_key)
        app.router.add_post("/api/input/clipboard", self._handle_input_clipboard)
        app.router.add_post("/api/input/cancel", self._handle_input_cancel)
        app.router.add_get("/api/launch-options/presets", self._handle_launch_presets_list)
        app.router.add_post("/api/launch-options/presets", self._handle_launch_presets_add)
        app.router.add_delete("/api/launch-options/presets/{preset_id}", self._handle_launch_presets_delete)
        app.router.add_get("/api/steam/status", self._handle_steam_status)
        app.router.add_get("/api/steam/compat-tools", self._handle_steam_tools)
        app.router.add_post("/api/steam/scan", self._handle_steam_scan)
        app.router.add_get("/api/steam/apps", self._handle_steam_apps)
        app.router.add_get("/api/steam/apps/{appid}/launch-options", self._handle_steam_launch_options_get)
        app.router.add_post("/api/steam/apps/{appid}/launch-options", self._handle_steam_launch_options_set)
        app.router.add_get("/api/steam/shortcuts", self._handle_steam_shortcuts)
        app.router.add_post("/api/steam/shortcuts", self._handle_steam_add)
        app.router.add_get("/api/steam/shortcuts/{appid}", self._handle_steam_shortcut)
        app.router.add_post("/api/steam/shortcuts/{appid}/artwork", self._handle_steam_artwork)
        app.router.add_get("/api/steam/shortcuts/{appid}/cover", self._handle_steam_cover)
        app.router.add_post("/api/steam/shortcuts/{appid}/play", self._handle_steam_play)
        app.router.add_post("/api/steam/shortcuts/{appid}/rename", self._handle_steam_rename)
        app.router.add_post("/api/steam/shortcuts/{appid}/remove", self._handle_steam_remove)
        app.router.add_post("/api/steam/install/start", self._handle_install_start)
        app.router.add_post("/api/steam/install/scan", self._handle_install_scan)
        app.router.add_post("/api/steam/install/finish", self._handle_install_finish)
        app.router.add_post("/api/steam/install/abort", self._handle_install_abort)
        app.router.add_post("/api/steam/run-in-prefix", self._handle_run_in_prefix)
        app.router.add_get("/api/steam/artwork/search", self._handle_art_search)
        app.router.add_get("/api/steam/artwork/assets", self._handle_art_assets)
        app.router.add_get("/ws", self._handle_ws)
        apps_routes.register_routes(app, self)
        flatpak_routes.register_routes(app, self)
        return app

    def _storage_paths(self) -> list[tuple[str, Path]]:
        return [(root.label, root.path) for root in self.files.current_roots()]

    def _is_authenticated(self, request: web.Request) -> bool:
        cookie = request.cookies.get(SESSION_COOKIE)
        return SessionSigner.verify_session(
            cookie,
            self.settings.signing_key,
            self.settings.token_epoch,
        )

    def _client_ip(self, request: web.Request) -> str:
        return request.remote or "unknown"

    def _set_session_cookie(self, resp: web.StreamResponse) -> None:
        value = SessionSigner.sign_session(self.settings.signing_key, self.settings.token_epoch)
        resp.set_cookie(
            SESSION_COOKIE,
            value,
            httponly=True,
            samesite="Lax",
            max_age=30 * 24 * 3600,
            path="/",
        )

    @web.middleware
    async def _auth_middleware(
        self,
        request: web.Request,
        handler: Any,
    ) -> web.StreamResponse:
        public_paths = {"/pair", "/login", "/api/pair/pin", "/manifest.json", "/icon.svg"}
        if request.path in public_paths:
            return await handler(request)

        if not self._is_authenticated(request):
            if request.path == "/" and self.settings.pin_enabled:
                raise web.HTTPFound("/login")
            if request.path == "/":
                return web.Response(
                    text=_UNPAIRED_HTML,
                    status=401,
                    content_type="text/html",
                    headers={"Cache-Control": "no-store"},
                )
            return web.json_response({"error": "Authentication required"}, status=401)

        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not is_same_origin(request):
            return web.json_response({"error": "Cross-origin request rejected"}, status=403)

        return await handler(request)

    async def _handle_pair(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("t", "")
        if not token or not secrets.compare_digest(token, self.settings.token):
            return web.Response(
                text="Invalid or expired pairing token.",
                status=403,
                content_type="text/plain",
                headers={"Cache-Control": "no-store"},
            )
        resp = web.Response(
            status=302,
            headers={"Location": "/", "Cache-Control": "no-store"},
        )
        self._set_session_cookie(resp)
        return resp

    async def _handle_login(self, request: web.Request) -> web.StreamResponse:
        if self._is_authenticated(request):
            raise web.HTTPFound("/")
        if not self.settings.pin_enabled:
            return web.Response(
                text=_UNPAIRED_HTML,
                status=403,
                content_type="text/html",
                headers={"Cache-Control": "no-store"},
            )
        return web.Response(
            text=_LOGIN_HTML,
            status=200,
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_pin_pair(self, request: web.Request) -> web.StreamResponse:
        if not is_same_origin(request):
            return web.json_response({"error": "Cross-origin request rejected"}, status=403)
        if not self.settings.pin_enabled:
            return web.json_response({"error": "PIN pairing is disabled"}, status=403)

        ip = self._client_ip(request)
        allowed, retry_after = self.rate_limiter.check(ip)
        if not allowed:
            return web.json_response(
                {"error": f"Too many attempts. Try again in {retry_after}s."},
                status=429,
                headers={"Retry-After": str(retry_after)},
            )

        try:
            body = await request.json()
            pin = str(body.get("pin", ""))
        except Exception:
            pin = ""

        if not self.settings.verify_pin(pin):
            self.rate_limiter.record_failure(ip)
            return web.json_response({"error": "Invalid PIN"}, status=401)

        self.rate_limiter.reset(ip)
        resp = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        self._set_session_cookie(resp)
        return resp

    async def _handle_manifest(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            self.pwa_dir / "manifest.json",
            headers={"Content-Type": "application/manifest+json", "Cache-Control": "no-cache"},
        )

    async def _handle_icon(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            self.pwa_dir / "icon.svg",
            headers={"Content-Type": "image/svg+xml", "Cache-Control": "no-cache"},
        )

    async def _handle_index(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            self.pwa_dir / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_static(self, request: web.Request) -> web.StreamResponse:
        filename = request.match_info.get("filename", "")
        content_type = _STATIC_ALLOWLIST.get(filename)
        if not content_type:
            raise web.HTTPNotFound()
        return web.FileResponse(
            self.pwa_dir / filename,
            headers={"Content-Type": content_type, "Cache-Control": "no-store"},
        )

    async def _handle_status(self, _request: web.Request) -> web.StreamResponse:
        return web.json_response(
            {
                "status": "ready",
                "message": "PocketScope ready",
                "version": __version__,
                "hostname": html.escape(socket.gethostname()),
                "port": self.settings.port,
                "clients": len(self._ws_clients),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_logout(self, _request: web.Request) -> web.StreamResponse:
        resp = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        resp.del_cookie(SESSION_COOKIE, path="/")
        return resp

    async def broadcast_ws(self, payload: dict[str, Any]) -> None:
        """Push a JSON message to all connected WebSocket clients."""
        for ws in list(self._ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                self._ws_clients.discard(ws)

    @staticmethod
    async def _read_json_body(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception as exc:
            raise FileError(400, "Invalid JSON body") from exc
        if not isinstance(data, dict):
            raise FileError(400, "JSON object expected")
        return data

    async def _handle_fs_list(self, request: web.Request) -> web.StreamResponse:
        root_id = request.query.get("root", "")
        rel_path = request.query.get("path", "")
        try:
            listing = self.files.list_dir(root_id, rel_path)
            return web.json_response(listing, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_fs_upload(self, request: web.Request) -> web.StreamResponse:
        root_id = request.query.get("root", "")
        rel_path = request.query.get("path", "")
        try:
            _, target_dir = self.files.resolve_safe_path(root_id, rel_path)
            if not target_dir.is_dir():
                raise FileError(400, "Upload target is not a directory")
            content_length = request.headers.get("Content-Length", "")
            needed = int(content_length) if content_length.isdigit() else 0
            self.files.check_free_space(target_dir, needed_bytes=needed)

            reader = await request.multipart()
            uploaded: list[dict[str, Any]] = []
            while True:
                field = await reader.next()
                if field is None:
                    break
                if not field.filename:
                    continue
                saved = await self.files.save_upload_part(target_dir, field.filename, field)
                uploaded.append(saved)
            if not uploaded:
                raise FileError(400, "No file uploaded")
            return web.json_response({"ok": True, "files": uploaded}, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_fs_download(self, request: web.Request) -> web.StreamResponse:
        root_id = request.query.get("root", "")
        rel_path = request.query.get("path", "")
        try:
            _, target = self.files.resolve_safe_path(root_id, rel_path)
            if not target.exists():
                raise FileError(404, "File not found")
            if not target.is_file():
                raise FileError(400, "Path is not a file")
            ascii_name = target.name.encode("ascii", errors="replace").decode("ascii").replace('"', "_")
            utf8_name = quote(target.name)
            headers = {
                "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
                "Cache-Control": "no-store",
            }
            return web.FileResponse(target, headers=headers)
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_fs_mkdir(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = self.files.mkdir(
                str(body.get("root", "")),
                str(body.get("path", "")),
                str(body.get("name", "")),
            )
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_fs_rename(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = self.files.rename(
                str(body.get("root", "")),
                str(body.get("path", "")),
                str(body.get("new_name", "")),
            )
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response(exc.payload(), status=exc.status)

    async def _handle_fs_move(self, request: web.Request) -> web.StreamResponse:
        """Move into another folder: instant on one drive (200), a ``move``
        job when the destination is on another drive (202 + ``job``)."""
        try:
            body = await self._read_json_body(request)
            plan = self.files.plan_move(
                str(body.get("root", "")),
                str(body.get("path", "")),
                str(body.get("dest_root", "")),
                str(body.get("dest_path", "")),
            )
            self.moves.check_jobs_not_using(plan)
            res = self.files.move(plan)
            if res is not None:
                return web.json_response(res, headers={"Cache-Control": "no-store"})
            job = await self.moves.start_move(plan)
            return web.json_response({"job": job}, status=202, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response(exc.payload(), status=exc.status)

    async def _handle_fs_delete(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = self.files.delete(
                str(body.get("root", "")),
                str(body.get("path", "")),
                permanent=body.get("permanent") is True,
            )
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response(exc.payload(), status=exc.status)

    async def _handle_fs_restore(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = self.files.restore(str(body.get("trash_id", "")))
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response(exc.payload(), status=exc.status)

    async def _handle_fs_trash(self, _request: web.Request) -> web.StreamResponse:
        # Walking a trashed 50 GB game takes a while: never on the event loop.
        info = await asyncio.to_thread(self.files.trash_info)
        return web.json_response(info, headers={"Cache-Control": "no-store"})

    async def _handle_fs_trash_empty(self, _request: web.Request) -> web.StreamResponse:
        res = await asyncio.to_thread(self.files.empty_trash)
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    async def _handle_fs_extract(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            root_id = str(body.get("root", ""))
            rel_path = str(body.get("path", ""))
            mode = str(body.get("mode", "folder"))
            job = await self.archives.start_extract(root_id, rel_path, mode=mode)
            return web.json_response({"job": job}, status=202, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_fs_job(self, request: web.Request) -> web.StreamResponse:
        job_id = request.match_info.get("job_id", "")
        job = self.archives.get_job(job_id)
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        return web.json_response({"job": job}, headers={"Cache-Control": "no-store"})

    async def _push_job(self, job: dict[str, Any]) -> None:
        await self.broadcast_ws({"type": "job_update", "job": job, "active": self.jobs.active_count})

    async def _handle_jobs_list(self, _request: web.Request) -> web.StreamResponse:
        return web.json_response(
            {"jobs": self.jobs.list(), "active": self.jobs.active_count},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_job_get(self, request: web.Request) -> web.StreamResponse:
        job = self.jobs.get(request.match_info.get("job_id", ""))
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        return web.json_response({"job": job}, headers={"Cache-Control": "no-store"})

    async def _handle_job_log(self, request: web.Request) -> web.StreamResponse:
        raw_tail = request.query.get("tail", "200")
        tail = int(raw_tail) if raw_tail.isdigit() else 200
        lines = self.jobs.read_log(request.match_info.get("job_id", ""), tail=tail)
        if lines is None:
            return web.json_response({"error": "Job not found"}, status=404)
        return web.json_response({"lines": lines}, headers={"Cache-Control": "no-store"})

    async def _handle_job_cancel(self, request: web.Request) -> web.StreamResponse:
        job_id = request.match_info.get("job_id", "")
        job = self.jobs.get(job_id)
        if job is None:
            return web.json_response({"error": "Job not found"}, status=404)
        if (job.get("meta") or {}).get("no_cancel") and job.get("status") in ("queued", "running"):
            return web.json_response({"error": NO_CANCEL_MESSAGE}, status=409)
        if not self.jobs.cancel(job_id):
            return web.json_response({"error": "Job is not running"}, status=409)
        return web.json_response({"ok": True, "job": self.jobs.get(job_id)}, headers={"Cache-Control": "no-store"})

    async def _handle_job_delete(self, request: web.Request) -> web.StreamResponse:
        job_id = request.match_info.get("job_id", "")
        try:
            removed = self.jobs.remove(job_id)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        if not removed:
            return web.json_response({"error": "Job not found"}, status=404)
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------- downloads

    async def _handle_dl_url(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            job = await self.downloads.start_url(
                str(body.get("root", "")),
                str(body.get("path", "")),
                str(body.get("url", "")),
                filename=str(body.get("filename", "") or ""),
                auto_extract=str(body.get("auto_extract", "") or ""),
                delete_archive=bool(body.get("delete_archive", False)),
            )
            return web.json_response({"job": job}, status=202, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _torrent_request(self, request: web.Request) -> tuple[dict[str, Any], bytes | None]:
        """Body of the torrent endpoints: JSON (magnet or a .torrent already on
        the console: ``src_root`` + ``src_path``) or multipart with a
        ``torrent`` file and an ``options`` JSON field."""
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            opts: dict[str, Any] = {}
            data: bytes | None = None
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "torrent":
                    buf = bytearray()
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        buf += chunk
                        if len(buf) > MAX_TORRENT_BYTES:
                            raise FileError(413, "Torrent file is too large")
                    data = bytes(buf)
                elif part.name == "options":
                    raw = await part.read(decode=True)
                    if len(raw) > 65536:
                        raise FileError(400, "options too large")
                    try:
                        opts = json.loads(raw.decode("utf-8"))
                    except ValueError as exc:
                        raise FileError(400, "options must be JSON") from exc
                    if not isinstance(opts, dict):
                        raise FileError(400, "options must be a JSON object")
            if data is None:
                raise FileError(400, "No .torrent file uploaded")
            return opts, data
        body = await self._read_json_body(request)
        if body.get("src_path"):
            data = await self.downloads.read_console_torrent(str(body.get("src_root", "")), str(body["src_path"]))
            return body, data
        return body, None

    async def _handle_dl_inspect(self, request: web.Request) -> web.StreamResponse:
        try:
            opts, data = await self._torrent_request(request)
            if data is None:
                raise FileError(400, "Send a .torrent file (magnets are checked once their metadata arrives)")
            info = self.downloads.inspect(data, str(opts.get("root", "")), str(opts.get("path", "")))
            return web.json_response(info, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_dl_torrent(self, request: web.Request) -> web.StreamResponse:
        try:
            opts, data = await self._torrent_request(request)
            magnet = str(opts.get("magnet", "") or "")
            if data is None and not magnet:
                raise FileError(400, "Send a .torrent file or a magnet link")
            job = await self.downloads.start_torrent(
                str(opts.get("root", "")),
                str(opts.get("path", "")),
                torrent=data,
                magnet=magnet,
                select=opts.get("select"),
                auto_extract=str(opts.get("auto_extract", "") or ""),
                delete_archive=bool(opts.get("delete_archive", False)),
            )
            return web.json_response({"job": job}, status=202, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_dl_pause(self, request: web.Request) -> web.StreamResponse:
        try:
            job = self.downloads.pause(request.match_info.get("job_id", ""))
            return web.json_response({"ok": True, "job": job}, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_dl_resume(self, request: web.Request) -> web.StreamResponse:
        try:
            job = self.downloads.resume(request.match_info.get("job_id", ""))
            return web.json_response({"ok": True, "job": job}, headers={"Cache-Control": "no-store"})
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    def _settings_payload(self) -> dict[str, Any]:
        return {"settings": self.settings.user_settings(), "downloads": self.downloads.status()}

    async def _handle_settings_get(self, _request: web.Request) -> web.StreamResponse:
        return web.json_response(self._settings_payload(), headers={"Cache-Control": "no-store"})

    async def _handle_settings_post(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            self.settings.update_user_settings(body)
        except FileError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        self.downloads.settings_changed()
        if self.jobs.inhibitor is not None:
            self.jobs.inhibitor.update(self.jobs.active_count)
        return web.json_response(self._settings_payload(), headers={"Cache-Control": "no-store"})

    @property
    def update_dir(self) -> Path:
        """Where a verified update zip waits for Decky (it reads it before uninstalling)."""
        return Path(self.settings.dir) / "update"

    async def prepare_update(self) -> dict[str, Any]:
        return await self.updater.prepare_install(self.update_dir)

    async def _handle_update_get(self, _request: web.Request) -> web.StreamResponse:
        return web.json_response(self.updater.cached_status(), headers={"Cache-Control": "no-store"})

    async def _handle_update_check(self, _request: web.Request) -> web.StreamResponse:
        status = await self.updater.check(force=True)
        return web.json_response(status, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------- steam

    @staticmethod
    def _steam_error(exc: FileError | SteamError) -> web.StreamResponse:
        return web.json_response({"error": exc.message}, status=exc.status, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _ok(data: Any, status: int = 200) -> web.StreamResponse:
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    async def _handle_steam_status(self, _request: web.Request) -> web.StreamResponse:
        status = await self.steam.status()
        status["steamgriddb"] = self.sgdb.enabled
        return self._ok(status)

    async def _handle_steam_tools(self, request: web.Request) -> web.StreamResponse:
        try:
            raw = request.query.get("appid", "0")
            return self._ok(await self.steam.compat_tools(int(raw) if raw.isdigit() else 0))
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_scan(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = await asyncio.to_thread(self.steam.scan, str(body.get("root", "")), str(body.get("path", "")))
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_shortcuts(self, _request: web.Request) -> web.StreamResponse:
        try:
            return self._ok({"shortcuts": await self.steam.list_shortcuts()})
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_shortcut(self, request: web.Request) -> web.StreamResponse:
        try:
            return self._ok({"shortcut": await self.steam.shortcut(request.match_info.get("appid", ""))})
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_add(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            info = await self.steam.add_shortcut(
                str(body.get("root", "")),
                str(body.get("path", "")),
                str(body.get("name", "")),
                str(body.get("compat_tool", "") or ""),
                move_appimage=bool(body.get("move_appimage", False)),
                clear_ld_preload=bool(body.get("clear_ld_preload", False)),
            )
            return self._ok({"ok": True, "shortcut": info})
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_cover(self, request: web.Request) -> web.StreamResponse:
        """A non-Steam shortcut's portrait cover. ``no-cache`` + an mtime ETag:
        the phone asks again each time but gets a 304 until Change cover."""
        try:
            path = await self.steam.cover_file(request.match_info.get("appid", ""))
            st = await asyncio.to_thread(path.stat)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)
        except OSError:
            return web.json_response({"error": "No cover"}, status=404, headers={"Cache-Control": "no-store"})
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if etag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
            return web.Response(status=304, headers=headers)
        ext = path.suffix.lower()
        headers["Content-Type"] = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
        data = await asyncio.to_thread(path.read_bytes)
        return web.Response(body=data, headers=headers)

    async def _handle_steam_play(self, request: web.Request) -> web.StreamResponse:
        try:
            return self._ok(await self.steam.play(request.match_info.get("appid", "")))
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_rename(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            return self._ok(await self.steam.rename(request.match_info.get("appid", ""), str(body.get("name", ""))))
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_remove(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = await self.steam.remove(
                request.match_info.get("appid", ""), delete_prefix=bool(body.get("delete_prefix", False))
            )
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_apps(self, _request: web.Request) -> web.StreamResponse:
        try:
            return self._ok({"apps": await self.steam.list_installed_apps()})
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_launch_options_get(self, request: web.Request) -> web.StreamResponse:
        try:
            app = await self.steam.get_launch_options(request.match_info.get("appid", ""))
            return self._ok({"app": app})
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_steam_launch_options_set(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            if "launch_options" not in body or not isinstance(body.get("launch_options"), str):
                raise FileError(400, "launch_options must be a string")
            res = await self.steam.set_launch_options(request.match_info.get("appid", ""), body["launch_options"])
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_install_start(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            job = await self.steam.start_install(
                str(body.get("root", "")),
                str(body.get("path", "")),
                str(body.get("name", "")),
                str(body.get("compat_tool", "") or ""),
            )
            return self._ok({"job": job}, status=202)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_install_scan(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = await self.steam.install_scan(
                str(body.get("job_id", "")),
                str(body.get("root", "") or ""),
                str(body.get("path", "") or ""),
                all_files=bool(body.get("all", False)),
            )
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_install_finish(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = await self.steam.install_finish(
                str(body.get("job_id", "")),
                str(body.get("root", "") or ""),
                str(body.get("path", "") or ""),
                path=str(body.get("exe", "") or ""),
                name=str(body.get("name", "") or ""),
            )
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_install_abort(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            res = await self.steam.install_abort(
                str(body.get("job_id", "")), delete_prefix=bool(body.get("delete_prefix", False))
            )
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_run_in_prefix(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            job = await self.steam.run_in_prefix(body.get("appid"), str(body.get("root", "")), str(body.get("path", "")))
            return self._ok({"job": job}, status=202)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    async def _handle_art_search(self, request: web.Request) -> web.StreamResponse:
        try:
            return self._ok({"games": await self.sgdb.search(request.query.get("q", ""))})
        except FileError as exc:
            return self._steam_error(exc)

    async def _handle_art_assets(self, request: web.Request) -> web.StreamResponse:
        try:
            kind = request.query.get("kind", "")
            return self._ok({"assets": await self.sgdb.assets(request.query.get("game_id", ""), kind)})
        except FileError as exc:
            return self._steam_error(exc)

    async def _handle_steam_artwork(self, request: web.Request) -> web.StreamResponse:
        """Body ``{kind, url}`` applies one SteamGridDB image; ``{game_id}``
        applies the top-rated image of every kind (``pick`` overrides some)."""
        try:
            body = await self._read_json_body(request)
            # A real non-Steam shortcut before anything is downloaded or written.
            appid = await self.steam.require_shortcut(request.match_info.get("appid", ""))
            if body.get("game_id") is not None:
                # ``pick`` {kind: url}: images chosen in the Add wizard before
                # the shortcut existed; the other kinds get the top image.
                picks = body.get("pick") if isinstance(body.get("pick"), dict) else {}
                applied: list[str] = []
                missing: list[str] = []
                failed: list[dict[str, str]] = []
                for kind in ART_KINDS:
                    if kind not in SGDB_KINDS:
                        continue
                    try:
                        url = str(picks.get(kind) or "")
                        if not url:
                            assets = await self.sgdb.assets(body.get("game_id"), kind)
                            if not assets:
                                missing.append(kind)
                                continue
                            url = assets[0]["url"]
                        data, ext = await self.sgdb.fetch_image(url)
                        await self.steam.set_artwork(appid, kind, data, ext)
                        applied.append(kind)
                    except (FileError, SteamError) as exc:
                        if exc.status == 400 and not applied and not failed:
                            raise  # the key or the game id itself is wrong
                        failed.append({"kind": kind, "error": exc.message})
                return self._ok({"ok": True, "applied": applied, "missing": missing, "failed": failed})
            kind = str(body.get("kind", ""))
            if kind not in ART_KINDS:
                raise FileError(400, "Unknown artwork kind")
            data, ext = await self.sgdb.fetch_image(str(body.get("url", "")))
            res = await self.steam.set_artwork(appid, kind, data, ext)
            return self._ok(res)
        except (FileError, SteamError) as exc:
            return self._steam_error(exc)

    @staticmethod
    async def _input_body(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception as exc:
            raise InputError(400, "Invalid JSON body") from exc
        if not isinstance(data, dict):
            raise InputError(400, "JSON object expected")
        return data

    async def _handle_input_status(self, _request: web.Request) -> web.StreamResponse:
        status = self.input.status()
        status["clipboard_tools"] = self.clipboard.cli_tools()
        return web.json_response(status, headers={"Cache-Control": "no-store"})

    async def _handle_input_text(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._input_body(request)
            text = body.get("text", "")
            if not isinstance(text, str):
                raise InputError(400, "text must be a string")
            res = await self.input.type_text(text, enter=bool(body.get("enter", False)))
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except InputError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_input_key(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._input_body(request)
            res = await self.input.press_combo(str(body.get("key", "")))
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except InputError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_input_cancel(self, _request: web.Request) -> web.StreamResponse:
        return web.json_response({"ok": True, "cancelled": self.input.cancel_typing()})

    async def _handle_input_clipboard(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._input_body(request)
            text = body.get("text", "")
            if not isinstance(text, str):
                raise InputError(400, "text must be a string")
            res = await self.clipboard.set_text(text)
            res["pasted"] = False
            if body.get("paste"):
                await asyncio.sleep(0.05)
                await self.input.press_combo("Ctrl+V")
                res["pasted"] = True
            return web.json_response(res, headers={"Cache-Control": "no-store"})
        except (InputError, ClipboardError) as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def _handle_launch_presets_list(self, _request: web.Request) -> web.StreamResponse:
        return self._ok({"presets": self.settings.launch_presets()})

    async def _handle_launch_presets_add(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await self._read_json_body(request)
            presets = self.settings.add_launch_preset(body.get("label"), body.get("value"))
            return self._ok({"ok": True, "presets": presets})
        except FileError as exc:
            return self._steam_error(exc)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400, headers={"Cache-Control": "no-store"})

    async def _handle_launch_presets_delete(self, request: web.Request) -> web.StreamResponse:
        try:
            presets = self.settings.delete_launch_preset(request.match_info.get("preset_id", ""))
            return self._ok({"ok": True, "presets": presets})
        except KeyError:
            return web.json_response({"error": "Preset not found"}, status=404, headers={"Cache-Control": "no-store"})

    async def _handle_ws_input(self, ws: web.WebSocketResponse, kind: str, msg: dict[str, Any]) -> None:
        def num(key: str) -> float:
            val = msg.get(key, 0)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val != val:
                return 0.0
            return float(val)

        try:
            if kind == "pointer":
                await self.input.move(num("dx"), num("dy"))
            elif kind == "scroll":
                await self.input.scroll(int(num("dy")), int(num("dx")))
            elif kind == "click":
                await self.input.click(str(msg.get("button", "left")))
            elif kind == "button":
                name = str(msg.get("button", "left"))
                down = bool(msg.get("down"))
                await self.input.button(name, down)
                held = self._ws_buttons.setdefault(ws, set())
                if down:
                    held.add(name)
                else:
                    held.discard(name)
        except InputError as exc:
            await ws.send_json({"type": "input_error", "error": exc.message})

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        if not is_same_origin(request):
            return web.json_response({"error": "Cross-origin WebSocket rejected"}, status=403)
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)
        try:
            await ws.send_json(
                {
                    "type": "hello",
                    "version": __version__,
                    "hostname": socket.gethostname(),
                    "clients": len(self._ws_clients),
                }
            )
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._handle_ws_text(ws, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._ws_clients.discard(ws)
            await self.telemetry.unsubscribe(ws)
            for name in self._ws_buttons.pop(ws, set()):
                try:
                    await self.input.button(name, False)
                except InputError:
                    pass
        return ws

    async def _handle_ws_text(self, ws: web.WebSocketResponse, data: str) -> None:
        if data == "ping":
            await ws.send_json({"type": "pong"})
            return
        if len(data) > 4096:
            return
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "ping":
            await ws.send_json({"type": "pong"})
        elif kind == "subscribe" and msg.get("topic") == "telemetry":

            async def push(frame: dict[str, Any], _ws: web.WebSocketResponse = ws) -> None:
                if _ws.closed:
                    raise ConnectionResetError("WebSocket closed")
                await _ws.send_json(frame)

            self.telemetry.subscribe(ws, push)
            await ws.send_json({"type": "telemetry_state", "active": True, "interval": self.telemetry.interval})
        elif kind in ("pointer", "scroll", "click", "button"):
            await self._handle_ws_input(ws, kind, msg)
        elif kind == "unsubscribe" and msg.get("topic") == "telemetry":
            await self.telemetry.unsubscribe(ws)
            await ws.send_json({"type": "telemetry_state", "active": False})

    async def close_all_clients(self) -> None:
        """Close all connected WebSocket clients promptly."""
        clients = list(self._ws_clients)
        self._ws_clients.clear()
        await self.telemetry.stop()
        if not clients:
            return
        await asyncio.gather(
            *(asyncio.wait_for(ws.close(code=4001, message=b"Session rotated"), timeout=1.0) for ws in clients),
            return_exceptions=True,
        )

    async def start(self) -> None:
        """Start listening on 0.0.0.0:<port>."""
        if self._runner is not None:
            return
        app = self.build_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "0.0.0.0", self.settings.port)
            await site.start()
        except OSError as exc:
            self.last_error = f"Failed to bind port {self.settings.port}: {exc}"
            self.running = False
            await runner.cleanup()
            self.logger.error(self.last_error)
            return

        self._runner = runner
        self._site = site
        self.running = True
        self.last_error = ""
        self.logger.info("PocketScope listening on 0.0.0.0:%s", self.settings.port)
        self._ensure_steam_cleanup(30.0)
        UpdateChecker.clear_downloads(self.update_dir)
        if self._check_updates_on_start and self.settings.data.get("check_updates", True):
            self.updater.schedule_startup_check(self._bg)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _ensure_steam_cleanup(self, delay: float = 60.0) -> None:
        if self._steam_cleanup is None or self._steam_cleanup.done():
            self._steam_cleanup = asyncio.get_running_loop().create_task(self._steam_cleanup_loop(delay))
            self._bg.add(self._steam_cleanup)
            self._steam_cleanup.add_done_callback(self._bg.discard)

    async def _steam_cleanup_loop(self, delay: float, every: float = 60.0) -> None:
        """Temporary shortcuts left by an interrupted or still-running
        Run-in-prefix. Steam may not be up yet at boot, so wait; retry while
        any is left, then stop (nothing runs while there is nothing to do)."""
        while True:
            await asyncio.sleep(delay)
            delay = every
            try:
                if await self.steam.cleanup_pending() == 0:
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best effort, retried
                self.logger.debug("Steam cleanup skipped: %s", exc)

    async def stop(self, stop_jobs: bool = True) -> None:
        """Close all WebSocket clients and clean up AppRunner within Decky unload timeout.

        ``stop_jobs=False`` (port change) keeps background jobs running."""
        if stop_jobs:
            self.shutdown_now()
            await self.jobs.shutdown(timeout=0)
            await self.downloads.close()
        for task in list(self._bg):
            task.cancel()
        self.logger.debug("Unload: closing clients")
        await self.close_all_clients()
        await self.input.close()
        self.logger.debug("Unload: stopping HTTP server")
        runner = self._runner
        self._runner = None
        self._site = None
        self.running = False
        if runner is not None:
            try:
                await asyncio.wait_for(runner.cleanup(), timeout=3.0)
            except asyncio.TimeoutError:
                self.logger.warning("PocketScope AppRunner cleanup timed out")

    def shutdown_now(self) -> None:
        """Synchronous unload step (see main._unload): aria2c gets a bounded
        (~2 s) graceful stop so its session is flushed, then the jobs are
        stopped and saved. Safe to call twice."""
        if getattr(self, "_shut_down", False):
            return
        self._shut_down = True
        self.downloads.shutdown_now()
        self.jobs.shutdown_now()

    async def restart(self, new_port: int) -> None:
        """Stop server, persist new port, and restart."""
        old_port = self.settings.port
        self.settings.set_port(new_port)
        await self.stop(stop_jobs=False)
        await self.start()
        if not self.running and old_port != self.settings.port:
            self.logger.warning("Port %s failed; keeping error reported to UI", new_port)

    async def rotate_token(self) -> dict[str, Any]:
        """Rotate pairing token/signing key and disconnect existing WebSocket clients."""
        res = self.settings.rotate_token()
        await self.close_all_clients()
        return res

    def get_state(self) -> dict[str, Any]:
        """Return current pairing & network state for Decky QAM."""
        interfaces = list_interfaces()
        ips = [item["ip"] for item in interfaces]
        selected_ip = self.settings.selected_ip
        if selected_ip not in ips:
            selected_ip = ips[0] if ips else ""

        active = self.jobs.active_jobs()
        top_job = (
            {"title": active[0]["title"], "percent": active[0]["percent"]} if len(active) == 1 else None
        )
        pair_url = f"http://{selected_ip}:{self.settings.port}/pair?t={self.settings.token}" if selected_ip else ""
        return {
            "version": __version__,
            "running": self.running,
            "error": self.last_error,
            "port": self.settings.port,
            "selected_ip": selected_ip,
            "interfaces": interfaces,
            "pair_url": pair_url,
            "pin_enabled": self.settings.pin_enabled,
            "has_pin": bool(self.settings.data.get("pin_hash")),
            "clients": len(self._ws_clients),
            "monitor_clients": self.telemetry.subscriber_count,
            "active_jobs": len(active),
            "top_job": top_job,
            "token_epoch": self.settings.token_epoch,
            "update": self.updater.cached_status(),
        }
