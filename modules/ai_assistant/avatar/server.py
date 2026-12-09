import asyncio
import re
import socket
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

try:
    import uvicorn
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles
    _SERVER_DEPS = True
except Exception:
    uvicorn = None
    FastAPI = None
    WebSocket = None
    WebSocketDisconnect = None
    FileResponse = None
    JSONResponse = None
    StaticFiles = None
    _SERVER_DEPS = False

_STYLE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")

class AvatarServer:
    def __init__(self, module_dir, state_provider, command_handler=None):
        if not _SERVER_DEPS:
            raise RuntimeError("fastapi and uvicorn are required")
        self.module_dir = Path(module_dir)
        self.static_dir = self.module_dir / "static"
        self.models_dir = self.module_dir / "models"
        self.subs_dir = self.module_dir / "subs"
        self.state_provider = state_provider
        self.command_handler = command_handler
        self.port = None
        self.error = None
        self._thread = None
        self._server = None
        self._loop = None
        self._clients = set()
        self._ready = threading.Event()
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.subs_dir.mkdir(parents=True, exist_ok=True)
        self.app = FastAPI(title="SWARM Avatar", docs_url=None, redoc_url=None,
                           lifespan=self._lifespan)
        self._setup_routes()

    @asynccontextmanager
    async def _lifespan(self, app):
        self._loop = asyncio.get_running_loop()
        self._ready.set()
        try:
            yield
        except asyncio.CancelledError:
            pass
        finally:
            self._clients.clear()

    def _setup_routes(self):
        self.app.mount("/static", StaticFiles(directory=str(self.static_dir)), name="static")
        self.app.mount("/models", StaticFiles(directory=str(self.models_dir)), name="models")

        @self.app.get("/")
        def index():
            return FileResponse(self.static_dir / "avatar.html",
                                headers={"Cache-Control": "no-store"})

        @self.app.get("/api/state")
        def state():
            try:
                payload = self.state_provider()
            except Exception as exc:
                return JSONResponse({"error": str(exc)}, status_code=500)
            return JSONResponse(payload)

        @self.app.get("/subs/{name}/style.css")
        def subtitle_style(name: str):
            if not _STYLE_NAME.match(name):
                return JSONResponse({"error": "invalid style"}, status_code=400)
            path = (self.subs_dir / name / "style.css").resolve()
            if not str(path).startswith(str(self.subs_dir.resolve())) or not path.exists():
                return JSONResponse({"error": "not found"}, status_code=404)
            return FileResponse(path, media_type="text/css",
                                headers={"Cache-Control": "no-store"})

        @self.app.websocket("/ws")
        async def websocket_endpoint(websocket: WebSocket):
            await websocket.accept()
            self._clients.add(websocket)
            try:
                await websocket.send_json({"type": "state", "state": self._safe_state()})
                while True:
                    try:
                        data = await websocket.receive_json()
                    except WebSocketDisconnect:
                        break
                    except Exception:
                        break
                    if not isinstance(data, dict):
                        continue
                    if data.get("type") == "ping":
                        await websocket.send_json({"type": "pong"})
                    elif data.get("type") == "window" and self.command_handler:
                        try:
                            self.command_handler(data)
                        except Exception:
                            pass
            except WebSocketDisconnect:
                pass
            except Exception:
                pass
            finally:
                self._clients.discard(websocket)

    def _safe_state(self):
        try:
            return self.state_provider()
        except Exception as exc:
            return {"error": str(exc)}

    def is_running(self):
        return bool(self._thread and self._thread.is_alive())

    @property
    def client_count(self):
        return len(self._clients)

    def start(self):
        if self.is_running():
            return self.port
        self.error = None
        self._ready.clear()
        self.port = self._free_port()
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self._server = uvicorn.Server(config)
        def run():
            try:
                self._server.run()
            except Exception as exc:
                self.error = str(exc)
        self._thread = threading.Thread(target=run, daemon=True,
                                        name="swarm-avatar-server")
        self._thread.start()
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if self._ready.wait(timeout=0.1):
                break
            if not self._thread.is_alive():
                break
        if not self._ready.is_set():
            self.error = self.error or "server did not start"
        return self.port

    def stop(self):
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=4.0)
        self._thread = None
        self._server = None
        self._loop = None
        self._clients.clear()

    def broadcast(self, payload):
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast(payload), loop)
        except Exception:
            pass

    async def _broadcast(self, payload):
        dead = []
        for client in list(self._clients):
            try:
                await client.send_json(payload)
            except Exception:
                dead.append(client)
        for client in dead:
            self._clients.discard(client)

    @staticmethod
    def _free_port():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]
        finally:
            sock.close()