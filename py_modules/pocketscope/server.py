"""Embedded aiohttp LAN HTTP + WebSocket server for PocketScope."""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import socket
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from . import __version__
from .auth import PinRateLimiter, SessionSigner, SettingsStore, is_same_origin
from .net import list_interfaces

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
  body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0d1117; color:#e6edf3; display:grid; place-items:center; min-height:100vh; padding:20px; }
  .card { width:100%; max-width:340px; background:#161b22; border:1px solid #30363d; border-radius:16px; padding:24px; box-sizing:border-box; }
  h1 { margin:0 0 8px; font-size:20px; }
  p { margin:0 0 18px; color:#8b949e; font-size:14px; line-height:1.4; }
  input { width:100%; box-sizing:border-box; font-size:24px; letter-spacing:8px; text-align:center; padding:12px; border-radius:10px; border:1px solid #30363d; background:#0d1117; color:#e6edf3; }
  button { margin-top:14px; width:100%; padding:12px; border:0; border-radius:10px; background:#2f81f7; color:#fff; font-weight:600; font-size:15px; cursor:pointer; }
  .err { margin-top:12px; color:#f85149; font-size:13px; min-height:18px; }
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
  body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0d1117; color:#e6edf3; display:grid; place-items:center; min-height:100vh; padding:24px; }
  .card { max-width:360px; background:#161b22; border:1px solid #30363d; border-radius:16px; padding:24px; text-align:center; }
  h1 { margin:0 0 10px; font-size:20px; }
  p { margin:0; color:#8b949e; font-size:14px; line-height:1.5; }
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
    ) -> None:
        self.settings = settings
        self.pwa_dir = Path(pwa_dir)
        self.logger = logger or logging.getLogger("pocketscope")
        self.rate_limiter = PinRateLimiter(max_attempts=5, window_seconds=60.0)
        self._ws_clients: set[web.WebSocketResponse] = set()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.running = False
        self.last_error = ""

    def build_app(self) -> web.Application:
        """Create configured aiohttp Application (usable by tests too)."""
        app = web.Application(middlewares=[self._auth_middleware])
        app.router.add_get("/pair", self._handle_pair)
        app.router.add_get("/login", self._handle_login)
        app.router.add_post("/api/pair/pin", self._handle_pin_pair)
        app.router.add_get("/manifest.json", self._handle_manifest)
        app.router.add_get("/icon.svg", self._handle_icon)

        app.router.add_get("/", self._handle_index)
        app.router.add_get("/static/{filename}", self._handle_static)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_post("/api/auth/logout", self._handle_logout)
        app.router.add_get("/ws", self._handle_ws)
        return app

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
            samesite="Strict",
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

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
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
                if msg.type == WSMsgType.TEXT and msg.data == "ping":
                    await ws.send_json({"type": "pong"})
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._ws_clients.discard(ws)
        return ws

    async def close_all_clients(self) -> None:
        """Close all connected WebSocket clients promptly."""
        clients = list(self._ws_clients)
        self._ws_clients.clear()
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

    async def stop(self) -> None:
        """Close all WebSocket clients and clean up AppRunner within Decky unload timeout."""
        await self.close_all_clients()
        runner = self._runner
        self._runner = None
        self._site = None
        self.running = False
        if runner is not None:
            try:
                await asyncio.wait_for(runner.cleanup(), timeout=3.0)
            except asyncio.TimeoutError:
                self.logger.warning("PocketScope AppRunner cleanup timed out")

    async def restart(self, new_port: int) -> None:
        """Stop server, persist new port, and restart."""
        old_port = self.settings.port
        self.settings.set_port(new_port)
        await self.stop()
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
            "token_epoch": self.settings.token_epoch,
        }
