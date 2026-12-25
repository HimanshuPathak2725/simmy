"""WebSocket sessions and an owner-only local control channel.

POSIX uses a unix socket in ~/.simmy (0700). Windows has no asyncio unix
server, so there the control channel is a loopback TCP port; its port and a
random per-run token go to ~/.simmy/control-<port>.json, protected by the
user profile's ACLs, and every request must carry that token.
"""

import asyncio
import hmac
import json
import logging
import os
import secrets
import struct
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from websockets.asyncio.server import serve as listen
from websockets.exceptions import ConnectionClosed, InvalidMessage, InvalidUpgrade

from ..config import Config
from .dispatch import DryRunOnly
from .session import Session

UI_HTML_PATH = Path(__file__).resolve().parent.parent / "ui" / "simmy_glass.html"


def is_private_group(gid: int) -> bool:
    """True when group `gid` can hold nobody but this user: it is this user's
    primary group, no other account has it as its primary group, and it lists
    no other member. False when any of that is unknown."""
    try:
        import grp
        import pwd

        me = pwd.getpwuid(os.getuid())
        members = grp.getgrgid(gid).gr_mem
        shared = any(p.pw_gid == gid and p.pw_uid != me.pw_uid for p in pwd.getpwall())
    except (ImportError, AttributeError, KeyError, OSError):
        return False
    return me.pw_gid == gid and not shared and all(name == me.pw_name for name in members)


def socket_path(port):
    directory = Path.home() / ".simmy"
    if sys.platform == "win32":
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"control-{port}.json"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    others_can_write = info.st_mode & 0o002 or (info.st_mode & 0o020 and not is_private_group(info.st_gid))
    if info.st_uid == os.getuid() and info.st_mode & 0o077 and not others_can_write:
        # Made earlier under the default umask (022, or 002 with a group only
        # this user is in): others could read it but never write to it, so
        # nothing can have been planted and tightening is safe.
        directory.chmod(0o700)
        info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("~/.simmy must be private (0700)")
    return directory / f"control-{port}.sock"


class Hub:
    def __init__(self, cfg, undo_stack=None, vfs_store=None):
        self.cfg = cfg
        self.sessions = set()
        self.undo_stack = undo_stack
        self.vfs_store = vfs_store

    async def websocket(self, ws):
        if ws.request.path != "/v1/session":
            await ws.close(1008, "expected /v1/session")
            return
        s = Session(self.cfg, ws, undo_stack=self.undo_stack, vfs_store=self.vfs_store)
        try:
            raw = await asyncio.wait_for(ws.recv(), 10)
            if not isinstance(raw, str):
                raise ValueError
            first = json.loads(raw)
            if not isinstance(first["data"], dict):
                raise ValueError
            if first["type"] != "session.create":
                raise ValueError
            await s.create(first["data"])
            self.sessions.add(s)
            async for msg in ws:
                try:
                    await s.receive(msg)
                except DryRunOnly as exc:
                    await s.emit("error", code="dry_run_only", message=str(exc))
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    RecursionError,
                    OverflowError,
                    SyntaxError,
                    struct.error,
                    OSError,
                ):
                    await s.emit(
                        "error",
                        code="bad_event",
                        message="Invalid event or busy session",
                    )
        except (ValueError, TypeError, KeyError, IndexError, RecursionError, TimeoutError):
            await ws.close(1008, "invalid session.create or missing consent")
        except ConnectionClosed:
            pass
        finally:
            self.sessions.discard(s)
            await s.close()

    async def control(self, reader, writer, *, token=None):
        try:
            req = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if token is not None:  # Windows loopback port: anyone local can connect
                presented = req.pop("token", None) if isinstance(req, dict) else None
                if not isinstance(presented, str) or not hmac.compare_digest(presented, token):
                    raise ValueError("unauthorized")
            if not self.sessions:
                result = {"offline": True}
            elif len(self.sessions) > 1:
                raise ValueError("connect only one app for MCP control")
            else:
                result = {"value": await next(iter(self.sessions)).call(**req)}
        except ValueError as exc:
            result = {"error": str(exc)}
        except Exception:
            result = {"error": "control request failed"}
        try:
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()


class _WindowsControl:
    """Loopback control server plus its endpoint file, removed on exit."""

    def __init__(self, server, path):
        self.server = server
        self.path = path

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.path.unlink(missing_ok=True)
        self.server.close()
        await self.server.wait_closed()
        return False


async def _start_windows_control(hub, path):
    token = secrets.token_hex(32)
    server = await asyncio.start_server(lambda r, w: hub.control(r, w, token=token), "127.0.0.1", 0, limit=256 << 10)
    path = Path(path)
    tmp = None
    try:
        fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        tmp = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"port": server.sockets[0].getsockname()[1], "token": token}))
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        server.close()
        await server.wait_closed()
        raise
    return _WindowsControl(server, path)


class _ProbeFilter(logging.Filter):
    """Drop websockets' "opening handshake failed" traceback when the peer was
    only checking the port: the macOS app connects and closes to see whether a
    brain is listening, and plain HTTP clients send `Connection: close`. Any
    other handshake failure keeps its traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage() != "opening handshake failed" or not record.exc_info:
            return True
        exc = record.exc_info[1]
        probe = isinstance(exc, InvalidUpgrade) or (
            isinstance(exc, InvalidMessage) and isinstance(exc.__cause__, EOFError)
        )
        return not probe


def ws_logger() -> logging.Logger:
    log = logging.getLogger("simmy.server.ws")
    if not any(isinstance(f, _ProbeFilter) for f in log.filters):
        log.addFilter(_ProbeFilter())
    return log


async def serve(host, port, cfg):
    hub = Hub(cfg)
    path = socket_path(port)
    async with listen(hub.websocket, host, port, max_size=8 << 20, origins=[None], logger=ws_logger()):
        if sys.platform == "win32":
            control = await _start_windows_control(hub, path)
        else:
            control = await asyncio.start_unix_server(hub.control, path)
        async with control:
            await asyncio.Future()


def _is_loopback_client(conn) -> bool:
    """True when the ASGI HTTP/WebSocket peer is on loopback (or Starlette TestClient)."""
    client = getattr(conn, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    if host is None or host in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_allowed_ui_origin(origin: str | None, host_header: str | None) -> bool:
    """Allow omitted Origin (non-browser/TestClient) or same-port loopback http Origin."""
    if origin is None:
        return True
    cleaned = origin.strip()
    if not cleaned or cleaned.lower() == "null":
        return False
    parsed = urlsplit(cleaned)
    if parsed.scheme != "http":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.hostname not in ("127.0.0.1", "localhost"):
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    try:
        origin_port = parsed.port
    except ValueError:
        return False
    if host_header:
        try:
            host_parsed = urlsplit(f"http://{host_header.strip()}")
            host_port = host_parsed.port
        except ValueError:
            return False
        if host_port is not None and origin_port != host_port:
            return False
    return True


class _StarletteWebSocketAdapter:
    """Adapt Starlette's WebSocket to the websockets interface Hub.websocket expects."""

    def __init__(self, ws):
        self._ws = ws
        self._closed = False
        self.request = SimpleNamespace(path=ws.url.path)

    async def recv(self):
        from starlette.websockets import WebSocketDisconnect

        try:
            msg = await self._ws.receive()
        except WebSocketDisconnect as exc:
            raise ConnectionClosed(None, None) from exc
        if msg.get("type") == "websocket.disconnect":
            raise ConnectionClosed(None, None)
        if msg.get("text") is not None:
            return msg["text"]
        return msg.get("bytes", b"")

    async def send(self, data):
        from starlette.websockets import WebSocketDisconnect

        try:
            if isinstance(data, (bytes, bytearray, memoryview)):
                await self._ws.send_bytes(bytes(data))
            else:
                await self._ws.send_text(str(data))
        except (WebSocketDisconnect, RuntimeError) as exc:
            raise ConnectionClosed(None, None) from exc

    async def close(self, code: int = 1000, reason: str = ""):
        if self._closed:
            return
        self._closed = True
        try:
            await self._ws.close(code=code, reason=reason)
        except Exception:
            pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except ConnectionClosed as exc:
            raise StopAsyncIteration from exc


def create_app(cfg=None, *, hub=None, ui_ws_handler=None):
    """Create the loopback ASGI app exposing /v1/session, /v1/control, /health, /ui, and /ui/ws."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse
    from starlette.routing import Route, WebSocketRoute
    from starlette.websockets import WebSocket

    active_hub = hub if hub is not None else Hub(cfg if cfg is not None else Config())

    async def health(_request: Request):
        return JSONResponse(
            {
                "ok": True,
                "sessions": len(active_hub.sessions),
                "provider": active_hub.cfg.provider,
                "decider": active_hub.cfg.decider,
            }
        )

    async def control_http(request: Request):
        if not _is_loopback_client(request):
            return JSONResponse({"error": "loopback only"}, status_code=403)
        try:
            req = await request.json()
            if not isinstance(req, dict):
                raise ValueError("control payload must be a JSON object")
            token = getattr(request.app.state, "control_token", None)
            if token is not None:
                presented = req.pop("token", None)
                if not isinstance(presented, str) or not hmac.compare_digest(presented, token):
                    return JSONResponse({"error": "unauthorized"}, status_code=403)
            if not active_hub.sessions:
                result = {"offline": True}
            elif len(active_hub.sessions) > 1:
                raise ValueError("connect only one app for MCP control")
            else:
                result = {"value": await next(iter(active_hub.sessions)).call(**req)}
        except ValueError as exc:
            result = {"error": str(exc)}
        except Exception:
            result = {"error": "control request failed"}
        return JSONResponse(result)

    async def ui_page(request: Request):
        if not _is_loopback_client(request):
            return HTMLResponse("Forbidden", status_code=403, headers={"Cache-Control": "no-store"})
        if not UI_HTML_PATH.is_file():
            return HTMLResponse(
                "<!doctype html><html><body>Simmy UI asset missing.</body></html>",
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        html = UI_HTML_PATH.read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    async def session_ws(ws: WebSocket):
        if not _is_loopback_client(ws):
            await ws.close(code=1008, reason="loopback only")
            return
        if ws.headers.get("origin") is not None:
            await ws.close(code=1008, reason="browser origins forbidden")
            return
        await ws.accept()
        adapter = _StarletteWebSocketAdapter(ws)
        await active_hub.websocket(adapter)

    async def ui_ws(ws: WebSocket):
        if not _is_loopback_client(ws):
            await ws.close(code=1008, reason="loopback only")
            return
        if not _is_allowed_ui_origin(ws.headers.get("origin"), ws.headers.get("host")):
            await ws.close(code=1008, reason="forbidden origin")
            return
        expected_token = getattr(ws.app.state, "ui_ws_token", None)
        if expected_token is not None:
            presented = ws.query_params.get("token")
            if not isinstance(presented, str) or not hmac.compare_digest(presented, expected_token):
                await ws.close(code=1008, reason="unauthorized")
                return
        handler = getattr(ws.app.state, "ui_ws_handler", None)
        if handler is None:
            await ws.accept()
            await ws.close(code=1008, reason="UI host not attached")
            return
        await handler(ws)

    app = Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/v1/control", control_http, methods=["POST"]),
            Route("/ui", ui_page, methods=["GET"]),
            WebSocketRoute("/v1/session", session_ws),
            WebSocketRoute("/ui/ws", ui_ws),
        ]
    )
    app.state.hub = active_hub
    app.state.cfg = active_hub.cfg
    app.state.ui_ws_handler = ui_ws_handler
    app.state.ui_ws_token = None
    app.state.control_token = secrets.token_urlsafe(24)
    return app
