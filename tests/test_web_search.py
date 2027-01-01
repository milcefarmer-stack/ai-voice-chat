"""web_search 工具测试:不联网,打桩 _search_sync 验证格式化/异常处理/函数回调。"""

import asyncio

from voice_chat import web_search


def test_search_web_formats_results(monkeypatch):
    monkeypatch.setattr(
        web_search,
        "_search_sync",
        lambda query, max_results=4: [
            {"title": "香港天文台", "body": "今天多云\n18 度，有微风。"},
            {"title": "天气预报", "body": "明日转晴。"},
        ],
    )
    out = asyncio.run(web_search.search_web("香港 天气"))
    assert "1. 香港天文台" in out
    assert "今天多云 18 度，有微风。" in out
    assert "2. 天气预报" in out


def test_search_web_handles_empty_and_error(monkeypatch):
    monkeypatch.setattr(web_search, "_search_sync", lambda query, max_results=4: [])
    assert "没有搜到" in asyncio.run(web_search.search_web("不存在的问题"))

    def boom(query, max_results=4):
        raise RuntimeError("network down")

    monkeypatch.setattr(web_search, "_search_sync", boom)
    out = asyncio.run(web_search.search_web("香港 天气"))
    assert "搜索失败" in out and "network down" in out


class _FakeParams:
    def __init__(self, query: str) -> None:
        self.arguments = {"query": query}
        self.result = None

    async def result_callback(self, result: str) -> None:
        self.result = result


async def test_handler_answers_with_search_results(monkeypatch):
    monkeypatch.setattr(
        web_search,
        "_search_sync",
        lambda query, max_results=4: [{"title": "香港天气", "body": "多云 18 度"}],
    )
    params = _FakeParams("香港 天气")
    await web_search.handle_web_search(params)
    assert "香港天气" in params.result
    assert "多云 18 度" in params.result


async def test_handler_rejects_empty_query():
    params = _FakeParams("   ")
    await web_search.handle_web_search(params)
    assert "缺少搜索关键词" in params.result


def test_parse_lite_html_extracts_title_and_snippet():
    page = """
    <table>
      <tr><td><a class="result-link" href="//duckduckgo.com/l/?uddg=x">香港天文台</a></td></tr>
      <tr><td class="result-snippet">今天多云 18 度，有微风。</td></tr>
      <tr><td><a class="result-link" href="//duckduckgo.com/l/?uddg=y">天气预报</a></td></tr>
      <tr><td class="result-snippet">明日转晴。</td></tr>
    </table>
    """
    rows = web_search._parse_lite_html(page, max_results=2)
    assert [r["title"] for r in rows] == ["香港天文台", "天气预报"]
    assert rows[0]["body"] == "今天多云 18 度，有微风。"


def test_schema_declares_query_parameter():
    schema = web_search.WEB_SEARCH_SCHEMA
    assert schema.name == "web_search"
    assert schema.required == ["query"]
    assert "query" in schema.properties


def test_context_advertises_web_search_tool():
    from voice_chat.context import build_context
    from voice_chat.settings import Settings

    settings = Settings.from_env(
        {
            "LLM_API_KEY": "sk-test",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "SYSTEM_PROMPT": "你是小暖",
        }
    )
    ctx = build_context(settings, [{"role": "user", "content": "你好"}])
    names = [t.name for t in ctx.tools.standard_tools]
    assert "web_search" in names
    # 思考模式开启时不能带工具:DeepSeek 思考模式的工具调用需要回传 reasoning_content
    ctx_no_tools = build_context(settings, [{"role": "user", "content": "你好"}], with_tools=False)
    assert not getattr(ctx_no_tools, "tools", None) or not getattr(
        ctx_no_tools.tools, "standard_tools", []
    )
