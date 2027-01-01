"""旧对话滚动摘要:把超出上下文窗口的早期消息压缩成一段文字,供后续会话继续引用。

调用 OpenAI 兼容的 /chat/completions(与语音管线同一个 LLM 配置),非流式一次调用。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx

from .settings import Settings

_HKT = timezone(timedelta(hours=8))

SUMMARY_SYSTEM_PROMPT = (
    "你是语音陪伴助手的记忆整理员。把「已有摘要」和「新增对话」增量合并成一份结构化记忆,"
    "只记录与用户有关的事,不写助手怎么回应。\n"
    "严格按下面 5 栏的先后顺序输出 Markdown,栏目标题一字不改,不增删栏目:\n"
    "## 1. 本次对话主线\n"
    "（今天聊的核心事情是什么、怎么开始的）\n"
    "## 2. 关键事件时间线\n"
    "- [起初] ...\n"
    "- [中间] ...\n"
    "- [刚才] ...\n"
    "（按时间先后写,插曲和转折不能跳过）\n"
    "## 3. 情绪变化轨迹\n"
    "（用户情绪从什么状态 → 因为什么变成什么状态 → 现在是什么状态）\n"
    "## 4. 关键事实与细节\n"
    "（人名、地点、时间、数字、约定、偏好原样保留,禁止模糊概括）\n"
    "## 5. 接续断点\n"
    "（最后一句话停在什么具体问题或情绪上,下一轮怎么自然接住）\n"
    "规则:\n"
    "- 只记用户的事和发生的事件,不要写助手说了什么、怎么回应的。\n"
    "- 增量合并:旧摘要里已有的事件、顺序和事实必须保留,把新增对话按时间先后接在时间线后面,"
    "并更新情绪轨迹和接续断点;不要重排旧事件,不要漏掉中间发生的事。\n"
    "- 对话里的时间戳([月-日 时:分])要用来排顺序,涉及日期要写清楚。\n"
    "- 某栏没有内容就写「暂无」,不要编造。\n"
    "- 中文,第三人称,全文不超过 800 字。"
)


class SummaryError(RuntimeError):
    """摘要生成失败(网络/上游返回异常)。"""


def _stamp(ts: object) -> str:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(float(ts) / 1000, _HKT)
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.strftime("[%m-%d %H:%M] ")


def _transcript(messages: list[dict]) -> str:
    lines: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        lines.append(f"{_stamp(m.get('ts'))}{'用户' if role == 'user' else '助手'}: {content}")
    return "\n".join(lines)


def summarize_conversation(settings: Settings, previous: str, messages: list[dict]) -> str:
    """把 previous 摘要与 messages 合并成新摘要,返回摘要文本。"""
    cfg = settings.llm
    transcript = _transcript(messages)
    if not transcript:
        return (previous or "").strip()
    parts: list[str] = []
    if previous and previous.strip():
        parts.append(f"已有摘要:\n{previous.strip()}")
    parts.append(f"新增对话:\n{transcript}")
    parts.append("请输出合并后的新摘要。")
    payload: dict = {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n".join(parts)},
        ],
        "max_tokens": 900,
        "temperature": 0,
        "stream": False,
    }
    if getattr(settings, "llm_thinking_disabled", False):
        payload["thinking"] = {"type": "disabled"}
    headers = {"Authorization": f"Bearer {cfg.api_key or 'not-needed'}"}
    url = f"{cfg.base_url.rstrip('/')}/chat/completions"
    try:
        with httpx.Client(timeout=min(cfg.timeout_ms / 1000, 60.0)) as client:
            resp = client.post(url, json=payload, headers=headers)
    except Exception as e:  # noqa: BLE001
        raise SummaryError(f"请求 LLM 失败:{e}") from e
    if resp.status_code != 200:
        raise SummaryError(f"LLM 返回 {resp.status_code}: {resp.text[:200]}")
    try:
        text = resp.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, ValueError, TypeError) as e:
        raise SummaryError(f"LLM 返回格式异常:{e}") from e
    return text.strip()
