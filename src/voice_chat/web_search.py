"""网页搜索工具(ddgs,免费无 key):给语音助手查天气/新闻等实时信息。

只有模型判断「需要联网」时才会被调用;返回结果压成几句短摘要交给模型,
模型再组织成适合朗读的一两句话。
"""

from __future__ import annotations

import asyncio

from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.services.llm_service import FunctionCallParams

MAX_RESULTS = 4
SNIPPET_CHARS = 160
LITE_URL = "https://lite.duckduckgo.com/lite/"
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ai-voice-chat/1.0"


def _parse_lite_html(text: str, max_results: int = MAX_RESULTS) -> list[dict]:
    """解析 DuckDuckGo lite 页面:result-link 是标题,same-index 的 td 是摘要。"""
    from lxml import html

    doc = html.fromstring(text)
    links = doc.xpath("//a[contains(@class,'result-link')]")
    snippets = doc.xpath("//td[contains(@class,'result-snippet')]")
    out = []
    for i, a in enumerate(links[:max_results]):
        title = " ".join(a.text_content().split())
        if not title:
            continue
        body = " ".join(snippets[i].text_content().split()) if i < len(snippets) else ""
        out.append({"title": title, "body": body})
    return out


def _search_sync(query: str, max_results: int = MAX_RESULTS) -> list[dict]:
    """同步抓 DuckDuckGo lite(ddgs 库在本机网络下多引擎超时,改为直连 lite 页)。"""
    import httpx

    resp = httpx.get(
        LITE_URL,
        params={"q": query},
        timeout=6.0,
        follow_redirects=True,
        headers={"User-Agent": _UA},
    )
    resp.raise_for_status()
    return _parse_lite_html(resp.text, max_results=max_results)


async def search_web(query: str) -> str:
    """搜索网页并整理成给模型看的紧凑文本。"""
    try:
        results = await asyncio.to_thread(_search_sync, query)
    except Exception as e:  # noqa: BLE001 — 搜索失败也要让模型说人话
        return f"搜索失败:{e}"
    if not results:
        return "没有搜到相关结果。"
    lines = []
    for i, item in enumerate(results[:MAX_RESULTS], 1):
        title = (item.get("title") or "").strip()
        body = " ".join((item.get("body") or "").split())
        lines.append(f"{i}. {title}:{body[:SNIPPET_CHARS]}")
    return "\n".join(lines)


async def handle_web_search(params: FunctionCallParams) -> None:
    """pipecat 工具回调:拿 query → 搜索 → result_callback 回给 LLM。"""
    query = str((params.arguments or {}).get("query") or "").strip()
    if not query:
        await params.result_callback("缺少搜索关键词。")
        return
    await params.result_callback(await search_web(query))


WEB_SEARCH_SCHEMA = FunctionSchema(
    name="web_search",
    description=(
        "联网搜索网页,查最新或实时信息(天气、新闻、比分、价格、日期相关的事实等)。"
        "用户问日常闲聊或常识时不要调用;需要查的时候先用一句话说『我查一下』再调用,"
        "拿到结果后用自己的话简短说出来。"
    ),
    properties={
        "query": {
            "type": "string",
            "description": "搜索关键词,尽量简短具体(如『香港天气今天』『NBA 比分』)",
        }
    },
    required=["query"],
    handler=handle_web_search,
)
