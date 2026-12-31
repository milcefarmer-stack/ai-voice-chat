"""mili-tts 本地合成引擎测试:直接跑真实桥进程(Node + wasm + GGUF 权重)。

模型与 wasm 文件不进仓库(见 models/tts/mili),缺失或没有 node 时整组跳过。
"""

import array
import shutil
import struct

import pytest

from voice_chat.services.mili_engine import MiliEngine
from voice_chat.settings import Settings


def _engine_or_skip() -> MiliEngine:
    if shutil.which("node") is None:
        pytest.skip("未找到 node 运行时")
    settings = Settings.from_env({"LLM_API_KEY": ""})
    if not (settings.mili_tts.model_dir / "files.json").is_file():
        pytest.skip("mili-tts 模型未下载(见 models/tts/mili)")
    engine = MiliEngine(settings.mili_tts, startup_timeout=60)
    engine.initialize()
    if not engine.ready:
        pytest.fail(f"mili-tts 初始化失败:{engine.error}")
    return engine


@pytest.fixture(scope="module")
def engine():
    e = _engine_or_skip()
    yield e
    e.close()


def _pcm_stats(pcm: bytes) -> tuple[int, int]:
    """16bit PCM → (采样数, 最大绝对振幅)。"""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    return len(samples), max((abs(v) for v in samples), default=0)


def test_ready_metadata(engine):
    assert engine.ready is True
    assert engine.sample_rate == 24000
    assert {"suqing", "linxi", "luchuan"} <= set(engine.voices)


def test_synthesize_stream_sync_yields_real_pcm(engine):
    chunks = engine.generate_stream_sync("你好，欢迎使用中文语音合成。")
    assert chunks, "应至少产出一块 PCM"
    pcm = b"".join(chunks)
    assert len(pcm) % 2 == 0
    n, peak = _pcm_stats(pcm)
    assert n >= 12000, f"音频太短:{n} 采样"
    assert peak > 500, f"音频近似静音(峰值 {peak})"


def test_synthesize_wav_header(engine):
    wav = engine.synthesize_wav("今天天气不错。")
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    (sample_rate,) = struct.unpack_from("<I", wav, 24)
    (data_len,) = struct.unpack_from("<I", wav, 40)
    assert sample_rate == 24000
    assert data_len == len(wav) - 44
    assert data_len > 0


async def test_async_generate_stream(engine):
    got = [chunk async for chunk in engine.generate_stream("早上好。")]
    assert got and b"".join(got)


def test_should_stop_before_start_returns_nothing(engine):
    assert engine.generate_stream_sync("这句话不该被合成。", should_stop=lambda: True) == []


def test_should_stop_midstream_stops_early(engine):
    stop = {"flag": False}

    def on_chunk(_pcm: bytes) -> None:
        stop["flag"] = True

    text = "第一句话。第二句话。第三句话。第四句话。第五句话。第六句话。"
    chunks = engine.generate_stream_sync(text, should_stop=lambda: stop["flag"], on_chunk=on_chunk)
    assert 1 <= len(chunks) <= 2, f"打断后仍产出 {len(chunks)} 块"


def test_unknown_voice_errors_without_killing_engine(engine):
    with pytest.raises(RuntimeError, match="未知音色"):
        engine.generate_stream_sync("你好。", voice="nobody")
    assert engine.ready is True
    assert engine.generate_stream_sync("你好。")
