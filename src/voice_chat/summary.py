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


PINNED_TAG = "pinned-facts"
MAX_PINNED_FACTS = 12
MAX_PINNED_CHARS = 60

PINNED_SYSTEM_PROMPT = (
    "你是记忆整理员,负责维护一份「固定事实清单」,它不会随对话压缩丢失。\n"
    "输入是「已有固定事实」和「新增对话」,输出更新后的清单,每行一条,格式严格为:\n"
    "- [类型] 内容\n"
    "类型只能是:约定、禁忌、人物、偏好、待办、事实。\n"
    "只保留以后还用得上的:时间约定、不想聊的雷区、关键人物/宠物、重要偏好、待办、"
    "身份住址工作等长期事实。不要写寒暄、一次性闲聊、助手说的话。\n"
    "已有条目原样保留,除非新增对话明确更新或取消了它;新条目追加在后面。\n"
    f"最多 {MAX_PINNED_FACTS} 条,每条不超过 40 字。一条都没有时只输出 NONE。"
)


def split_pinned(summary: str) -> tuple[str, list[str]]:
    """把摘要正文和 <pinned-facts> 固定事实块拆开。"""
    text = summary or ""
    start = text.find(f"<{PINNED_TAG}>")
    if start == -1:
        return text, []
    end = text.find(f"</{PINNED_TAG}>", start)
    block = text[start + len(PINNED_TAG) + 2 : end if end != -1 else len(text)]
    facts = [line.strip() for line in block.splitlines() if line.strip().startswith("- [")]
    main = (text[:start] + (text[end + len(PINNED_TAG) + 3 :] if end != -1 else "")).strip()
    return main, facts


def _parse_facts(text: str) -> list[str] | None:
    """解析抽取结果;NONE 返回空清单,格式不认识返回 None。"""
    stripped = text.strip()
    if stripped.upper() == "NONE":
        return []
    facts: list[str] = []
    for line in stripped.splitlines():
        line = line.strip()
        if line.startswith("- [") and "]" in line:
            facts.append(line[:MAX_PINNED_CHARS])
    return facts or None


def _post_chat(settings: Settings, system: str, user: str, max_tokens: int) -> str:
    cfg = settings.llm
    payload: dict = {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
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
        return resp.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, ValueError, TypeError) as e:
        raise SummaryError(f"LLM 返回格式异常:{e}") from e


def extract_pinned_facts(
    settings: Settings, previous_facts: list[str], messages: list[dict]
) -> list[str]:
    """单独一次轻量抽取,维护固定事实清单。"""
    transcript = _transcript(messages)
    if not transcript:
        return list(previous_facts)
    parts = [f"已有固定事实:\n{chr(10).join(previous_facts) if previous_facts else '（无）'}"]
    parts.append(f"新增对话:\n{transcript}")
    text = _post_chat(settings, PINNED_SYSTEM_PROMPT, "\n\n".join(parts), 300)
    parsed = _parse_facts(text)
    if parsed is None:
        return list(previous_facts)
    return parsed[:MAX_PINNED_FACTS]


def _append_pinned(text: str, facts: list[str]) -> str:
    if not facts:
        return text
    block = "\n".join(facts)
    return f"{text}\n\n<{PINNED_TAG}>\n{block}\n</{PINNED_TAG}>"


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
    """把 previous 摘要与 messages 增量合并成新摘要,并硬性回拼固定事实块。"""
    transcript = _transcript(messages)
    if not transcript:
        return (previous or "").strip()
    prev_main, prev_facts = split_pinned(previous)
    parts: list[str] = []
    if prev_main.strip():
        parts.append(f"已有摘要:\n{prev_main.strip()}")
    parts.append(f"新增对话:\n{transcript}")
    parts.append("请输出合并后的新摘要。")
    text = _post_chat(settings, SUMMARY_SYSTEM_PROMPT, "\n\n".join(parts), 900).strip()
    try:
        facts = extract_pinned_facts(settings, prev_facts, messages)
    except Exception:  # noqa: BLE001 — 抽取失败只丢新事实,不能把整次摘要搞挂
        facts = prev_facts
    return _append_pinned(text, facts)
