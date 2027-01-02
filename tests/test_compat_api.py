"""兼容 REST 测试:TestClient + 假引擎(注入),覆盖 config / history / asr / tts。"""

import pytest
from fastapi.testclient import TestClient

from voice_chat.history import HistoryStore
from voice_chat.main import create_app
from voice_chat.settings import Settings


class FakeAsrEngine:
    """CompatApi 所需的鸭子类型识别引擎,不触碰 sherpa。"""

    def __init__(self, *, asr_ready: bool = True) -> None:
        self._asr_ready = asr_ready

    @property
    def asr_ready(self) -> bool:
        return self._asr_ready

    class _Status:
        asr_error = None

    @property
    def status(self) -> "FakeAsrEngine._Status":
        return FakeAsrEngine._Status()

    def transcribe_wav(self, wav: bytes) -> str:
        return "你好测试"


class FakeTtsEngine:
    """鸭子类型合成引擎(对应 MiliEngine 的对外接口)。"""

    def __init__(self, *, ready: bool = True) -> None:
        self._ready = ready
        self.sample_rate = 44100

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def error(self) -> str | None:
        return None

    async def generate_stream(self, text, *, speed=1.0, voice=None, should_stop=None):
        yield b"\x00\x01" * 100

    def synthesize_wav(self, text, *, speed=1.0, voice=None) -> bytes:
        return b"RIFF-fake-wav-bytes"


@pytest.fixture
def client(tmp_path):
    settings = Settings.from_env({"LLM_API_KEY": ""})  # 无云端 Key → 全走本地
    app = create_app(
        settings,
        engine=FakeAsrEngine(),
        tts_engine=FakeTtsEngine(),
        store=HistoryStore(data_dir=tmp_path / "data"),
    )
    return TestClient(app)


def test_frontend_assets_are_not_cached(client):
    # 桌面壳里页面要能立刻拿到新构建(否则改完前端还看到旧界面)
    r = client.get("/app.js")
    assert r.status_code == 200
    assert "no-store" in r.headers.get("cache-control", "")


def test_config_payload(client):
    cfg = client.get("/api/config").json()
    assert cfg["asrProvider"] == "local-sherpa"
    assert cfg["ttsProvider"] == "local-mili"
    assert cfg["asrLocalReady"] is True
    assert cfg["ttsAvailable"] is True
    assert cfg["ttsSampleRate"] == 44100
    assert cfg["ttsModel"] == "mili-tts"
    assert cfg["ttsVoice"] == "suqing"
    assert cfg["useOllama"] is True


def test_history_crud_roundtrip(client):
    r = client.post(
        "/api/history",
        json={"id": "s1", "messages": [{"role": "user", "content": "你好"}]},
    )
    assert r.status_code == 200
    assert r.json()["session"]["title"] == "你好"

    assert [s["id"] for s in client.get("/api/history").json()["sessions"]] == ["s1"]
    assert client.get("/api/history/s1").json()["session"]["messages"][0]["content"] == "你好"
    assert client.get("/api/history/none").status_code == 404

    assert client.delete("/api/history/s1").json() == {"ok": True}
    assert client.get("/api/history/s1").status_code == 404


def test_history_save_requires_id(client):
    assert client.post("/api/history", json={"messages": []}).status_code == 400


def test_asr_local(client):
    r = client.post("/api/asr", files={"file": ("a.wav", b"RIFF-fake", "audio/wav")})
    assert r.status_code == 200
    assert r.json() == {"text": "你好测试"}


def test_tts_stream_pcm(client):
    r = client.post("/api/tts", json={"text": "你好", "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert r.headers["x-pcm-sample-rate"] == "44100"
    assert len(r.content) > 0


def test_tts_wav_non_stream(client):
    r = client.post("/api/tts", json={"text": "你好", "format": "wav"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/wav")
    assert r.content == b"RIFF-fake-wav-bytes"


def test_tts_requires_text(client):
    assert client.post("/api/tts", json={"text": "  "}).status_code == 400


def test_tts_without_any_engine_returns_500(tmp_path):
    settings = Settings.from_env({"LLM_API_KEY": ""})
    app = create_app(
        settings,
        engine=FakeAsrEngine(asr_ready=False),
        tts_engine=FakeTtsEngine(ready=False),
        store=HistoryStore(data_dir=tmp_path / "data"),
    )
    client = TestClient(app)
    assert client.post("/api/tts", json={"text": "你好"}).status_code == 500
    assert "未配置云端" in client.post("/api/tts", json={"text": "你好"}).json()["detail"]


def test_client_log_appends_lines(client, tmp_path, monkeypatch):
    import voice_chat.compat as compat_module

    monkeypatch.setattr(compat_module, "LOG_DIR", tmp_path / "logs")
    r = client.post(
        "/api/client-log",
        json={
            "entries": [
                {"ts": "2026-01-01 00:00:01.000", "level": "info", "msg": "启动"},
                {"ts": "2026-01-01 00:00:02.000", "level": "warn", "msg": "麦克风无信号"},
            ]
        },
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True, "written": 2}
    text = (tmp_path / "logs" / "frontend.log").read_text(encoding="utf-8")
    assert "INFO  启动" in text
    assert "WARN  麦克风无信号" in text

    # 空批次不报错也不落盘
    assert client.post("/api/client-log", json={"entries": []}).json()["ok"] is False


def test_summary_endpoint_calls_llm(monkeypatch, client):
    import voice_chat.compat as compat_module

    captured = {}

    def fake_summarize(settings, previous, messages):
        captured["previous"] = previous
        captured["count"] = len(messages)
        return "合并后的摘要"

    monkeypatch.setattr(compat_module, "summarize_conversation", fake_summarize)
    r = client.post(
        "/api/summary",
        json={
            "summary": "旧摘要",
            "messages": [
                {"role": "user", "content": "我叫小明"},
                {"role": "assistant", "content": "你好小明"},
            ],
        },
    )
    assert r.status_code == 200
    assert r.json() == {"summary": "合并后的摘要"}
    assert captured == {"previous": "旧摘要", "count": 2}


def test_summary_endpoint_requires_messages(client):
    assert client.post("/api/summary", json={"summary": "", "messages": []}).status_code == 400


def test_history_save_and_get_keep_summary(client, tmp_path):
    msgs = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好呀"}]
    r = client.post(
        "/api/history",
        json={"id": "s-sum", "messages": msgs, "summary": "用户打招呼", "summarizedCount": 1},
    )
    assert r.status_code == 200
    got = client.get("/api/history/s-sum").json()["session"]
    assert got["summary"] == "用户打招呼"
    assert got["summarizedUpTo"] == 1
    # 旧会话没有摘要字段时也能正常返回默认值
    r2 = client.post("/api/history", json={"id": "s-old", "messages": msgs})
    assert r2.status_code == 200
    got2 = client.get("/api/history/s-old").json()["session"]
    assert got2["summary"] == ""
    assert got2["summarizedUpTo"] == 0


def test_souls_api_list_save_switch_delete(client, monkeypatch, tmp_path):
    import voice_chat.soul as soul_module

    monkeypatch.setattr(soul_module, "SOULS_DIR", tmp_path / "souls")
    monkeypatch.setattr(soul_module, "LEGACY_SOUL_PATH", tmp_path / "soul.md")
    # 新建两个人设,第一个自动成为当前
    r1 = client.put("/api/souls/pama", json={"soul": "你是 PAMA。"})
    assert r1.status_code == 200
    r2 = client.put("/api/souls/小猫", json={"soul": "你是一只猫。"})
    assert r2.status_code == 200
    got = client.get("/api/souls").json()
    assert got["active"] == "pama"
    assert [s["name"] for s in got["souls"]] == ["pama", "小猫"]
    # 切换当前人设
    assert client.put("/api/souls/active", json={"name": "小猫"}).json()["active"] == "小猫"
    assert client.get("/api/souls").json()["active"] == "小猫"
    # 删除当前人设 → 自动切到剩下的
    assert client.delete("/api/souls/小猫").json()["active"] == "pama"
    # 空内容 / 坏名字 400
    assert client.put("/api/souls/pama", json={"soul": "  "}).status_code == 400
    assert client.put("/api/souls/bad:name", json={"soul": "x"}).status_code == 400
    assert client.put("/api/souls/active", json={"name": "不存在"}).status_code == 404
