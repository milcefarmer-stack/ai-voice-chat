"""兼容 REST:skill 脚本(speak.ps1 / listen.py)与页面状态栏依赖的三个旧接口。

行为与旧 Node 版逐一对应,脚本零改动。历史会话接口也在这层提供(与旧版同构)。
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from loguru import logger

from .history import HistoryStore
from .services import (
    SherpaEngine,
    _audio8_tokens,
    audio8_health,
    effective_stt_provider,
    effective_tts_provider,
    mili_voices,
)
from .services.sherpa_engine import _decode_wav, _f32_to_pcm16
from .settings import PROJECT_ROOT, Settings, clamp_speed
from .soul import (
    SoulError,
    active_name,
    delete_soul,
    list_souls,
    save_soul,
    set_active,
)
from .summary import SummaryError, summarize_conversation

# 前端(浏览器/桌面壳)上报的排查日志落盘位置;测试可用 monkeypatch 替换
LOG_DIR = PROJECT_ROOT / "logs"
CLIENT_LOG_MAX_BYTES = 2 * 1024 * 1024


class CompatApi:
    """无状态处理器;FastAPI 路由只做参数搬运。"""

    def __init__(
        self, settings: Settings, engine: SherpaEngine, tts_engine, store: HistoryStore
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._tts_engine = tts_engine
        self._store = store

    # ---------- /api/config ----------

    def config_payload(self) -> dict:
        s, engine, tts_engine = self._settings, self._engine, self._tts_engine
        stt_provider = effective_stt_provider(s, engine)
        tts_provider = effective_tts_provider(s, tts_engine)
        if tts_provider == "audio8":
            if s.tts.audio8_mode == "onnx01b":
                tts_local_ready, tts_local_error, tts_sr = self._audio8_onnx_health(
                    s.tts.audio8_url
                )
            else:
                ok, err = audio8_health(s.tts.audio8_url)
                tts_local_ready, tts_local_error = ok, (err or None)
                tts_sr = 0
                if ok:
                    try:
                        with httpx.Client(timeout=2.0) as client:
                            tts_sr = int(
                                client.get(f"{s.tts.audio8_url}/health")
                                .json()
                                .get("sample_rate")
                                or 0
                            )
                    except Exception:  # noqa: BLE001
                        tts_sr = 0
        else:
            tts_local_ready, tts_local_error, tts_sr = (
                tts_engine.ready,
                tts_engine.error,
                tts_engine.sample_rate,
            )
        return {
            "baseUrl": s.llm.base_url,
            "model": s.llm.model,
            "hasKey": bool(s.llm.api_key),
            "useOllama": not s.llm.api_key,
            "asrProvider": stt_provider,
            "asrModel": s.asr.model,
            "asrLocalReady": engine.asr_ready,
            "asrLocalError": engine.status.asr_error,
            "ttsAvailable": tts_provider != "none",
            "ttsProvider": tts_provider,
            "ttsLocalReady": tts_local_ready,
            "ttsLocalError": tts_local_error,
            "ttsSampleRate": tts_sr or None,
            "ttsModel": "mili-tts" if tts_provider == "local-mili" else s.tts.model,
            "ttsVoice": s.mili_tts.voice if tts_provider == "local-mili" else s.tts.voice,
            "ttsVoices": mili_voices(tts_engine) if tts_provider == "local-mili" else [],
        }

    def _audio8_onnx_health(self, url: str) -> tuple[bool, str | None, int]:
        try:
            with httpx.Client(timeout=2.0) as client:
                resp = client.get(f"{url}/api/health")
            if resp.status_code == 200:
                return True, None, 44100
            return False, f"HTTP {resp.status_code}", 0
        except Exception as e:  # noqa: BLE001
            return False, str(e), 0

    # ---------- /api/client-log ----------

    def client_log(self, body: dict[str, Any]) -> dict:
        """接收前端上报的排查日志,追加写入 logs/frontend.log(超过 2MB 轮转一份 .1)。"""
        entries = body.get("entries")
        if not isinstance(entries, list) or not entries:
            return {"ok": False, "written": 0}
        log_dir = Path(LOG_DIR)
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / "frontend.log"
        try:
            if path.exists() and path.stat().st_size > CLIENT_LOG_MAX_BYTES:
                path.replace(path.with_suffix(".log.1"))
        except OSError as e:  # noqa: BLE001
            logger.warning(f"[client-log] 轮转失败:{e}")
        lines: list[str] = []
        for e in entries[:200]:
            if not isinstance(e, dict):
                continue
            ts = str(e.get("ts") or "")[:32]
            level = str(e.get("level") or "info").upper()[:5]
            msg = str(e.get("msg") or "")[:800]
            lines.append(f"{ts} {level:<5} {msg}\n")
        if not lines:
            return {"ok": False, "written": 0}
        try:
            with path.open("a", encoding="utf-8") as f:
                f.writelines(lines)
        except OSError as e:  # noqa: BLE001
            logger.warning(f"[client-log] 写入失败:{e}")
            return {"ok": False, "written": 0}
        return {"ok": True, "written": len(lines)}

    # ---------- /api/asr ----------

    async def asr(self, file: UploadFile) -> JSONResponse:
        wav = await file.read()
        choice = effective_stt_provider(self._settings, self._engine)
        if choice == "local-sherpa":
            try:
                text = await asyncio.to_thread(self._engine.transcribe_wav, wav)
                return JSONResponse({"text": text})
            except Exception as e:  # noqa: BLE001
                if not self._settings.cloud_asr_available:
                    raise HTTPException(status_code=502, detail=f"本地识别失败:{e}") from e
                logger.warning(f"[asr] 本地识别失败,回退云端:{e}")
        if not self._settings.cloud_asr_available:
            raise HTTPException(status_code=500, detail="本地 ASR 未就绪且未配置云端")
        cfg = self._settings.asr
        try:
            async with httpx.AsyncClient(timeout=cfg.timeout_ms / 1000) as client:
                resp = await client.post(
                    f"{cfg.base_url}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {cfg.api_key}"},
                    files={"file": ("audio.wav", wav, "audio/wav")},
                    data={"model": cfg.model},
                )
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=resp.status_code,
                    detail=f"语音识别返回 {resp.status_code}: {resp.text[:300]}",
                )
            return JSONResponse({"text": (resp.json().get("text") or "").strip()})
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"语音识别请求失败:{e}") from e

    # ---------- /api/tts ----------

    async def tts(self, body: dict[str, Any]) -> Response:
        text = (body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="缺少文本")
        want_stream = body.get("stream") is True
        fmt = body.get("format")
        fmt = fmt if fmt in ("mp3", "wav", "pcm") else ("pcm" if want_stream else "mp3")
        speed = clamp_speed(body.get("speed", self._settings.tts.speed))
        choice = effective_tts_provider(self._settings, self._tts_engine)

        if choice == "local-mili":
            if want_stream or fmt == "pcm":
                async def pcm_stream():
                    """chunked 流式:每合成一块 16bit PCM 就发一块。"""
                    async for chunk in self._tts_engine.generate_stream(text, speed=speed):
                        if chunk:
                            yield chunk

                return StreamingResponse(
                    pcm_stream(),
                    media_type="application/octet-stream",
                    headers={
                        "X-PCM-Sample-Rate": str(self._tts_engine.sample_rate),
                        "Cache-Control": "no-store",
                        "X-Accel-Buffering": "no",
                    },
                )
            # 非流式:本地引擎无 mp3 编码器,mp3 请求也回 WAV(旧版行为)
            wav = await asyncio.to_thread(self._tts_engine.synthesize_wav, text, speed=speed)
            return Response(
                content=wav, media_type="audio/wav", headers={"Cache-Control": "no-store"}
            )

        if choice == "audio8":
            url = self._settings.tts.audio8_url
            mode = self._settings.tts.audio8_mode
            if mode == "onnx01b":
                return await self._tts_audio8_onnx01b(url, text, speed, want_stream, fmt)
            try:
                async with httpx.AsyncClient(timeout=180) as client:
                    resp = await client.post(
                        f"{url}/tts", json={"text": text[:300], "speed": speed}
                    )
                if resp.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Audio8 TTS 返回 {resp.status_code}: {resp.text[:200]}",
                    )
                sr = int(resp.headers.get("X-Sample-Rate") or 24000)
            except HTTPException:
                raise
            except Exception as e:  # noqa: BLE001
                raise HTTPException(
                    status_code=502, detail=f"Audio8 TTS 服务不可用({url}):{e}"
                ) from e
            if want_stream or fmt == "pcm":
                samples, _rate = _decode_wav(resp.content)
                return Response(
                    content=_f32_to_pcm16(samples),
                    media_type="application/octet-stream",
                    headers={"X-PCM-Sample-Rate": str(sr), "Cache-Control": "no-store"},
                )
            return Response(
                content=resp.content,
                media_type="audio/wav",
                headers={"Cache-Control": "no-store"},
            )

        if not self._settings.cloud_tts_available:
            raise HTTPException(
                status_code=500,
                detail="本地 TTS 未就绪且未配置云端:请检查 models/tts 模型目录,"
                "或在 .env 配置 TTS_API_KEY(或 LLM_API_KEY,硅基流动 Key 通用)",
            )
        cfg = self._settings.tts
        payload = {
            "model": cfg.model,
            "voice": cfg.voice,
            "input": text[:200],
            "response_format": fmt,
            "speed": speed,
        }
        if want_stream:
            payload["sample_rate"] = 24000
        try:
            async with httpx.AsyncClient(timeout=cfg.timeout_ms / 1000) as client:
                resp = await client.post(
                    f"{cfg.base_url}/audio/speech",
                    headers={"Authorization": f"Bearer {cfg.api_key}"},
                    json=payload,
                )
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=resp.status_code,
                    detail=f"语音合成返回 {resp.status_code}: {resp.text[:300]}",
                )
            if want_stream:
                return Response(
                    content=resp.content,
                    media_type="application/octet-stream",
                    headers={"X-PCM-Sample-Rate": "24000", "Cache-Control": "no-store"},
                )
            media = "audio/wav" if fmt == "wav" else "audio/mpeg"
            return Response(
                content=resp.content, media_type=media, headers={"Cache-Control": "no-store"}
            )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=f"语音合成请求失败({cfg.base_url}/audio/speech):{e}",
            ) from e

    async def _tts_audio8_onnx01b(
        self, url: str, text: str, speed: float, want_stream: bool, fmt: str
    ) -> Response:
        """0.1B ONNX 运行时:流式接口拿 PCM,非流式拿 WAV。"""
        voice = self._settings.tts.audio8_voice
        try:
            async with httpx.AsyncClient(timeout=180) as client:
                resp = await client.post(
                    f"{url}/api/tts",
                    json={
                        "text": text[:300],
                        "voice_name": voice,
                        "max_new_tokens": _audio8_tokens(text),
                    },
                )
                if resp.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Audio8 0.1B 返回 {resp.status_code}: {resp.text[:200]}",
                    )
                if want_stream or fmt == "pcm":
                    samples, rate = _decode_wav(resp.content)
                    return Response(
                        content=_f32_to_pcm16(samples),
                        media_type="application/octet-stream",
                        headers={
                            "X-PCM-Sample-Rate": str(rate or 44100),
                            "Cache-Control": "no-store",
                        },
                    )
                return Response(
                    content=resp.content,
                    media_type="audio/wav",
                    headers={"Cache-Control": "no-store"},
                )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(
                status_code=502, detail=f"Audio8 0.1B 服务不可用({url}):{e}"
            ) from e
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(
                status_code=502, detail=f"Audio8 0.1B 服务不可用({url}):{e}"
            ) from e

    # ---------- /api/history ----------

    def history_list(self) -> JSONResponse:
        return JSONResponse({"sessions": self._store.list()})

    def history_get(self, session_id: str) -> JSONResponse:
        session = self._store.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return JSONResponse({"session": session})

    def history_save(self, body: dict[str, Any]) -> JSONResponse:
        session_id = body.get("id")
        if not session_id:
            raise HTTPException(status_code=400, detail="缺少会话 id")
        try:
            session = self._store.save(
                session_id,
                body.get("messages"),
                _clean_title(body.get("title")),
                summary=body.get("summary") if isinstance(body.get("summary"), str) else None,
                summarized_count=body.get("summarizedCount"),
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse({"session": session})

    # ---------- /api/summary(旧对话滚动摘要) ----------

    def summarize(self, body: dict[str, Any]) -> JSONResponse:
        previous = body.get("summary") if isinstance(body.get("summary"), str) else ""
        raw = body.get("messages")
        messages = (
            [
                m
                for m in raw
                if isinstance(m, dict)
                and m.get("role") in ("user", "assistant")
                and isinstance(m.get("content"), str)
                and m.get("content").strip()
            ]
            if isinstance(raw, list)
            else []
        )
        if not messages:
            raise HTTPException(status_code=400, detail="没有可摘要的消息")
        try:
            text = summarize_conversation(self._settings, previous, messages)
        except SummaryError as e:
            raise HTTPException(status_code=502, detail=f"摘要生成失败:{e}") from e
        return JSONResponse({"summary": text})

    def history_delete(self, session_id: str) -> JSONResponse:
        self._store.delete(session_id)
        return JSONResponse({"ok": True})

    # ---------- /api/souls(多个人设文件) ----------

    def souls_list(self) -> JSONResponse:
        return JSONResponse({"active": active_name(), "souls": list_souls()})

    def soul_save(self, name: str, body: dict[str, Any]) -> JSONResponse:
        text = body.get("soul")
        if not isinstance(text, str):
            raise HTTPException(status_code=400, detail="缺少人设内容")
        try:
            saved = save_soul(name, text)
        except SoulError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse({"ok": True, "soul": saved, "active": active_name()})

    def soul_delete(self, name: str) -> JSONResponse:
        try:
            active = delete_soul(name)
        except SoulError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        return JSONResponse({"ok": True, "active": active})

    def soul_set_active(self, body: dict[str, Any]) -> JSONResponse:
        name = body.get("name")
        if not isinstance(name, str):
            raise HTTPException(status_code=400, detail="缺少人设名称")
        try:
            active = set_active(name)
        except SoulError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        return JSONResponse({"ok": True, "active": active})


def _clean_title(title: Any) -> str | None:
    if isinstance(title, str) and title.strip():
        return title.strip()
    return None
