"""summary.py 单测:请求拼装与响应解析(不真的调 LLM)。"""

import voice_chat.summary as summary_module
from voice_chat.settings import Settings
from voice_chat.summary import summarize_conversation


class _FakeResp:
    status_code = 200
    text = ""

    def json(self):
        return {"choices": [{"message": {"content": "  新摘要  "}}]}


class _FakeClient:
    last: dict = {}

    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def post(self, url, json=None, headers=None):  # noqa: A002
        _FakeClient.last = {"url": url, "json": json, "headers": headers}
        return _FakeResp()


def _settings():
    return Settings.from_env(
        {"LLM_API_KEY": "sk-test", "LLM_BASE_URL": "https://api.deepseek.com/v1"}
    )


def test_summarize_builds_prompt_and_parses(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    out = summarize_conversation(
        _settings(),
        "旧摘要",
        [{"role": "user", "content": "我叫小明"}, {"role": "assistant", "content": "你好小明"}],
    )
    assert out == "新摘要"
    req = _FakeClient.last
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
    summarize_conversation(
        _settings(),
        "",
        [
            {"role": "user", "content": "刚回来", "ts": 1798807559931},
            {"role": "assistant", "content": "回来啦"},
        ],
    )
    prompt = _FakeClient.last["json"]["messages"][1]["content"]
    assert "[01-01 20:45]" in prompt
    assert "用户: 刚回来" in prompt


def test_summarize_without_messages_keeps_previous(monkeypatch):
    monkeypatch.setattr(summary_module.httpx, "Client", _FakeClient)
    assert summarize_conversation(_settings(), " 旧摘要 ", []) == "旧摘要"
