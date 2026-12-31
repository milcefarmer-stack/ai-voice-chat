"""旧对话滚动摘要:把超出上下文窗口的早期消息压缩成一段文字,供后续会话继续引用。

调用 OpenAI 兼容的 /chat/completions(与语音管线同一个 LLM 配置),非流式一次调用。
"""

from __future__ import annotations

import httpx

from .settings import Settings

SUMMARY_SYSTEM_PROMPT = (
    "你是语音助手的记忆整理员。把「已有摘要」和「新增对话」合并成一段新的摘要,"
    "只记录关于用户本人的信息:身份、偏好、约定、计划、未完成的话题和重要事实,"
    "去掉寒暄和重复内容。不要记录助手说了什么、怎么回应的,也不要写助手没做到什么,"
    "旧摘要里这类内容一并删掉。用第三人称中文陈述,不超过 200 字,不要加标题或列表符号。"
)


class SummaryError(RuntimeError):
    """摘要生成失败(网络/上游返回异常)。"""


def _transcript(messages: list[dict]) -> str:
    lines: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        lines.append(f"{'用户' if role == 'user' else '助手'}: {content}")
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
        "max_tokens": 400,
        "temperature": 0.3,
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
