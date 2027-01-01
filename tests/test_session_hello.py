"""session hello 握手测试:前端可带 thinking 开关,单次会话覆盖 .env 默认值。"""

import asyncio

from voice_chat.session import VoiceChatSession
from voice_chat.settings import Settings


def _settings() -> Settings:
    return Settings.from_env(
        {
            "LLM_API_KEY": "sk-test",
            "LLM_BASE_URL": "https://api.deepseek.com/v1",
            "LLM_MODEL": "deepseek-chat",
            "LLM_MAX_TOKENS": "200",
            "SYSTEM_PROMPT": "你是小暖",
            "PORT": "3100",
        }
    )


class _FakeWS:
    def __init__(self, payload):
        self._payload = payload

    async def receive_json(self):
        return self._payload


def test_handshake_reads_thinking_toggle():
    sess = VoiceChatSession(settings=_settings(), engine=None, tts_engine=None)
    history, speed, summary, thinking = asyncio.run(
        sess._handshake(
            _FakeWS(
                {
                    "type": "hello",
                    "messages": [{"role": "user", "content": "hi"}],
                    "speed": 1.2,
                    "summary": "旧事",
                    "thinking": "on",
                }
            )
        )
    )
    assert history == [{"role": "user", "content": "hi"}]
    assert speed == 1.2
    assert summary == "旧事"
    assert thinking == "on"


def test_handshake_ignores_unknown_thinking_value():
    sess = VoiceChatSession(settings=_settings(), engine=None, tts_engine=None)
    _history, _speed, _summary, thinking = asyncio.run(
        sess._handshake(_FakeWS({"type": "hello", "messages": [], "thinking": "maybe"}))
    )
    assert thinking is None
