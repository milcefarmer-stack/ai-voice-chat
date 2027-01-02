"""对话上下文的构造与每轮动态提示。

职责:
- build_context:会话开始时装配种子上下文(人设 + 旧对话摘要 + 最近 24 条原话)
- decorate_turn_messages:每次 LLM 调用前刷新动态提示(时间/日期元信息/条件提醒)
- 结构统一用标签包裹(<persona> / <memory> / <reminder> / <time>),
  让模型清楚区分「你是谁 / 背景资料 / 临时提醒 / 此刻时间」,不混成一坨纯文本。

纪律:动态提示只在本次调用有效,下一轮先剥旧的全量重算,不往人设里堆规则。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from pipecat.frames.frames import Frame, LLMContextFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from .settings import Settings
from .web_search import WEB_SEARCH_SCHEMA

CONTEXT_MESSAGES = 24  # 原样带入上下文的最近消息条数(约 12 轮对话)
MEMORY_NOTE = (
    "以上是更早聊天的背景资料,只用来理解语境,不需要主动提起;"
    "除非对方主动问起相关的旧事,否则自然接着当下的话说就好。"
)

# 只在「检测到复读」时临时补的一句提醒,不写进 system prompt、也不是每轮都发
REPEAT_REMINDER = (
    "你最近几轮反复用相似的说法(甚至把对方刚说过的处境换词说回来)。"
    "这一轮换个说法,直接接对方现在说的这句,别再复述上一句或旧内容。"
)
# 用户明确表示不想再聊前面的事时补的提醒
STOP_TOPIC_REMINDER = (
    "对方刚说不想聊前面那件事了,同意一句就带过,别再提那件事的内容,顺着他的新话题走。"
)
# 用户用「好/行/OK/收到」这类短应答答应了助手的提议时补的一句
SHORT_ACK_REMINDER = (
    "对方这句是在答应或认可你刚才的提议;简短应一声就好,"
    "别把它当成对你的夸奖,也别把刚才问过的事再重复问一遍。"
)

_STOP_TOPIC_RE = re.compile(
    r"(别|不要|甭|不用)\s*(再)?(说|讲|提|聊)|"
    r"(不想|别再)\s*(聊|说|讲|提)|"
    r"不讲这个|不说这个|别说认识|换个话题|说点别的"
)
_ACK_RE = re.compile(
    r"^(?:okay|ok|好呀|好的|好吧|好嘞|好|行吧|行|可以|没问题|收到|是的|是呀|是啊|对呀|对啊|对|嗯嗯|嗯)+$",
    re.IGNORECASE,
)
# 只有用户问起时间/日期、或隔了很久才重新开口时才注入时间提示,
# 否则模型会每轮都「现在十二点半啦…」地报时(实测干扰)。
_TIME_ASK_RE = re.compile(r"几点|点钟|时间|日期|星期几|周几|几号|什么时候|几时")
_TIME_GAP_THRESHOLD = 600  # 秒:超过 10 分钟没说话,重新开口时提醒一次当前时间

# 识别里的纯标点/语气噪音(如 ".", "嗯。", "…")不算对话内容,不进上下文,
# 否则模型会以为对方一直在嗯嗯啊啊,跟着复读。
_WORD_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_PUNCT_RE = re.compile(r"[\s。，、！？；：,.!?;:…~—\-「」“”\"'()（）]+")

# 极短纯语气词(嗯/啊/哦…):识别出来是这些就当噪音,不发起话轮。
# 注意「对呀/是啊/好的/是的是的」这类是真正的回答,不能被当成语气词丢掉,
# 否则用户答了话却等不到回应("怎么不继续了")。
_INTERJECTIONS = set("嗯啊哦噢喔呃额唉哎诶唔哈呵嘿嘛呀吧呢哼")

# ---------- 标签边界 ----------

PERSONA_TAG = "persona"
MEMORY_TAG = "memory"
SUMMARY_TAG = "summary"
NOTE_TAG = "note"
REMINDER_TAG = "reminder"
TIME_TAG = "time"
_LATEST_REMINDER_ROLE = "latest_reminder"


def _wrap(tag: str, body: str) -> str:
    return f"<{tag}>\n{body.strip()}\n</{tag}>"


def _tagged_message(tag: str, body: str) -> dict:
    return {"role": "system", "content": _wrap(tag, body)}


def _meaningful_message(text: str) -> bool:
    return bool(_WORD_RE.search(text or ""))


def is_filler(text: str) -> bool:
    """整句只是 1–2 个纯语气字(如「嗯」「嗯嗯」「啊」)才算噪音。"""
    bare = _PUNCT_RE.sub("", text or "")
    if not bare or len(bare) > 2:
        return False
    return all(ch in _INTERJECTIONS for ch in bare)


def is_noise(text: str) -> bool:
    """不该发起话轮的内容:空、纯标点/符号、或只有一两个语气字。

    「.」「…」这类识别残片以前会被当成一轮话(模型只好接着上一轮复述),
    打字路径也一样,统一在这里拦掉。
    """
    return not _meaningful_message(text) or is_filler(text)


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
    for x, y in zip(a, b, strict=False):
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


def _repeats_earlier_phrases(earlier: list[str], last: str, n: int = 3, min_hits: int = 2) -> bool:
    """最近这条助手回复里,是否成段复用了更早回复里的说法(模板句/旧处境)。"""
    text = _bare(last)
    if len(text) < n or not earlier:
        return False
    pool = "".join(_bare(t) for t in earlier)
    grams = {text[i : i + n] for i in range(len(text) - n + 1)}
    hits = {g for g in grams if g in pool}
    return len(hits) >= min_hits


def is_short_ack(text: str) -> bool:
    """「好/行/OK/收到/对呀对呀」这类只表示答应的短回应。"""
    bare = _bare(text).lower()
    return bool(bare) and len(bare) <= 12 and bool(_ACK_RE.match(bare))


def build_context(
    settings: Settings,
    history: list[dict],
    summary: str | None = None,
    *,
    with_tools: bool = True,
    system_prompt: str | None = None,
) -> LLMContext:
    """会话种子上下文:<persona> + <memory> + 最近 CONTEXT_MESSAGES 条原话。

    人设原样包在 <persona> 里(高优先级只放「你是谁」),旧对话摘要包在
    <memory> 里;复读/停话题/短应答等提醒不在这里,由每轮动态注入。
    system_prompt 不传时用 settings.llm.system_prompt(会话可传 soul.md 的内容)。
    """
    persona = system_prompt if system_prompt is not None else settings.llm.system_prompt
    messages: list[dict] = [{"role": "system", "content": _wrap(PERSONA_TAG, persona)}]
    if summary and summary.strip():
        memory = (
            f"<{MEMORY_TAG}>\n"
            f"<{SUMMARY_TAG}>{summary.strip()}</{SUMMARY_TAG}>\n"
            f"<{NOTE_TAG}>{MEMORY_NOTE}</{NOTE_TAG}>\n"
            f"</{MEMORY_TAG}>"
        )
        messages.append({"role": "system", "content": memory})
    valid = [
        {"role": m["role"], "content": m["content"]}
        for m in history
        if isinstance(m, dict)
        and m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str)
        and _meaningful_message(m["content"])
    ]
    messages += valid[-CONTEXT_MESSAGES:]
    if not with_tools:
        # DeepSeek 思考模式下工具调用必须回传 reasoning_content,pipecat 没保留,
        # 第二轮会 400;所以思考开着时不带工具(搜索和思考暂时二选一)
        return LLMContext(messages=messages)
    # 联网搜索工具:模型自己判断要不要用(FunctionSchema 带 handler,LLM 服务自动注册)
    return LLMContext(messages=messages, tools=[WEB_SEARCH_SCHEMA])


# ---------- DeepSeek latest_reminder(日期/地点/平台/语言元信息) ----------

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
REMINDER_LOCATION = "香港"
REMINDER_PLATFORM = "App"  # DeepSeek 只认 Web / App
REMINDER_LANGUAGE = "中文"

try:  # 主机时钟可能是 UTC,时间要按用户所在时区(香港 UTC+8)算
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
    return {"role": _LATEST_REMINDER_ROLE, "content": content}


def with_latest_reminder(messages: list[dict], now: datetime | None = None) -> list[dict]:
    """把最新一条 latest_reminder 插到最后一条 user 消息紧前面(旧的删掉,防日期过期)。

    DeepSeek 要求 latest_reminder 必须紧跟 user 消息,否则 400;没有 user 消息时不插。
    """
    kept = [m for m in messages if m.get("role") != _LATEST_REMINDER_ROLE]
    idx = next((i for i in range(len(kept) - 1, -1, -1) if kept[i].get("role") == "user"), None)
    if idx is None:
        return kept
    return kept[:idx] + [make_latest_reminder(now)] + kept[idx:]


def _is_dynamic_note(m: dict) -> bool:
    """上一轮注入的动态提示(每次调用前全部剥掉重新算,防止过期)。"""
    if m.get("role") == _LATEST_REMINDER_ROLE:
        return True
    if m.get("role") != "system":
        return False
    content = (m.get("content") or "").lstrip()
    return content.startswith(f"<{TIME_TAG}>") or content.startswith(f"<{REMINDER_TAG}>")


def _human_gap(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)} 秒"
    if seconds < 3600:
        return f"{int(round(seconds / 60))} 分钟"
    if seconds < 86400:
        return f"{round(seconds / 3600, 1):g} 小时"
    return f"{int(round(seconds / 86400))} 天"


def make_time_hint(now: datetime, gap_seconds: float | None = None) -> dict:
    text = f"现在是 {now:%H:%M}"
    if gap_seconds is not None and gap_seconds >= _TIME_GAP_THRESHOLD:
        text += f",距离上一条消息约 {_human_gap(gap_seconds)}"
    return _tagged_message(TIME_TAG, text + "。")


def _should_include_time_hint(last_user: str, gap_seconds: float | None, has_history: bool) -> bool:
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
    has_history = any(m.get("role") in ("user", "assistant") for m in base[:idx])
    notes: list[dict] = []
    if _should_include_time_hint(last_user, gap_seconds, has_history):
        notes.append(make_time_hint(now, gap_seconds))
    repeat = False
    if len(assistant_texts) >= 2:
        repeat = _looks_like_repeat(
            assistant_texts[-2], assistant_texts[-1]
        ) or _repeats_earlier_phrases(assistant_texts[:-1][-4:], assistant_texts[-1])
    if repeat:
        notes.append(_tagged_message(REMINDER_TAG, REPEAT_REMINDER))
    if _STOP_TOPIC_RE.search(last_user):
        notes.append(_tagged_message(REMINDER_TAG, STOP_TOPIC_REMINDER))
    if assistant_texts and is_short_ack(last_user):
        notes.append(_tagged_message(REMINDER_TAG, SHORT_ACK_REMINDER))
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
                decorate_turn_messages(frame.context.get_messages(), now=now, gap_seconds=gap)
            )
            self._last_ts = now.timestamp()
        await self.push_frame(frame, direction)
