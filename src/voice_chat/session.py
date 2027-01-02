"""单个 WS 会话:hello 握手 → 组装 transport/管线 → WorkerRunner 驱动,断连即取消。

每连接无状态:历史在 hello 里注入上下文;切换会话由客户端重开连接。
"""

from __future__ import annotations

import asyncio
import uuid

from fastapi import WebSocket
from loguru import logger
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frameworks.rtvi import RTVIObserverParams
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.workers.runner import WorkerRunner

from .context import build_context
from .pipeline import build_pipeline
from .serializers import VoiceChatSerializer
from .services import SherpaEngine, mili_voices
from .settings import Settings
from .soul import load_soul

HELLO_TIMEOUT_SECS = 10.0


class VoiceChatSession:
    def __init__(self, settings: Settings, engine: SherpaEngine, tts_engine) -> None:
        self._settings = settings
        self._engine = engine
        self._tts_engine = tts_engine

    async def run(self, ws: WebSocket) -> None:
        history, speed, summary, thinking, voice = await self._handshake(ws)
        settings = self._settings

        serializer = VoiceChatSerializer()
        transport = FastAPIWebsocketTransport(
            ws,
            params=FastAPIWebsocketParams(
                audio_in_enabled=False,
                audio_out_enabled=True,
                serializer=serializer,
            ),
        )

        thinking_enabled = settings.llm_thinking_payload(thinking) == {
            "thinking": {"type": "enabled"}
        }
        context: LLMContext = build_context(
            settings,
            history,
            summary,
            with_tools=not thinking_enabled,
            system_prompt=load_soul(settings.llm.system_prompt),
        )
        if thinking_enabled:
            logger.warning(
                "[session] 思考模式开启:本轮不加载联网搜索工具(DeepSeek 思考模式的工具调用需回传 reasoning_content)"
            )
        ts_values = [
            m.get("ts")
            for m in history
            if isinstance(m, dict) and isinstance(m.get("ts"), (int, float))
        ]
        # 客户端存的是毫秒时间戳;转成 epoch 秒给动态提示算「距上一条消息多久」
        last_message_ts = max(ts_values) / 1000 if ts_values else None
        sys_count = sum(1 for m in context.messages if m.get("role") == "system")
        logger.info(
            "[session] 上下文 %d 条: system %d(人设/摘要/临时提醒) + 对话 %d(历史+摘要=%s)",
            len(context.messages),
            sys_count,
            len(context.messages) - sys_count,
            bool(summary.strip()),
        )
        llm = self._build_llm(thinking)
        pipeline, _aggregator = build_pipeline(
            settings=settings,
            engine=self._engine,
            tts_engine=self._tts_engine,
            transport=transport,
            context=context,
            llm=llm,
            speed=speed,
            last_message_ts=last_message_ts,
            voice=voice,
        )
        worker = PipelineWorker(
            pipeline,
            idle_timeout_secs=None,
            enable_rtvi=False,
            rtvi_observer_params=RTVIObserverParams(
                bot_output_enabled=False,
                bot_llm_enabled=False,
                bot_tts_enabled=False,
                bot_speaking_enabled=False,
                user_llm_enabled=False,
            ),
        )

        @transport.event_handler("on_client_disconnected")
        async def _on_client_disconnected(_transport, _client) -> None:
            await worker.cancel(reason="client_disconnected")

        runner = WorkerRunner(
            name=f"voice-chat-{uuid.uuid4().hex[:8]}", handle_sigint=False, handle_sigterm=False
        )
        await runner.add_workers(worker)
        logger.info("[session] 新语音会话开始")
        await runner.run()
        logger.info("[session] 会话结束")

    def _build_llm(self, thinking: str | None = None) -> OpenAILLMService:
        cfg = self._settings.llm
        # pipecat 把 extra 顶层合并进 create() 调用;思考开关必须走
        # openai SDK 的 extra_body 通道才能落到请求体。
        # thinking 来自前端 hello(on/off),没带就按 .env 的 LLM_THINKING
        payload = self._settings.llm_thinking_payload(thinking)
        extra = {"extra_body": payload} if payload else {}
        return OpenAILLMService(
            api_key=cfg.api_key or "not-needed",  # Ollama 等本地服务忽略鉴权
            base_url=cfg.base_url,
            settings=OpenAILLMService.Settings(
                model=cfg.model,
                max_tokens=cfg.max_tokens,
                frequency_penalty=cfg.frequency_penalty,
                presence_penalty=cfg.presence_penalty,
                extra=extra,
            ),
        )

    async def _handshake(
        self, ws: WebSocket
    ) -> tuple[list[dict], float | None, str, str | None, str | None]:
        """等待 hello:{"type":"hello","messages":[...],"summary":"...",
        "speed":1.0,"thinking":"on","voice":"suqing"}。"""
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=HELLO_TIMEOUT_SECS)
        except TimeoutError:
            logger.warning("[session] 客户端 10s 内未发 hello,按空历史继续")
            return [], None, "", None, None
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            logger.warning("[session] 首条消息不是 hello,按空历史继续")
            return [], None, "", None, None
        messages = hello.get("messages")
        history = [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []
        speed = hello.get("speed")
        summary = hello.get("summary") if isinstance(hello.get("summary"), str) else ""
        raw_thinking = hello.get("thinking")
        thinking = (
            raw_thinking.strip().lower()
            if isinstance(raw_thinking, str) and raw_thinking.strip().lower() in ("on", "off")
            else None
        )
        raw_voice = hello.get("voice")
        voice = (
            raw_voice.strip()
            if isinstance(raw_voice, str) and raw_voice.strip() in mili_voices(self._tts_engine)
            else None
        )
        return (
            history,
            (float(speed) if isinstance(speed, (int, float)) and speed > 0 else None),
            summary,
            thinking,
            voice,
        )
