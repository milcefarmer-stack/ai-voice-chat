"""FastAPI 入口:WS 会话(/ws)+ 兼容 REST(/api/*)+ 静态托管 + uvicorn 启动。

运行:uv run python -m voice_chat.main(读取项目根 .env)
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

from dotenv import load_dotenv
from fastapi import Body, FastAPI, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from .compat import CompatApi
from .history import HistoryStore
from .services import MiliEngine, SherpaEngine
from .session import VoiceChatSession
from .settings import PROJECT_ROOT, Settings
from .soul import SOULS_DIR

load_dotenv(PROJECT_ROOT / ".env")

FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"
VENDOR_DIR = PROJECT_ROOT / "public" / "vendor"


def create_app(
    settings: Settings | None = None,
    *,
    engine: SherpaEngine | None = None,
    tts_engine: MiliEngine | None = None,
    store: HistoryStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    own_engine = engine is None
    engine = engine or SherpaEngine(settings)
    own_tts_engine = tts_engine is None
    tts_engine = tts_engine or MiliEngine(settings.mili_tts)
    store = store or HistoryStore()
    compat = CompatApi(settings, engine, tts_engine, store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 模型加载放在启动阶段,首请求无冷启动;测试注入的假引擎不初始化
        if own_engine:
            engine.initialize()
            engine.warmup()
        if own_tts_engine:
            tts_engine.initialize()
            if tts_engine.ready:
                tts_engine.warmup(settings.mili_tts.warmup_text)
        try:
            yield
        finally:
            if own_tts_engine:
                tts_engine.close()

    app = FastAPI(title="ai-voice-chat (pipecat)", lifespan=lifespan)
    app.state.souls_dir = SOULS_DIR

    @app.middleware("http")
    async def _no_store_frontend(request, call_next):
        response = await call_next(request)
        # 本地前端会频繁重建,桌面壳必须每次都拿最新产物(vendor 大文件照旧可缓存)
        if not request.url.path.startswith("/vendor/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ---------- 语音会话 ----------
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        session = VoiceChatSession(settings, engine, tts_engine)
        try:
            await session.run(ws)
        except WebSocketDisconnect:
            pass

    # ---------- 兼容 REST(skill 脚本依赖,行为与旧版一致) ----------
    @app.get("/api/config")
    def api_config() -> dict:
        return compat.config_payload()

    @app.post("/api/asr")
    async def api_asr(file: UploadFile) -> object:
        return await compat.asr(file)

    @app.post("/api/tts")
    async def api_tts(body: Annotated[dict, Body()] = None) -> object:
        return await compat.tts(body or {})

    @app.get("/api/history")
    def api_history_list() -> dict:
        return compat.history_list()

    @app.get("/api/history/{session_id}")
    def api_history_get(session_id: str) -> dict:
        return compat.history_get(session_id)

    @app.post("/api/history")
    def api_history_save(body: Annotated[dict, Body()] = None) -> dict:
        return compat.history_save(body or {})

    @app.delete("/api/history/{session_id}")
    def api_history_delete(session_id: str) -> dict:
        return compat.history_delete(session_id)

    @app.post("/api/client-log")
    def api_client_log(body: Annotated[dict, Body()] = None) -> dict:
        return compat.client_log(body or {})

    @app.post("/api/summary")
    def api_summary(body: Annotated[dict, Body()] = None) -> object:
        return compat.summarize(body or {})

    @app.get("/api/souls")
    def api_souls_list() -> object:
        return compat.souls_list()

    @app.put("/api/souls/active")
    def api_souls_set_active(body: Annotated[dict, Body()] = None) -> object:
        return compat.soul_set_active(body or {})

    @app.put("/api/souls/{name}")
    def api_soul_save(name: str, body: Annotated[dict, Body()] = None) -> object:
        return compat.soul_save(name, body or {})

    @app.delete("/api/souls/{name}")
    def api_soul_delete(name: str) -> object:
        return compat.soul_delete(name)

    # ---------- 静态托管(前端构建产物 + VAD/ONNX vendor 资源) ----------
    if VENDOR_DIR.is_dir():
        app.mount("/vendor", StaticFiles(directory=VENDOR_DIR), name="vendor")
    if FRONTEND_DIST.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="web")

    return app


def main() -> None:
    import uvicorn  # noqa: PLC0415

    settings = Settings.from_env()
    app = create_app(settings)
    uvicorn.run(app, host="127.0.0.1", port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
