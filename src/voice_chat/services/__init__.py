"""pipecat service 工厂:按配置把本地 sherpa / 云端硅基流动装配成管线 service。

provider 语义与旧版一致:
- auto:本地引擎就绪用本地;否则有云端 Key 走云端;都没有则识别退浏览器/合成不可用;
- local / cloud:强制指定。
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from typing import Protocol

import httpx
from loguru import logger

from ..settings import ProviderChoice, Settings, resolve_provider
from .audio import pcm_to_wav
from .mili_engine import MiliEngine
from .sherpa_engine import SherpaEngine, _decode_wav, _f32_to_pcm16

INPUT_SAMPLE_RATE = 16000
CLOUD_TTS_SAMPLE_RATE = 24000  # CosyVoice2 原生采样率(与旧版一致)


class STTProvider(Protocol):
    """整句识别器:16bit PCM 进,文本出(可为空字符串)。"""

    async def transcribe(self, pcm: bytes, sample_rate: int) -> str: ...


# ============ STT ============


class SherpaSTT:
    """本地 SenseVoice:整段 16bit PCM 直接送离线识别。"""

    def __init__(self, engine: SherpaEngine) -> None:
        self._engine = engine

    async def transcribe(self, pcm: bytes, sample_rate: int) -> str:
        if not pcm:
            return ""
        return await asyncio.to_thread(self._engine.transcribe_pcm, pcm, sample_rate)


class SiliconFlowSTT:
    """云端识别:整段 PCM 打包 WAV 上传 /audio/transcriptions。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(timeout=settings.asr.timeout_ms / 1000)

    async def transcribe(self, pcm: bytes, sample_rate: int) -> str:
        if not pcm:
            return ""
        cfg = self._settings.asr
        wav = pcm_to_wav(pcm, sample_rate)
        try:
            resp = await self._client.post(
                f"{cfg.base_url}/audio/transcriptions",
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                files={"file": ("audio.wav", wav, "audio/wav")},
                data={"model": cfg.model},
            )
            resp.raise_for_status()
            return (resp.json().get("text") or "").strip()
        except Exception as e:  # noqa: BLE001 — 统一转异常上抛,由管线层提示
            logger.error(f"[stt] 云端识别失败:{e}")
            raise RuntimeError(f"云端识别失败:{e}") from e


# ============ TTS ============


class TTSProvider(Protocol):
    """语音合成器:文本进,16bit PCM 块流出。"""

    sample_rate: int

    def speak(self, text: str) -> AsyncIterator[bytes]: ...


DEFAULT_MILI_VOICES = ("suqing", "linxi", "luchuan")


def mili_voices(engine: MiliEngine | None) -> list[str]:
    """本地 mili-tts 可用音色(优先问引擎,没起来就退回默认三个)。"""
    try:
        voices = [v for v in (engine.voices() if engine is not None else []) if isinstance(v, str)]
    except Exception:  # noqa: BLE001 — 假引擎/未初始化
        voices = []
    return voices or list(DEFAULT_MILI_VOICES)


class MiliTTS:
    """本地 mili-tts 合成:逐句 PCM 块流出;打断由 should_stop 传给引擎。"""

    def __init__(
        self,
        engine: MiliEngine,
        *,
        settings: Settings,
        speed: float | None = None,
        should_stop=None,
        voice: str | None = None,
    ) -> None:
        self._engine = engine
        self._speed = speed or settings.tts.speed
        self._voice = voice or settings.mili_tts.voice
        self._should_stop = should_stop
        self.sample_rate = engine.sample_rate

    async def speak(self, text: str):
        async for chunk in self._engine.generate_stream(
            text, speed=self._speed, voice=self._voice, should_stop=self._should_stop
        ):
            yield chunk


class SiliconFlowTTS:
    """云端 CosyVoice2:流式 PCM 直出。"""

    def __init__(
        self, *, settings: Settings, speed: float | None = None, should_stop=None
    ) -> None:
        self._settings = settings
        self._speed = speed or settings.tts.speed
        self._should_stop = should_stop
        self._client = httpx.AsyncClient(timeout=settings.tts.timeout_ms / 1000)
        self.sample_rate = CLOUD_TTS_SAMPLE_RATE

    async def speak(self, text: str):
        cfg = self._settings.tts
        body = {
            "model": cfg.model,
            "voice": cfg.voice,
            "input": text[:200],
            "response_format": "pcm",
            "sample_rate": CLOUD_TTS_SAMPLE_RATE,
            "speed": self._speed,
        }
        try:
            async with self._client.stream(
                "POST",
                f"{cfg.base_url}/audio/speech",
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                json=body,
            ) as resp:
                if resp.status_code != 200:
                    detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise RuntimeError(f"语音合成返回 {resp.status_code}: {detail}")
                async for chunk in resp.aiter_bytes():
                    if self._should_stop and self._should_stop():
                        return
                    if chunk:
                        yield chunk
        except Exception as e:  # noqa: BLE001 — 统一转异常,由管线层提示
            if not (self._should_stop and self._should_stop()):
                raise RuntimeError(f"语音合成请求失败:{e}") from e


# ============ 工厂 ============


class Audio8TTS:
    """Audio8-TTS HTTP 客户端。

    两种后端:
    - mode=http (默认): ``serve.py`` 包 0.6B Realistic Air,``POST /tts`` 整句返回 WAV;
    - mode=onnx01b: 官方 0.1B INT8 ONNX 运行时(``arktts_runtime``),走 ``/api/tts/stream``
      NDJSON 流式出 16bit PCM,首包延迟低。
    """

    DEFAULT_SAMPLE_RATE = 24000

    def __init__(
        self, *, settings: Settings, speed: float | None = None, should_stop=None
    ) -> None:
        self._url = settings.tts.audio8_url
        self._mode = settings.tts.audio8_mode
        self._voice = settings.tts.audio8_voice
        self._speed = speed or settings.tts.speed
        self._should_stop = should_stop
        self.sample_rate = 44100 if self._mode == "onnx01b" else self.DEFAULT_SAMPLE_RATE
        if self._mode != "onnx01b":
            ok, _err = audio8_health(self._url)
            if ok:
                try:
                    with httpx.Client(timeout=2.0) as client:
                        info = client.get(f"{self._url}/health").json()
                    rate = int(info.get("sample_rate") or 0)
                    if rate > 0:
                        self.sample_rate = rate
                except Exception:  # noqa: BLE001
                    pass
        self._client = httpx.AsyncClient(timeout=180)

    async def speak(self, text: str):
        if self._mode == "onnx01b":
            async for chunk in self._speak_stream(text):
                yield chunk
            return
        async for chunk in self._speak_wav(text):
            yield chunk

    async def _speak_wav(self, text: str):
        body = {"text": text[:300], "speed": self._speed}
        try:
            resp = await self._client.post(f"{self._url}/tts", json=body)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Audio8 TTS 服务不可用({self._url}):{e}") from e
        if resp.status_code != 200:
            detail = resp.text[:200] if resp.content else ""
            raise RuntimeError(f"Audio8 TTS 返回 {resp.status_code}: {detail}")
        samples, rate = _decode_wav(resp.content)
        header_rate = resp.headers.get("X-Sample-Rate")
        if header_rate and header_rate.isdigit():
            self.sample_rate = int(header_rate)
        elif rate:
            self.sample_rate = rate
        pcm = _f32_to_pcm16(samples)
        step = 8192  # 4096 采样 ≈ 0.17s@24k
        for i in range(0, len(pcm), step):
            if self._should_stop and self._should_stop():
                return
            yield pcm[i : i + step]

    async def _speak_stream(self, text: str):
        """0.1B 运行时:调 /api/tts 整句拿 WAV,再切成 PCM 块。

        实测其 /api/tts/stream 比整句慢 2-3 倍（逐块解码开销），所以不走流式。
        """
        body = {
            "text": text[:300],
            "voice_name": self._voice,
            "max_new_tokens": _audio8_tokens(text),
        }
        try:
            resp = await self._client.post(f"{self._url}/api/tts", json=body)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Audio8 0.1B TTS 服务不可用({self._url}):{e}") from e
        if resp.status_code != 200:
            detail = resp.text[:200] if resp.content else ""
            raise RuntimeError(f"Audio8 0.1B TTS 返回 {resp.status_code}: {detail}")
        samples, rate = _decode_wav(resp.content)
        if rate:
            self.sample_rate = rate
        pcm = _f32_to_pcm16(samples)
        step = 8192
        for i in range(0, len(pcm), step):
            if self._should_stop and self._should_stop():
                return
            yield pcm[i : i + step]


def _audio8_tokens(text: str) -> int:
    """估算合适的 max_new_tokens。

    0.1B 实测不出 EOS，会一直生成到上限（1 token = 2048/44100 ≈ 46ms）。
    按每字~6 帧估算，夹在 [64, 384] 之间，避免生成十几秒垃圾首尾。
    """
    n = len("".join(ch for ch in text if not ch.isspace()))
    return max(64, min(384, n * 6 + 16))


def audio8_health(url: str, timeout: float = 1.5) -> tuple[bool, str]:
    """探测 Audio8 微服务是否就绪;返回 (ok, 错误描述)。"""
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{url}/health")
        return resp.status_code == 200, "" if resp.status_code == 200 else f"HTTP {resp.status_code}"
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _stt_choice(settings: Settings, engine: SherpaEngine) -> ProviderChoice:
    return resolve_provider(
        settings.asr.provider,
        local_ready=engine.asr_ready,
        cloud_available=settings.cloud_asr_available,
    )


def _tts_choice(settings: Settings, tts_engine: MiliEngine) -> ProviderChoice:
    return resolve_provider(
        settings.tts.provider,
        local_ready=tts_engine.ready,
        cloud_available=settings.cloud_tts_available,
    )


def create_stt_service(settings: Settings, engine: SherpaEngine) -> STTProvider | None:
    match _stt_choice(settings, engine):
        case ProviderChoice.LOCAL:
            return SherpaSTT(engine)
        case ProviderChoice.CLOUD:
            return SiliconFlowSTT(settings)
    logger.warning("[stt] 本地未就绪且未配置云端 Key,语音识别不可用")
    return None


def create_tts_service(
    settings: Settings,
    tts_engine: MiliEngine,
    *,
    speed: float | None = None,
    should_stop=None,
    voice: str | None = None,
) -> TTSProvider | None:
    match _tts_choice(settings, tts_engine):
        case ProviderChoice.LOCAL:
            return MiliTTS(
                tts_engine, settings=settings, speed=speed, should_stop=should_stop, voice=voice
            )
        case ProviderChoice.CLOUD:
            return SiliconFlowTTS(settings=settings, speed=speed, should_stop=should_stop)
        case ProviderChoice.AUDIO8:
            return Audio8TTS(settings=settings, speed=speed, should_stop=should_stop)
    logger.warning("[tts] 本地未就绪且未配置云端 Key,语音合成不可用")
    return None


def effective_stt_provider(settings: Settings, engine: SherpaEngine) -> str:
    """识别:本地仍是 sherpa-onnx SenseVoice。"""
    match _stt_choice(settings, engine):
        case ProviderChoice.LOCAL:
            return "local-sherpa"
        case ProviderChoice.CLOUD:
            return "siliconflow"
    return "browser"


def effective_tts_provider(settings: Settings, tts_engine: MiliEngine) -> str:
    """合成:本地是 mili-tts;云端 SiliconFlow;或 Audio8。"""
    match _tts_choice(settings, tts_engine):
        case ProviderChoice.LOCAL:
            return "local-mili"
        case ProviderChoice.CLOUD:
            return "siliconflow"
        case ProviderChoice.AUDIO8:
            return "audio8"
    return "none"
