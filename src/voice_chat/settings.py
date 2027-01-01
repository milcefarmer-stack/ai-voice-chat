"""配置解析:与旧 Node 版 .env 语义逐项对齐(见 docs/spec-pipecat-refactor.md §4.5)。

约定:
- 字符串配置 trim 后使用;数字配置非法/非正时回退默认值;
- ASR/TTS 未单独指定 key/base_url 时复用 LLM 的(硅基流动 Key 通用,旧版行为);
- provider: auto=本地就绪用本地,否则/失败回退云端;local/cloud 强制。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ProviderChoice(Enum):
    LOCAL = "local"
    CLOUD = "cloud"
    AUDIO8 = "audio8"
    NONE = "none"


def resolve_provider(
    provider: str, *, local_ready: bool, cloud_available: bool
) -> ProviderChoice:
    if provider == "audio8":
        return ProviderChoice.AUDIO8
    if provider == "cloud":
        return ProviderChoice.CLOUD
    if provider == "local":
        return ProviderChoice.LOCAL
    if local_ready:
        return ProviderChoice.LOCAL
    if cloud_available:
        return ProviderChoice.CLOUD
    return ProviderChoice.NONE


def clamp_speed(v) -> float:
    """语速 0.25~4.0,1.0 正常;非法值回退 1.0(旧版语义)。"""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 1.0
    if not n > 0:
        return 1.0
    return _Env.clamp(n, 0.25, 4.0)


class _Env:
    """读取一个字符串映射(默认进程环境);测试可注入,不污染 os.environ。"""

    def __init__(self, source: Mapping[str, str] | None = None) -> None:
        self._source = os.environ if source is None else source

    def s(self, name: str, default: str = "") -> str:
        v = self._source.get(name)
        if v is None or v.strip() == "":
            return default
        return v.strip()

    def n(self, name: str, default: float, *, positive: bool = True) -> float:
        try:
            value = float(self._source.get(name, ""))
        except (TypeError, ValueError):
            return default
        if positive and value <= 0:
            return default
        return value

    def i(self, name: str, default: int, *, positive: bool = True) -> int:
        return int(self.n(name, default, positive=positive))

    @staticmethod
    def clamp(v: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, v))


@dataclass(frozen=True)
class LLMSettings:
    api_key: str
    base_url: str
    model: str
    max_tokens: int
    timeout_ms: int
    system_prompt: str
    # 重复抑制(OpenAI 兼容参数):频次惩罚压「同一个词/短语反复出现」,
    # 存在惩罚压「整段套话翻来覆去」。
    # 注意:DeepSeek 官方 API(2026 起)已将这两个参数标为 deprecated 且不生效,
    # 只在 OpenAI 或其他仍支持它们的兼容后端上有用;DeepSeek 上靠上下文提醒兜底。
    frequency_penalty: float = 0.4
    presence_penalty: float = 0.2
    # 思考模式:auto(默认,仅 glm-* 关闭)/ on / off
    thinking: str = "auto"


@dataclass(frozen=True)
class ASRSettings:
    api_key: str
    base_url: str
    model: str
    timeout_ms: int
    provider: str


@dataclass(frozen=True)
class TTSSettings:
    api_key: str
    base_url: str
    model: str
    voice: str
    timeout_ms: int
    provider: str
    speed: float
    audio8_url: str = "http://127.0.0.1:8077"
    audio8_mode: str = "http"
    audio8_voice: str = "default"


@dataclass(frozen=True)
class MiliTTSConfig:
    """本地合成引擎参数:mili-tts(wasm 推理跑在 Node 桥进程里)。"""

    model_dir: Path
    voice: str  # suqing | linxi | luchuan
    node: str  # node 可执行文件
    bridge_script: Path
    warmup_text: str


@dataclass(frozen=True)
class SherpaASRConfig:
    model_dir: Path
    model_file: str
    tokens: str
    num_threads: int
    language: str


@dataclass(frozen=True)
class InterruptSettings:
    """智能打断阈值(浏览器端执行,服务端仅供配置下发)。"""

    confirm_ms: int = 300  # 确认真实语音(≥ 此时长才算一句话,防误触发)
    sustain_ms: int = 500  # 持续时长达到即"打断";不足视为短插话
    merge_timeout_ms: int = 3000  # 短插话缓冲等待后续话语的窗口


@dataclass(frozen=True)
class Settings:
    llm: LLMSettings
    asr: ASRSettings
    tts: TTSSettings
    sherpa_asr: SherpaASRConfig
    mili_tts: MiliTTSConfig
    interrupt: InterruptSettings
    port: int
    ws_port: int

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        e = _Env(env)
        llm_key = e.s("LLM_API_KEY")
        llm_base = e.s("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
        llm_model = e.s("LLM_MODEL", "qwen2.5:7b")
        llm = LLMSettings(
            api_key=llm_key,
            base_url=llm_base,
            model=llm_model,
            max_tokens=e.i("LLM_MAX_TOKENS", 200),
            timeout_ms=e.i("LLM_TIMEOUT_MS", 90_000),
            system_prompt=e.s(
                "SYSTEM_PROMPT",
                "你是一个友好的语音助手，请用简洁、口语化的中文回答，单次回答不超过 100 字。"
                "不要使用表情符号、Markdown 标记或特殊符号。",
            ),
            frequency_penalty=_Env.clamp(e.n("LLM_FREQUENCY_PENALTY", 0.4, positive=False), 0.0, 2.0),
            presence_penalty=_Env.clamp(e.n("LLM_PRESENCE_PENALTY", 0.2, positive=False), 0.0, 2.0),
            thinking=e.s("LLM_THINKING", "auto").strip().lower(),
        )
        asr = ASRSettings(
            api_key=e.s("ASR_API_KEY", llm_key),
            base_url=e.s("ASR_BASE_URL", llm_base).rstrip("/"),
            model=e.s("ASR_MODEL", "XingChenAGI/XingChenASR-V3.2-Ultra"),
            timeout_ms=e.i("ASR_TIMEOUT_MS", 60_000),
            provider=e.s("ASR_PROVIDER", "auto").lower(),
        )
        tts = TTSSettings(
            api_key=e.s("TTS_API_KEY", llm_key),
            base_url=e.s("TTS_BASE_URL", llm_base).rstrip("/"),
            model=e.s("TTS_MODEL", "FunAudioLLM/CosyVoice2-0.5B"),
            voice=e.s("TTS_VOICE", "FunAudioLLM/CosyVoice2-0.5B:bella"),
            timeout_ms=e.i("TTS_TIMEOUT_MS", 30_000),
            provider=e.s("TTS_PROVIDER", "auto").lower(),
            speed=_Env.clamp(e.n("TTS_SPEED", 1.0, positive=False), 0.25, 4.0),
            audio8_url=e.s("TTS_AUDIO8_URL", "http://127.0.0.1:8077").rstrip("/"),
            audio8_mode=e.s("TTS_AUDIO8_MODE", "http").lower(),
            audio8_voice=e.s("TTS_AUDIO8_VOICE", "default"),
        )
        return cls(
            llm=llm,
            asr=asr,
            tts=tts,
            sherpa_asr=_sherpa_asr_from_env(e),
            mili_tts=_mili_tts_from_env(e),
            interrupt=InterruptSettings(
                confirm_ms=e.i("INTERRUPT_CONFIRM_MS", 300),
                sustain_ms=e.i("INTERRUPT_SUSTAIN_MS", 500),
                merge_timeout_ms=e.i("INTERRUPT_MERGE_TIMEOUT_MS", 3000),
            ),
            port=e.i("PORT", 3000),
            ws_port=e.i("WS_PORT", 3100),
        )

    @property
    def llm_thinking_disabled(self) -> bool:
        """智谱 GLM 默认带思考,语音场景关闭以降低首字延迟(旧版行为)。"""
        return self.llm_thinking_payload() == {"thinking": {"type": "disabled"}}

    def llm_thinking_payload(self, mode: str | None = None) -> dict:
        """请求体里的思考开关载荷(on/off/auto);mode 可被前端单次会话选择覆盖。"""
        m = (mode or self.llm.thinking or "auto").strip().lower()
        if m == "on":
            return {"thinking": {"type": "enabled"}}
        if m == "off" or (m == "auto" and self.llm.model.startswith("glm-")):
            return {"thinking": {"type": "disabled"}}
        return {}

    @property
    def llm_thinking_enabled(self) -> bool:
        """显式开启思考(LLM_THINKING=on):请求里带 thinking.type=enabled。"""
        return self.llm_thinking_payload() == {"thinking": {"type": "enabled"}}

    @property
    def cloud_asr_available(self) -> bool:
        return bool(self.asr.api_key)

    @property
    def cloud_tts_available(self) -> bool:
        return bool(self.tts.api_key)


def _resolve_model_path(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else (PROJECT_ROOT / path)


def _sherpa_asr_from_env(e: _Env) -> SherpaASRConfig:
    return SherpaASRConfig(
        model_dir=_resolve_model_path(e.s("SHERPA_ASR_MODEL_DIR", "models/asr/sense-voice")),
        model_file=e.s("SHERPA_ASR_MODEL_FILE", "model.int8.onnx"),
        tokens=e.s("SHERPA_ASR_TOKENS", "tokens.txt"),
        num_threads=e.i("SHERPA_ASR_NUM_THREADS", 4),
        language=e.s("SHERPA_ASR_LANGUAGE"),
    )


def _mili_tts_from_env(e: _Env) -> MiliTTSConfig:
    return MiliTTSConfig(
        model_dir=_resolve_model_path(e.s("MILI_TTS_DIR", "models/tts/mili")),
        voice=e.s("MILI_TTS_VOICE", "suqing"),
        node=e.s("MILI_TTS_NODE", "node"),
        bridge_script=_resolve_model_path(
            e.s("MILI_BRIDGE_SCRIPT", "scripts/mili_bridge.mjs")
        ),
        warmup_text=e.s("MILI_TTS_WARMUP_TEXT", "你好，语音服务已经就绪了。"),
    )
