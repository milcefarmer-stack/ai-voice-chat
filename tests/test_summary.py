"""summary.py 单测:请求拼装与响应解析(不真的调 LLM)。"""

import voice_chat.summary as summary_module
from voice_chat.settings import Settings
from voice_chat.summary import split_pinned, summarize_conversation


class _FakeResp:
    status_code = 200
    text = ""

    def __init__(self, content: str = "  新摘要  "):
        self._content = content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class _FakeClient:
    last: dict = {}
    calls: list[dict] = []
    contents: list[str] = []
    fail_on_call: int | None = None

    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def post(self, url, json=None, headers=None):  # noqa: A002
        idx = len(_FakeClient.calls)
        call = {"url": url, "json": json, "headers": headers}
        _FakeClient.calls.append(call)
        _FakeClient.last = call
        if _FakeClient.fail_on_call == idx:
            raise RuntimeError("提取失败")
        content = _FakeClient.contents[idx] if idx < len(_FakeClient.contents) else "新摘要"
        return _FakeResp(content)


def _reset(contents: list[str] | None = None, fail_on_call: int | None = None):
    _FakeClient.last = {}
    _FakeClient.calls = []
    _FakeClient.contents = contents or []
    _FakeClient.fail_on_call = fail_on_call


def _settings():
    return Settings.from_env(
        {"LLM_API_KEY": "sk-test", "LLM_BASE_URL": "https://api.deepseek.com/v1"}
    )


def test_summarize_builds_prompt_and_parses(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    _reset()
    out = summarize_conversation(
        _settings(),
        "旧摘要",
        [{"role": "user", "content": "我叫小明"}, {"role": "assistant", "content": "你好小明"}],
    )
    assert out == "新摘要"
    req = _FakeClient.calls[0]
    assert req["url"].endswith("/chat/completions")
    prompt = req["json"]["messages"][1]["content"]
    assert "旧摘要" in prompt
    assert "用户: 我叫小明" in prompt
    assert "助手: 你好小明" in prompt
    system = req["json"]["messages"][0]["content"]
    for section in (
        "本次对话主线",
        "关键事件时间线",
        "情绪变化轨迹",
        "关键事实与细节",
        "接续断点",
    ):
        assert section in system
    assert "[起初]" in system and "[刚才]" in system
    # 固定栏目 + 零温度,不随机改写顺序
    assert req["json"]["temperature"] == 0
    assert req["json"]["max_tokens"] >= 800


def test_transcript_keeps_message_timestamps(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    _reset()
    summarize_conversation(
        _settings(),
        "",
        [
            {"role": "user", "content": "刚回来", "ts": 1798807559931},
            {"role": "assistant", "content": "回来啦"},
        ],
    )
    prompt = _FakeClient.calls[0]["json"]["messages"][1]["content"]
    assert "[01-01 20:45]" in prompt
    assert "用户: 刚回来" in prompt


def test_pinned_facts_appended_by_code(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    _reset(["## 1. 主线\n聊送东西", "- [约定] 明早 8 点叫我\n- [禁忌] 别聊工作"])
    out = summarize_conversation(
        _settings(),
        "## 1. 主线\n旧事\n\n<pinned-facts>\n- [人物] 猫叫豆豆\n</pinned-facts>",
        [{"role": "user", "content": "明早八点记得叫我"}],
    )
    assert out.startswith("## 1. 主线")
    assert "<pinned-facts>" in out and out.rstrip().endswith("</pinned-facts>")
    assert "- [约定] 明早 8 点叫我" in out
    # 摘要器只看到正文,旧固定事实块不会混进正文重写
    summary_prompt = _FakeClient.calls[0]["json"]["messages"][1]["content"]
    assert "<pinned-facts>" not in summary_prompt
    # 提取器看到旧固定事实 + 新对话
    extract_prompt = _FakeClient.calls[1]["json"]["messages"][1]["content"]
    assert "- [人物] 猫叫豆豆" in extract_prompt
    assert "明早八点记得叫我" in extract_prompt


def test_pinned_facts_kept_when_extraction_fails(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    _reset(["## 1. 主线\n新正文"], fail_on_call=1)
    out = summarize_conversation(
        _settings(),
        "旧正文\n\n<pinned-facts>\n- [约定] 明早 8 点叫我\n</pinned-facts>",
        [{"role": "user", "content": "嗯"}],
    )
    assert out.startswith("## 1. 主线\n新正文")
    assert "- [约定] 明早 8 点叫我" in out


def test_split_pinned_extracts_and_strips_block():
    main, facts = split_pinned("正文\n\n<pinned-facts>\n- [约定] 八点叫我\n- [偏好] 不吃香菜\n</pinned-facts>")
    assert main.strip() == "正文"
    assert facts == ["- [约定] 八点叫我", "- [偏好] 不吃香菜"]
    assert split_pinned("没有块") == ("没有块", [])


def test_summarize_without_messages_keeps_previous(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    _reset()
    assert summarize_conversation(_settings(), " 旧摘要 ", []) == "旧摘要"
