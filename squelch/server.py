"""
Local web server: REST for commands, one WebSocket for events, static page.

Security: any website open in the user's browser can send requests to
localhost, so every API call and the WebSocket must carry the per-launch token
and pass Host/Origin checks (which also defeats DNS rebinding). The page
itself is served without the token; it contains no data.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from . import capture, export
from .events import EventBus
from .session import MeetingError, MeetingManager

log = logging.getLogger("squelch.server")

WEB_DIR = Path(str(resources.files("squelch") / "web"))


def _allowed_hosts(port: int) -> set[str]:
    return {f"127.0.0.1:{port}", f"localhost:{port}"}


class Guard(BaseHTTPMiddleware):
    def __init__(self, app, token: str, port: int):
        super().__init__(app)
        self.token = token
        self.hosts = _allowed_hosts(port)
        self.origins = {f"http://{h}" for h in self.hosts}

    async def dispatch(self, request: Request, call_next):
        if request.headers.get("host", "") not in self.hosts:
            return PlainTextResponse("Bad host", status_code=403)
        origin = request.headers.get("origin")
        if origin is not None and origin not in self.origins:
            return PlainTextResponse("Bad origin", status_code=403)
        if request.url.path.startswith("/api/"):
            supplied = request.headers.get("x-squelch-token", "")
            if not hmac.compare_digest(supplied, self.token):
                return JSONResponse({"detail": "Missing or wrong token"}, status_code=401)
        return await call_next(request)


def create_app(manager: MeetingManager, bus: EventBus, token: str, port: int) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bus.bind(asyncio.get_running_loop())
        manager.startup()
        yield
        await manager.shutdown()

    app = FastAPI(title="Squelch", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(Guard, token=token, port=port)
    store = manager.store
    cfg = manager.cfg

    def err(e: Exception, code: int = 400):
        raise HTTPException(status_code=code, detail=str(e))

    # ------------------------------------------------------------ page
    @app.get("/")
    async def index():
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/static/{name}")
    async def static(name: str):
        path = (WEB_DIR / name).resolve()
        if path.parent != WEB_DIR.resolve() or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-store"})

    # ----------------------------------------------------------- state
    @app.get("/api/state")
    async def state():
        return manager.state()

    @app.get("/api/devices")
    async def devices():
        return {"devices": await asyncio.to_thread(capture.list_devices)}

    @app.get("/api/settings")
    async def get_settings():
        return {"settings": cfg.to_dict(), "ollama_models": await manager.llm.ollama_models()}

    @app.put("/api/settings")
    async def put_settings(data: dict = Body(...)):
        before = (cfg.asr.language, cfg.asr.chunk_ms)
        cfg.update(data)
        cfg.save()
        if manager.meeting is None and (cfg.asr.language, cfg.asr.chunk_ms) != before:
            manager.asr.load(cfg.asr.language, cfg.asr.chunk_ms)
        return {"settings": cfg.to_dict()}

    # -------------------------------------------------------- meetings
    @app.get("/api/meetings")
    async def list_meetings():
        return {"meetings": store.meetings()}

    @app.post("/api/meetings")
    async def start(data: dict = Body(default={})):
        try:
            m = await manager.start_meeting(data.get("title", ""), data.get("language"),
                                            bool(data.get("cloud_allowed", False)))
        except MeetingError as e:
            err(e, 409)
        return {"meeting": m}

    @app.post("/api/meetings/current/stop")
    async def stop():
        try:
            m = await manager.stop_meeting()
        except MeetingError as e:
            err(e, 409)
        return {"meeting": m}

    @app.get("/api/meetings/{meeting_id}")
    async def get_meeting(meeting_id: int):
        m = store.meeting(meeting_id)
        if m is None:
            raise HTTPException(404)
        return {
            "meeting": m,
            "segments": store.segments(meeting_id),
            "cards": store.cards(meeting_id),
            "live": manager.meeting is not None and manager.meeting["id"] == meeting_id,
        }

    @app.patch("/api/meetings/{meeting_id}")
    async def patch_meeting(meeting_id: int, data: dict = Body(...)):
        fields = {k: data[k] for k in ("title", "notes", "cloud_allowed") if k in data}
        try:
            return {"meeting": manager.update_meeting(meeting_id, **fields)}
        except MeetingError as e:
            err(e, 404)

    @app.post("/api/meetings/{meeting_id}/ask")
    async def ask(meeting_id: int, data: dict = Body(...)):
        q = str(data.get("question", "")).strip()
        if not q:
            err(ValueError("Empty question"))
        try:
            return {"card": manager.ask(meeting_id, q)}
        except MeetingError as e:
            err(e, 404)

    @app.post("/api/meetings/{meeting_id}/summarize")
    async def summarize(meeting_id: int):
        try:
            manager.request_summary(meeting_id)
        except MeetingError as e:
            err(e, 404)
        return {"ok": True}

    @app.post("/api/meetings/{meeting_id}/refine")
    async def refine(meeting_id: int):
        try:
            manager.request_refine(meeting_id)
        except MeetingError as e:
            err(e, 409)
        return {"ok": True}

    @app.post("/api/meetings/{meeting_id}/refine/cancel")
    async def cancel_refine(meeting_id: int):
        return {"cancelled": manager.cancel_refine(meeting_id)}

    @app.get("/api/meetings/{meeting_id}/export")
    async def get_export(meeting_id: int):
        m = store.meeting(meeting_id)
        if m is None:
            raise HTTPException(404)
        text = export.render(m, store.segments(meeting_id), store.cards(meeting_id))
        return Response(text, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{export.filename(m)}"'})

    @app.patch("/api/segments/{segment_id}")
    async def patch_segment(segment_id: int, data: dict = Body(...)):
        try:
            return {"segment": manager.edit_segment(segment_id, str(data.get("text", "")))}
        except MeetingError as e:
            err(e, 404)

    @app.patch("/api/cards/{card_id}")
    async def patch_card(card_id: int, data: dict = Body(...)):
        fields = {k: data[k] for k in ("state",) if k in data}
        if fields.get("state") not in (None, "new", "accepted", "dismissed"):
            err(ValueError("Bad state"))
        try:
            return {"card": manager.update_card(card_id, **fields)}
        except MeetingError as e:
            err(e, 404)

    # -------------------------------------------------------- websocket
    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        # Middleware does not run for websockets: check here.
        hosts = _allowed_hosts(port)
        origin = websocket.headers.get("origin")
        if (websocket.headers.get("host", "") not in hosts
                or (origin is not None and origin not in {f"http://{h}" for h in hosts})
                or not hmac.compare_digest(websocket.query_params.get("token", ""), token)):
            await websocket.close(code=4403)
            return
        await websocket.accept()
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)

        def push(ev: dict) -> None:
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:  # slow client: drop meters/partials rather than block the bus
                pass

        unsubscribe = bus.subscribe(push)
        try:
            await websocket.send_json({"type": "hello", "state": manager.state()})
            sender = asyncio.create_task(_send_loop(websocket, q))
            while True:
                await websocket.receive_text()  # keep-alive pings from the page; no commands over WS
        except WebSocketDisconnect:
            pass
        finally:
            unsubscribe()
            if "sender" in locals():
                sender.cancel()

    return app


async def _send_loop(websocket: WebSocket, q: asyncio.Queue) -> None:
    try:
        while True:
            ev = await q.get()
            await websocket.send_json(ev)
    except Exception:
        pass
