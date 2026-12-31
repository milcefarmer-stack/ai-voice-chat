"""管线组装测试:不启动,只验证处理器链与上下文种子装配正确。"""

import pytest

from voice_chat.pipeline import (
    build_context,
    build_pipeline,
    make_latest_reminder,
    with_latest_reminder,
)
from voice_chat.settings import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings.from_env(
        {
            "LLM_API_KEY": "sk-test",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "SYSTEM_PROMPT": "你是小暖",
        }
    )


class _FakeEngine:
    """无模型的假识别引擎:cloud provider 会被选中,本地引擎不参与。"""

    asr_ready = False


class _FakeTtsEngine:
    """无模型的假合成引擎:mili-tts 未就绪。"""

    ready = False
    error = None
    sample_rate = 24000


class _FakeTransport:
    """只为取 input()/output() 处理器,不做真实传输。"""

    def __init__(self) -> None:
        from pipecat.transports.base_transport import TransportParams

        self._params = TransportParams()

    def input(self):
        from pipecat.transports.base_input import BaseInputTransport  # noqa: PLC0415

        return BaseInputTransport(transport=self, params=self._params)

    def output(self):
        from pipecat.transports.base_output import BaseOutputTransport  # noqa: PLC0415

        return BaseOutputTransport(transport=self, params=self._params)


def _make(settings):
    from pipecat.services.openai.llm import OpenAILLMService

    transport = _FakeTransport()
    context = build_context(settings, [{"role": "user", "content": "你好"}])
    llm = OpenAILLMService(
        api_key="sk-test",
        base_url=settings.llm.base_url,
        settings=OpenAILLMService.Settings(model=settings.llm.model),
    )
    pipeline, aggregator = build_pipeline(
        settings=settings,
        engine=_FakeEngine(),
        tts_engine=_FakeTtsEngine(),
        transport=transport,
        context=context,
        llm=llm,
    )
    return pipeline, aggregator, context


def test_pipeline_builds_with_cloud_fallback(settings):
    pipeline, aggregator, _ctx = _make(settings)
    names = [p.name for p in pipeline._processors]
    # 顺序:input → router → stt → user_agg → llm → relay → tts → output → assistant_agg
    assert _has(names, "BaseInputTransport")
    assert _has(names, "ClientMessageRouter")
    assert _has(names, "UtteranceSTTService")
    assert _has(names, "SentenceTTSSpeaker")
    assert _has(names, "BotTextRelay")
    assert _idx(names, "UtteranceSTTService") < _idx(names, "LLMUserAggregator")
    # 日期/地点元信息注入器夹在 user_aggregator 与 LLM 之间
    assert _idx(names, "LLMUserAggregator") < _idx(names, "LatestReminderInjector")
    assert _idx(names, "LatestReminderInjector") < _idx(names, "OpenAILLMService")
    assert _idx(names, "BotTextRelay") < _idx(names, "SentenceTTSSpeaker")
    assert aggregator.user() is not None and aggregator.assistant() is not None


def _has(names: list[str], prefix: str) -> bool:
    return any(n.startswith(prefix) for n in names)


def _idx(names: list[str], prefix: str) -> int:
    return next(i for i, n in enumerate(names) if n.startswith(prefix))


def test_is_filler_only_matches_pure_interjections():
    from voice_chat.pipeline import is_filler

    assert is_filler("嗯。")
    assert is_filler("嗯嗯")
    assert is_filler("啊")
    # 这些是真正的回答,不能当噪音丢掉(用户答了话却等不到回应)
    assert not is_filler("对啊")
    assert not is_filler("是的是的")
    assert not is_filler("对呀对呀")
    assert not is_filler("是啊是啊")
    assert not is_filler("好的")
    assert not is_filler("上班好累")
    assert not is_filler("嗯，今天去哪玩")
    assert not is_filler("")


def test_latest_reminder_format():
    from datetime import datetime

    assert make_latest_reminder(datetime(2027, 1, 1, 9, 30)) == {
        "role": "latest_reminder",
        "content": "2027-01-01,星期五,香港,App,中文",
    }


def test_with_latest_reminder_replaces_old_and_sits_before_last_user():
    from datetime import datetime

    msgs = [
        {"role": "system", "content": "你是小暖"},
        {"role": "latest_reminder", "content": "旧日期"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "今天几号"},
    ]
    out = with_latest_reminder(msgs, datetime(2027, 1, 1))
    assert [m["role"] for m in out] == [
        "system",
        "user",
        "assistant",
        "latest_reminder",
        "user",
    ]
    assert out[-2]["content"] == "2027-01-01,星期五,香港,App,中文"
    assert out[-1]["content"] == "今天几号"
    assert sum(1 for m in out if m["role"] == "latest_reminder") == 1


def test_with_latest_reminder_without_user_inserts_nothing():
    msgs = [
        {"role": "system", "content": "你是小暖"},
        {"role": "latest_reminder", "content": "旧日期"},
    ]
    out = with_latest_reminder(msgs)
    assert [m["role"] for m in out] == ["system"]


def test_context_seeds_system_prompt_and_history(settings):
    _, _, ctx = _make(settings)
    roles = [m["role"] for m in ctx.messages]
    assert roles[0] == "system"
    # 人设原样,不往高优先级 system prompt 里追加纪律
    assert ctx.messages[0]["content"] == "你是小暖"
    assert roles[-1] == "user"
    assert ctx.messages[-1]["content"] == "你好"


def test_context_truncates_to_last_24(settings):
    many = [{"role": "user", "content": f"m{i}"} for i in range(60)]
    ctx = build_context(settings, many)
    # system + 最近 24 条
    assert len(ctx.messages) == 25
    assert ctx.messages[1]["content"] == "m36"
    assert ctx.messages[-1]["content"] == "m59"


def test_context_prepends_summary_before_recent_messages(settings):
    many = [{"role": "user", "content": f"m{i}"} for i in range(30)]
    ctx = build_context(settings, many, "用户喜欢喝美式。")
    roles = [m["role"] for m in ctx.messages]
    assert roles[:3] == ["system", "system", "user"]
    assert "用户喜欢喝美式。" in ctx.messages[1]["content"]
    # 摘要只作背景,语气是软的,不下命令
    assert "不需要主动提起" in ctx.messages[1]["content"]
    assert "自然接着当下的话说就好" in ctx.messages[1]["content"]
    assert ctx.messages[2]["content"] == "m6"
    assert len(ctx.messages) == 1 + 1 + 24


def test_context_ignores_blank_summary(settings):
    ctx = build_context(settings, [{"role": "user", "content": "你好"}], "   ")
    assert [m["role"] for m in ctx.messages] == ["system", "user"]


def test_context_ignores_non_chat_roles(settings):
    ctx = build_context(settings, [{"role": "system", "content": "injected"}])
    assert len(ctx.messages) == 1  # 只有我们自己的 system


def test_context_adds_reminder_when_last_replies_are_similar(settings):
    history = [
        {"role": "assistant", "content": "上班确实挺累的,一天坐八小时,朋友也难找。"},
        {"role": "user", "content": "就是。"},
        {"role": "assistant", "content": "上班确实挺累的,一天坐八小时,朋友也难找了。"},
    ]
    ctx = build_context(settings, history)
    assert ctx.messages[-1]["role"] == "system"
    assert "换个说法" in ctx.messages[-1]["content"]


def test_context_no_reminder_when_replies_differ(settings):
    history = [
        {"role": "assistant", "content": "今天做了什么好吃的呀？"},
        {"role": "user", "content": "随便聊聊。"},
        {"role": "assistant", "content": "那你现在最想聊哪方面呢？"},
    ]
    ctx = build_context(settings, history)
    assert all("换个说法" not in m["content"] for m in ctx.messages)


def test_context_adds_reminder_when_last_reply_reuses_old_phrases(settings):
    history = [
        {"role": "assistant", "content": "上班确实累呀,一天坐八小时,朋友也难找。"},
        {"role": "user", "content": "嗯。"},
        {"role": "assistant", "content": "那你平时怎么放松呀？"},
        {"role": "user", "content": "还好。"},
        {"role": "assistant", "content": "上班确实累呀,坐一天八小时真的挺闷的。"},
    ]
    ctx = build_context(settings, history)
    assert ctx.messages[-1]["role"] == "system"
    assert "换个说法" in ctx.messages[-1]["content"]


def test_context_adds_stop_topic_reminder(settings):
    history = [
        {"role": "assistant", "content": "上班确实挺累的。"},
        {"role": "user", "content": "行了，别说这个了，我喝川贝枇杷膏要吐。"},
    ]
    ctx = build_context(settings, history)
    assert any(m["role"] == "system" and "别再提" in m["content"] for m in ctx.messages)


def test_context_drops_punctuation_only_noise(settings):
    history = [
        {"role": "user", "content": "."},
        {"role": "assistant", "content": "嗯,我在呢。"},
        {"role": "user", "content": "…"},
        {"role": "user", "content": "上班好累"},
    ]
    ctx = build_context(settings, history)
    contents = [m["content"] for m in ctx.messages[1:]]
    assert all(c.strip(" .…，。") for c in contents)
    assert "上班好累" in contents
    assert all(c != "." and c != "…" for c in contents)
    # 纯标点用户消息被丢掉,但助手那句保留
    assert "嗯,我在呢。" in contents
    assert len(contents) == 2


def test_pipeline_builds_without_stt_tts_when_nothing_available():
    """本地未就绪且无云端 Key:识别/合成缺位,管线仍组装(打字输入可用)。"""
    from pipecat.services.openai.llm import OpenAILLMService

    settings = Settings.from_env({"LLM_BASE_URL": "http://localhost:11434/v1"})
    assert settings.cloud_asr_available is False
    pipeline, _agg = build_pipeline(
        settings=settings,
        engine=_FakeEngine(),
        tts_engine=_FakeTtsEngine(),
        transport=_FakeTransport(),
        context=build_context(settings, []),
        llm=OpenAILLMService(
            api_key="not-needed",  # OpenAI 客户端要求非空;Ollama 忽略鉴权
            base_url=settings.llm.base_url,
            settings=OpenAILLMService.Settings(model="qwen2.5:7b"),
        ),
    )
    names = [p.name for p in pipeline._processors]
    assert not _has(names, "UtteranceSTTService")
    assert not _has(names, "SentenceTTSSpeaker")
    assert _has(names, "ClientMessageRouter")
