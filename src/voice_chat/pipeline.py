"""pipecat 管线组装:客户端消息路由 + 整句识别 + 逐句合成。

管线顺序(在官方 quickstart 基础上插入本项目自有处理器):
  transport.input → ClientMessageRouter → UtteranceSTTService → user_aggregator
    → LLM → BotTextRelay → SentenceTTSSpeaker → transport.output → assistant_aggregator

话轮模型(决策见规格书 §2/§4.2):
- VAD 留在浏览器:浏览器切好"完整话语"再上行;服务端不跑 VAD,话轮边界由
  ExternalUserTurnStart/StopStrategy 依据"提议帧"驱动;打字话轮同理;
- 打断:客户端发 interrupt → 广播 InterruptionFrame → 合成器立即静音并终止
  当前合成(剩余文字只显示不播报);LLM 流式继续(思考继续);
- 新话语到达 → 提议新话轮 → 立即回答最新话语(取消过期思考);
- 逐句切分规则与旧版一致:句末标点切句,首句逗号加速,短句攒批防 TTS 乱读。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

from loguru import logger
from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.user_start import ExternalUserTurnStartStrategy
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from .serializers import ClientInterruptFrame, ClientTextFrame, ClientUtteranceFrame
from .services import create_stt_service, create_tts_service
from .settings import Settings


def client_message(type_: str, **fields) -> OutputTransportMessageUrgentFrame:
    """构造发往浏览器的紧急 JSON 消息帧。

    必须用 Urgent 帧:普通消息帧会排进音频节流队列,长回答时文字被
    音频播放节奏卡住几十秒,且打断清队列时一并丢失。
    """
    return OutputTransportMessageUrgentFrame(message={"type": type_, **fields})


class ClientMessageRouter(FrameProcessor):
    """客户端消息语义:打断信号转广播,打字消息转话轮提议,其余透传。"""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, ClientInterruptFrame):
            logger.info("[router] 客户端打断信号(智能打断触发)")
            await self.broadcast_interruption()
            return

        if isinstance(frame, ClientTextFrame):
            await self.push_frame(client_message("user_text", content=frame.content))
            await self.push_frame(ProposedUserStartedSpeakingFrame())
            await self.push_frame(TranscriptionFrame(frame.content, "user", ""))
            await self.push_frame(ProposedUserStoppedSpeakingFrame())
            return

        await self.push_frame(frame, direction)


class UtteranceSTTService(FrameProcessor):
    """整句识别:一段完整语音 → 识别文本 → 提议一个用户话轮。

    识别为空(静音/噪音)不发话轮提议,只发提示;避免空话轮触发 LLM。
    """

    def __init__(self, stt, **kwargs) -> None:
        super().__init__(**kwargs)
        self._stt = stt  # 提供 async transcribe(pcm: bytes, sample_rate: int) -> str

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if not isinstance(frame, ClientUtteranceFrame):
            await self.push_frame(frame, direction)
            return

        try:
            text = await self._stt.transcribe(frame.audio, frame.sample_rate)
        except Exception as e:  # noqa: BLE001 — 识别失败不挂管线,提示后继续
            await self.push_frame(client_message("notice", message=f"识别失败:{e}"))
            return

        if not text:
            await self.push_frame(client_message("notice", message="没听清,请再说一次。"))
            return

        if is_filler(text):
            logger.info(f"[stt] 纯语气词/碎片,不发起话轮: {text!r}")
            await self.push_frame(client_message("notice", message="嗯,我在听。"))
            return

        await self.push_frame(client_message("user_text", content=text))
        await self.push_frame(ProposedUserStartedSpeakingFrame())
        await self.push_frame(TranscriptionFrame(text, "user", ""))
        await self.push_frame(ProposedUserStoppedSpeakingFrame())


class BotTextRelay(FrameProcessor):
    """复制 LLM 增量文本为 BotTextChunkFrame(供客户端显示),原帧继续向下游送合成。"""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, LLMTextFrame) and frame.text:
            await self.push_frame(client_message("bot_text", content=frame.text))

        await self.push_frame(frame, direction)


# ---------- 逐句切分(与旧版 splitSentences 行为一致) ----------

_SENTENCE_END = re.compile(r"^[\s\S]*?[。！？；!?;…]")
_FIRST_COMMA = re.compile(r"^[^，,]*[，,]")
_COMMA = re.compile(r"[，、,]")

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF"
    "\u2300-\u23FF\u25A0-\u25FF\uFE0F\u200D]"
)
_DECOR_RE = re.compile("[～·•°★☆✨♪♫►◄→←↑↓①②③④⑤⑥⑦⑧⑨⑩]")


def clean_for_tts(text: str) -> str:
    """入合成前清洗:去 URL/Markdown/表情/装饰符号(与旧版 cleanForTTS 一致)。"""
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[`*_#>|~]", " ", text)
    text = _EMOJI_RE.sub(" ", text)
    text = _DECOR_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([，。！？；：、,.!?;:])", r"\1", text)
    return text.strip()


def split_sentences(buf: str, *, aggressive: bool = False) -> tuple[list[str], str]:
    """按句末标点切句;aggressive(首句加速)遇逗号即切;超长句逗号兜底。"""
    m = _SENTENCE_END.match(buf)
    if m:
        seg = m.group(0).strip()
        return ([seg] if seg else []), buf[m.end():]
    if aggressive:
        cm = _FIRST_COMMA.match(buf)
        if cm and len(clean_for_tts(cm.group(0))) >= 2:
            seg = cm.group(0).strip()
            return ([seg] if seg else []), buf[cm.end():]
    if len(buf) >= 40:
        comma = _COMMA.search(buf)
        if comma and comma.start() > 0:
            seg = buf[: comma.end()].strip()
            return ([seg] if seg else []), buf[comma.end():]
        seg = buf.strip()
        return ([seg] if seg else []), ""
    return [], buf


class SentenceTTSSpeaker(FrameProcessor):
    """逐句合成器:聚合 LLM 文本、切句、串行合成。

    process_frame 永不阻塞:文本/结束帧只是入内部队列,唯一的工作协程按
    先到先合成的顺序处理。这消除了一个实测死锁:LLMFullResponseEndFrame
    走 ControlFrame 优先通道,会在上一句仍在合成时并发进入,与音频推送
    互相等待导致整条管线冻死。

    打断语义:InterruptionFrame → 静音 + 取消当前合成 + 清空内部队列
    (LLM 剩余文本只显示不播报);LLMFullResponseStartFrame → 恢复播报。
    """

    # 短句攒批阈值:清洗后不足 4 字先攒着,防 TTS 对短输入乱读
    MIN_SPEAK_CHARS = 4
    # 结尾静音填充时长:把传输层不满一块的音频尾部顶出来播放
    TAIL_SILENCE_SECS = 0.3

    def __init__(self, tts, *, cancel: asyncio.Event, **kwargs) -> None:
        super().__init__(**kwargs)
        self._tts = tts  # 提供 sample_rate 与 async speak(text) -> 块迭代器
        self._cancel = cancel
        self._buf = ""
        self._short = ""
        self._first_done = False
        self._muted = False
        self._queue: asyncio.Queue = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        # 本轮已完整合成并推给播放端的文本(供打断时截断历史:只记用户真听到的)
        self._spoken_text = ""

    # ---------- 帧处理(快速路径,只入队) ----------

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, InterruptionFrame):
            logger.info("[speaker] 收到打断:终止合成并静音,剩余文本只显示")
            self._muted = True
            self._cancel.set()
            self._buf = ""
            self._short = ""
            self._drain_queue()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMFullResponseStartFrame):
            # 新一轮 LLM 回答开始:恢复播报、清掉打断取消标志
            self._muted = False
            self._cancel.clear()
            self._first_done = False
            self._spoken_text = ""
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMTextFrame):
            self._ensure_worker()
            self._buf += frame.text
            self._enqueue_sentences()
            return  # 消费:LLMTextFrame 不再下传

        if isinstance(frame, LLMFullResponseEndFrame):
            self._ensure_worker()
            await self._queue.put(("end", ""))
            await self.push_frame(frame, direction)  # 助手聚合器提交本轮回答
            return

        await self.push_frame(frame, direction)

    # ---------- 工作协程(唯一做合成的地方) ----------

    def _ensure_worker(self) -> None:
        if self._worker is not None and not self._worker.done():
            return
        coro = self._worker_loop()
        try:
            self._worker = self.create_task(coro)  # pipecat 托管生命周期
        except Exception:  # noqa: BLE001 — 测试环境无 pipecat 任务管理器
            self._worker = asyncio.get_running_loop().create_task(coro)

    def _drain_queue(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()

    def _enqueue_sentences(self) -> None:
        if self._muted or self._cancel.is_set():
            return  # 静音期间:文本已在 _buf,恢复播报时由收尾统一处理
        while True:
            first = not self._first_done
            sentences, rest = split_sentences(self._buf, aggressive=first)
            if not sentences:
                return
            self._buf = rest
            for sentence in sentences:
                self._first_done = True
                if first:
                    self._queue.put_nowait(("speak", sentence))  # 首句立即合成
                else:
                    self._short += sentence
                    if len(clean_for_tts(self._short)) >= self.MIN_SPEAK_CHARS:
                        self._queue.put_nowait(("speak", self._short))
                        self._short = ""

    async def _worker_loop(self) -> None:
        while True:
            kind, text = await self._queue.get()
            try:
                if kind == "speak":
                    await self._speak(text)
                elif kind == "end":
                    await self._finish_answer()
            finally:
                self._queue.task_done()

    async def _finish_answer(self) -> None:
        # 冲刷所有残余:_short(不足 4 字的攒批短句)+ _buf(无标点尾段)
        tail, self._buf, self._short = self._short + self._buf, "", ""
        self._first_done = False
        interrupted = self._muted or self._cancel.is_set()
        if tail.strip() and not interrupted:
            await self._speak(tail)
        # 客户端收尾显示(被打断的回答也发,客户端据此结束气泡)。
        # spoken = 实际推给播放端的文本;被打断时客户端据此截断历史,
        # 避免把用户没听到的后半段塞回上下文。
        await self.push_frame(
            client_message(
                "bot_end", spoken=self._spoken_text.strip(), interrupted=interrupted
            )
        )
        self._spoken_text = ""
        if not interrupted:
            # 静音填充:把传输层不满一块的音频尾部顶出来播放
            pad = int(self.TAIL_SILENCE_SECS * self._tts.sample_rate) * 2
            await self.push_frame(
                OutputAudioRawFrame(
                    audio=bytes(pad),  # 全零即静音
                    sample_rate=self._tts.sample_rate,
                    num_channels=1,
                )
            )

    async def _speak(self, text: str) -> None:
        cleaned = clean_for_tts(text)
        if not cleaned:
            return
        logger.debug(f"[speaker] 合成: {cleaned!r}")
        try:
            async for chunk in self._tts.speak(cleaned):
                if self._muted or self._cancel.is_set():
                    return  # 中途被打断:剩余音频丢弃,文字仍在客户端显示
                await self.push_frame(
                    OutputAudioRawFrame(
                        audio=chunk, sample_rate=self._tts.sample_rate, num_channels=1
                    )
                )
        except Exception as e:  # noqa: BLE001 — 合成失败提示后继续,不挂管线
            if not self._cancel.is_set():
                await self.push_frame(client_message("error", message=f"语音合成失败:{e}"))
                await self.push_frame(ErrorFrame(error=f"语音合成失败:{e}"))
            return
        # 只有整句音频都推出去了才算"说过"
        self._spoken_text += text

    async def wait_idle(self) -> None:
        """测试辅助:等待内部队列全部处理完。"""
        await self._queue.join()


CONTEXT_MESSAGES = 24  # 原样带入上下文的最近消息条数(约 12 轮对话)
SUMMARY_PREFIX = "以下是更早聊天的背景资料,只用来理解语境,不需要主动提起:\n"
SUMMARY_SUFFIX = "\n(除非用户主动问起相关的旧事,否则自然接着当下的话说就好)"
# 只在「检测到复读」时临时补的一句提醒,不写进 system prompt、也不是每轮都发
REPEAT_REMINDER = (
    "你最近几轮反复用相似的说法(甚至把对方刚说过的处境换词说回来)。"
    "这一轮换个说法,直接接对方现在说的这句,别再复述上一句或旧内容。"
)
# 用户明确表示不想再聊前面的事时补的提醒
STOP_TOPIC_REMINDER = (
    "对方刚说不想聊前面那件事了,同意一句就带过,别再提那件事的内容,顺着他的新话题走。"
)
_STOP_TOPIC_RE = re.compile(
    r"(别|不要|甭|不用)\s*(再)?(说|讲|提|聊)|"
    r"(不想|别再)\s*(聊|说|讲|提)|"
    r"不讲这个|不说这个|别说认识|换个话题|说点别的"
)

# 识别里的纯标点/语气噪音(如 ".", "嗯。", "…")不算对话内容,不进上下文,
# 否则模型会以为对方一直在嗯嗯啊啊,跟着复读。
_WORD_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_PUNCT_RE = re.compile(r"[\s。，、！？；：,.!?;:…~—\-「」“”\"'()（）]+")

# 极短纯语气词(嗯/啊/哦…):识别出来是这些就当噪音,不发起话轮。
# 注意「对呀/是啊/好的/是的是的」这类是真正的回答,不能被当成语气词丢掉,
# 否则用户答了话却等不到回应("怎么不继续了")。
_INTERJECTIONS = set("嗯啊哦噢喔呃额唉哎诶唔哈呵嘿嘛呀吧呢哼")


def _meaningful_message(text: str) -> bool:
    return bool(_WORD_RE.search(text or ""))


def is_filler(text: str) -> bool:
    """整句只是 1–2 个纯语气字(如「嗯」「嗯嗯」「啊」)才算噪音。"""
    bare = _PUNCT_RE.sub("", text or "")
    if not bare or len(bare) > 2:
        return False
    return all(ch in _INTERJECTIONS for ch in bare)


def _bare(text: str) -> str:
    return _PUNCT_RE.sub("", text or "")


def _looks_like_repeat(prev: str, last: str) -> bool:
    """判断两句助手回复是不是在复读(相同开头 / 共同字词过多)。"""
    a, b = _bare(prev), _bare(last)
    if not a or not b:
        return False
    if a == b:
        return True
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    if common >= 6 and common >= min(len(a), len(b)) * 0.5:
        return True
    ga = {a[i : i + 2] for i in range(len(a) - 1)}
    gb = {b[i : i + 2] for i in range(len(b) - 1)}
    if ga and gb and len(ga & gb) / min(len(ga), len(gb)) >= 0.6:
        return True
    return False


def _repeats_earlier_phrases(earlier: list[str], last: str, n: int = 4, min_hits: int = 2) -> bool:
    """最近这条助手回复里,是否成段复用了更早回复里的说法(模板句/旧处境)。"""
    text = _bare(last)
    if len(text) < n or not earlier:
        return False
    pool = "".join(_bare(t) for t in earlier)
    grams = {text[i : i + n] for i in range(len(text) - n + 1)}
    hits = {g for g in grams if g in pool}
    return len(hits) >= min_hits


def build_context(
    settings: Settings, history: list[dict], summary: str | None = None
) -> LLMContext:
    """会话上下文:用户人设原样 + 旧对话摘要 + 最近 CONTEXT_MESSAGES 条原话。

    不在 system prompt 里堆纪律:人设保持原样(高优先级只放「你是谁」),
    复读抑制主要靠采样 penalty;只有嗅到复读迹象(最近回复复用了更早回复的
    说法,或用户明确说「别说了/不说这个」)才在末尾临时补一句提醒。
    """
    messages: list[dict] = [{"role": "system", "content": settings.llm.system_prompt}]
    if summary and summary.strip():
        messages.append(
            {"role": "system", "content": SUMMARY_PREFIX + summary.strip() + SUMMARY_SUFFIX}
        )
    valid = [
        {"role": m["role"], "content": m["content"]}
        for m in history
        if isinstance(m, dict)
        and m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str)
        and _meaningful_message(m["content"])
    ]
    recent = valid[-CONTEXT_MESSAGES:]
    messages += recent
    assistant_texts = [m["content"] for m in recent if m["role"] == "assistant"]
    user_texts = [m["content"] for m in recent if m["role"] == "user"]
    repeat = False
    if len(assistant_texts) >= 2:
        repeat = _looks_like_repeat(
            assistant_texts[-2], assistant_texts[-1]
        ) or _repeats_earlier_phrases(assistant_texts[:-1], assistant_texts[-1])
    if repeat:
        messages.append({"role": "system", "content": REPEAT_REMINDER})
    if user_texts and _STOP_TOPIC_RE.search(user_texts[-1]):
        messages.append({"role": "system", "content": STOP_TOPIC_REMINDER})
    return LLMContext(messages=messages)


# ---------- DeepSeek latest_reminder(日期/地点/平台/语言元信息) ----------

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
REMINDER_LOCATION = "香港"
REMINDER_PLATFORM = "App"  # DeepSeek 只认 Web / App
REMINDER_LANGUAGE = "中文"

try:  # 主机时钟可能是 UTC,日期要按用户所在时区(香港 UTC+8)算
    from zoneinfo import ZoneInfo

    _USER_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001 — Windows 缺 tzdata 时退回固定 +8
    _USER_TZ = timezone(timedelta(hours=8))


def make_latest_reminder(now: datetime | None = None) -> dict:
    """DeepSeek 扩展消息:内容格式固定 <date>,<weekday>,<location>,<platform>,<language>。"""
    now = now or datetime.now(_USER_TZ)
    content = ",".join(
        (
            f"{now:%Y-%m-%d}",
            _WEEKDAYS[now.weekday()],
            REMINDER_LOCATION,
            REMINDER_PLATFORM,
            REMINDER_LANGUAGE,
        )
    )
    return {"role": "latest_reminder", "content": content}


def with_latest_reminder(messages: list[dict], now: datetime | None = None) -> list[dict]:
    """把最新一条 latest_reminder 插到最后一条 user 消息紧前面(旧的删掉,防日期过期)。

    DeepSeek 要求 latest_reminder 必须紧跟 user 消息,否则 400;没有 user 消息时不插。
    """
    kept = [m for m in messages if m.get("role") != "latest_reminder"]
    idx = next((i for i in range(len(kept) - 1, -1, -1) if kept[i].get("role") == "user"), None)
    if idx is None:
        return kept
    return kept[:idx] + [make_latest_reminder(now)] + kept[idx:]


# ---------- 每轮动态提示(时间感知 / 复读 / 停话题 / 短应答承接) ----------

TIME_HINT_PREFIX = "时间提示:"
# 用户用「好/行/OK/收到」这类短应答答应了助手的提议时补的一句
SHORT_ACK_REMINDER = (
    "对方这句是在答应或认可你刚才的提议;简短应一声就好,"
    "别把它当成对你的夸奖,也别把刚才问过的事再重复问一遍。"
)
_ACK_RE = re.compile(
    r"^(?:okay|ok|好呀|好的|好吧|好嘞|好|行吧|行|可以|没问题|收到|是的|是呀|是啊|对呀|对啊|对|嗯嗯|嗯)+$",
    re.IGNORECASE,
)
# 只有用户问起时间/日期、或隔了很久才重新开口时才注入时间提示,
# 否则模型会每轮都「现在十二点半啦…」地报时(实测干扰)。
_TIME_ASK_RE = re.compile(r"几点|点钟|时间|日期|星期几|周几|几号|什么时候|几时")
_TIME_GAP_THRESHOLD = 600  # 秒:超过 10 分钟没说话,重新开口时提醒一次当前时间


def _is_dynamic_note(m: dict) -> bool:
    """上一轮注入的动态提示(每次调用前全部剥掉重新算,防止过期)。"""
    if m.get("role") == "latest_reminder":
        return True
    if m.get("role") != "system":
        return False
    content = m.get("content") or ""
    return content in (REPEAT_REMINDER, STOP_TOPIC_REMINDER, SHORT_ACK_REMINDER) or content.startswith(
        TIME_HINT_PREFIX
    )


def is_short_ack(text: str) -> bool:
    """「好/行/OK/收到/对呀对呀」这类只表示答应的短回应。"""
    bare = _bare(text).lower()
    return bool(bare) and len(bare) <= 12 and bool(_ACK_RE.match(bare))


def _human_gap(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)} 秒"
    if seconds < 3600:
        return f"{int(round(seconds / 60))} 分钟"
    if seconds < 86400:
        return f"{round(seconds / 3600, 1):g} 小时"
    return f"{int(round(seconds / 86400))} 天"


def make_time_hint(now: datetime, gap_seconds: float | None = None) -> dict:
    text = f"{TIME_HINT_PREFIX}现在是 {now:%H:%M}"
    if gap_seconds is not None and gap_seconds >= _TIME_GAP_THRESHOLD:
        text += f",距离上一条消息约 {_human_gap(gap_seconds)}"
    text += "。"
    return {"role": "system", "content": text}


def _should_include_time_hint(
    last_user: str, gap_seconds: float | None, has_history: bool
) -> bool:
    """时间提示只在需要时注入:用户问起时间/日期、隔了很久重开、或会话还没聊过。"""
    if not has_history:
        return True
    if gap_seconds is not None and gap_seconds >= _TIME_GAP_THRESHOLD:
        return True
    return bool(_TIME_ASK_RE.search(last_user or ""))


def decorate_turn_messages(
    messages: list[dict],
    *,
    now: datetime | None = None,
    gap_seconds: float | None = None,
) -> list[dict]:
    """每次 LLM 调用前刷新动态提示(时间/日期元信息/条件提醒),全部插在最后一条 user 前面。

    这些提示只在本次调用有效:下一轮先剥掉旧的全部重算,所以时间不会过期。
    时间提示按需注入(问时间/长间隔/首轮),避免模型每轮都主动报时。
    """
    now = now or datetime.now(_USER_TZ)
    base = [m for m in messages if not _is_dynamic_note(m)]
    idx = next((i for i in range(len(base) - 1, -1, -1) if base[i].get("role") == "user"), None)
    if idx is None:
        return base
    assistant_texts = [
        m["content"]
        for m in base
        if m.get("role") == "assistant"
        and isinstance(m.get("content"), str)
        and _meaningful_message(m["content"])
    ]
    last_user = base[idx].get("content") or ""
    has_history = any(
        m.get("role") in ("user", "assistant") for m in base[:idx]
    )
    notes: list[dict] = []
    if _should_include_time_hint(last_user, gap_seconds, has_history):
        notes.append(make_time_hint(now, gap_seconds))
    repeat = False
    if len(assistant_texts) >= 2:
        repeat = _looks_like_repeat(
            assistant_texts[-2], assistant_texts[-1]
        ) or _repeats_earlier_phrases(assistant_texts[:-1], assistant_texts[-1])
    if repeat:
        notes.append({"role": "system", "content": REPEAT_REMINDER})
    if _STOP_TOPIC_RE.search(last_user):
        notes.append({"role": "system", "content": STOP_TOPIC_REMINDER})
    if assistant_texts and is_short_ack(last_user):
        notes.append({"role": "system", "content": SHORT_ACK_REMINDER})
    notes.append(make_latest_reminder(now))  # 必须紧跟 user
    return base[:idx] + notes + base[idx:]


class LatestReminderInjector(FrameProcessor):
    """每次 LLM 调用前刷新动态提示:时间/日期元信息 + 复读/停话题/短应答提醒。

    注入的默认由用户元信息 role 承载,其余是临时 system 消息,
    都紧贴最后一条 user;每轮重算,不会在上下文里累积过期副本。
    """

    def __init__(self, *, initial_last_ts: float | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._last_ts = initial_last_ts  # 上一条消息的时间戳(epoch 秒),用于算间隔

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            now = datetime.now(_USER_TZ)
            gap = (now.timestamp() - self._last_ts) if self._last_ts else None
            frame.context.set_messages(
                decorate_turn_messages(
                    frame.context.get_messages(), now=now, gap_seconds=gap
                )
            )
            self._last_ts = now.timestamp()
        await self.push_frame(frame, direction)


def build_pipeline(
    *,
    settings: Settings,
    engine,
    tts_engine,
    transport: BaseTransport,
    context: LLMContext,
    llm: FrameProcessor,
    speed: float | None = None,
    last_message_ts: float | None = None,
) -> tuple[Pipeline, LLMContextAggregatorPair]:
    aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                start=[ExternalUserTurnStartStrategy(enable_interruptions=True)],
                stop=[ExternalUserTurnStopStrategy()],
            ),
        ),
    )

    interrupt_event = asyncio.Event()

    processors: list[FrameProcessor] = [
        transport.input(),
        ClientMessageRouter(),
    ]
    stt = create_stt_service(settings, engine)
    if stt is not None:
        processors.append(UtteranceSTTService(stt))
    processors += [
        aggregator.user(),
        LatestReminderInjector(initial_last_ts=last_message_ts),
        llm,
        BotTextRelay(),
    ]
    tts = create_tts_service(
        settings, tts_engine, speed=speed, should_stop=interrupt_event.is_set
    )
    if tts is not None:
        processors.append(SentenceTTSSpeaker(tts, cancel=interrupt_event))
    processors += [
        transport.output(),
        aggregator.assistant(),
    ]
    return Pipeline(processors), aggregator
