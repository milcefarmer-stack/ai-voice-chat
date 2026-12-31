"""mili-tts 本地合成引擎(常驻 Node 桥进程,线程安全的同步封装)。

mili-tts(kevinzhow/mili-tts)官方只给了两条推理路径:Python(需要 Rust 前端二进制)
与浏览器 wasm。这里用官方 demo 的 wasm 模块 + GGUF 权重,跑在常驻 Node 桥进程
(scripts/mili_bridge.mjs)里,Python 通过 stdin/stdout 的 NDJSON 协议调用:

    → {"id":1,"type":"speak","text":"...","voice":"suqing","speed":1.0}
    ← {"type":"audio","id":1,"pcm":"<base64 16bit PCM>","sampleRate":24000}
    ← {"type":"done","id":1,"cancelled":false}

要点:
- 合成是同步的,一句算完一次吐出 24kHz 16bit 单声道 PCM;
- 打断粒度 = 句:should_stop 置位后发 cancel,当前句算完即停;
- 桥进程一次只处理一个请求,这里用一把锁串行化;
- 初始化失败只标记不可用并记录原因,由上层回退云端,服务不挂。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable

from loguru import logger

from ..settings import PROJECT_ROOT, MiliTTSConfig
from .audio import pcm_to_wav

DEFAULT_SAMPLE_RATE = 24000


class _BridgeError(RuntimeError):
    """桥进程层面的失败(已退出/超时/写不进去)—— 出现即视引擎不可用。"""


class MiliEngine:
    """进程级单例:一个 Node 桥进程,所有会话与兼容 REST 共用。"""

    def __init__(
        self,
        config: MiliTTSConfig,
        *,
        startup_timeout: float = 60.0,
        request_timeout: float = 120.0,
    ) -> None:
        self._cfg = config
        self._startup_timeout = startup_timeout
        self._request_timeout = request_timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()  # 桥进程一次只处理一个请求
        self._req_id = 0
        self._ready = False
        self._error: str | None = None
        self._sample_rate = DEFAULT_SAMPLE_RATE
        self._voices: list[str] = []

    # ---------- 生命周期 ----------

    def initialize(self) -> None:
        """拉起桥进程并等它加载完 wasm 与权重(就绪后打印 ready)。"""
        if self._proc is not None:
            return
        try:
            files = self._cfg.model_dir / "files.json"
            if not files.is_file():
                raise FileNotFoundError(f"mili-tts 模型清单不存在: {files}")
            if not self._cfg.bridge_script.is_file():
                raise FileNotFoundError(f"mili-tts 桥脚本不存在: {self._cfg.bridge_script}")
            env = {**os.environ, "MILI_TTS_DIR": str(self._cfg.model_dir)}
            proc = subprocess.Popen(  # noqa: S603 — 命令与参数均来自本机配置
                [self._cfg.node, str(self._cfg.bridge_script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(PROJECT_ROOT),
                env=env,
            )
        except Exception as e:  # noqa: BLE001 — 初始化失败只降级不崩溃
            self._error = str(e)
            logger.warning(f"[mili] 启动失败:{e}(将回退云端)")
            return

        self._proc = proc
        threading.Thread(target=self._pump_stdout, args=(proc.stdout,), daemon=True).start()
        threading.Thread(target=self._pump_stderr, args=(proc.stderr,), daemon=True).start()

        try:
            msg = self._read_message(self._startup_timeout)
            if msg.get("type") != "ready":
                raise RuntimeError(msg.get("message") or f"桥进程启动异常:{msg}")
            self._sample_rate = int(msg.get("sampleRate") or DEFAULT_SAMPLE_RATE)
            self._voices = list(msg.get("voices") or [])
            if self._cfg.voice not in self._voices:
                raise RuntimeError(
                    f"未知音色 {self._cfg.voice},可选:{'/'.join(self._voices)}"
                )
            self._ready = True
            logger.info(
                f"[mili] TTS 就绪:mili-tts @ {self._cfg.model_dir}"
                f"(音色 {'/'.join(self._voices)}, sr={self._sample_rate})"
            )
        except Exception as e:  # noqa: BLE001
            self._error = str(e)
            self._ready = False
            self.close()
            logger.warning(f"[mili] 初始化失败:{e}(将回退云端)")

    def warmup(self, text: str) -> None:
        """预热:合成一句丢掉,挡掉首个真实请求的冷启动;失败则标记不可用。"""
        if not self._ready:
            return
        try:
            self.generate_stream_sync(text, speed=1.0)
            logger.info("[mili] TTS 预热完成,首个真实请求无冷启动")
        except Exception as e:  # noqa: BLE001
            self._ready = False
            self._error = f"预热失败:{e}"
            logger.warning(f"[mili] TTS 预热失败:{e}")

    def close(self) -> None:
        proc, self._proc = self._proc, None
        self._ready = False
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    # ---------- 状态 ----------

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def voices(self) -> list[str]:
        return list(self._voices)

    # ---------- 桥进程 I/O ----------

    def _pump_stdout(self, stream) -> None:
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._lines.put(line)
        finally:
            self._lines.put(None)  # EOF 哨兵

    def _pump_stderr(self, stream) -> None:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                logger.info(f"[mili-bridge] {line}")

    def _read_message(self, timeout: float, *, on_tick: Callable[[], None] | None = None) -> dict:
        """读一条协议消息;给了 on_tick 时按 50ms 轮询,让调用方有机会及时发 cancel。"""
        deadline = time.monotonic() + timeout
        while True:
            if self._proc is None or self._proc.poll() is not None:
                raise _BridgeError("mili-tts 桥进程未运行")
            if on_tick:
                on_tick()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _BridgeError(f"mili-tts 桥进程 {timeout:.0f}s 未响应")
            step = remaining if on_tick is None else min(0.05, remaining)
            try:
                line = self._lines.get(timeout=step)
            except queue.Empty:
                continue
            if line is None:
                self._lines.put(None)  # 让后续读取也立刻失败
                raise _BridgeError("mili-tts 桥进程已退出")
            return json.loads(line)

    def _send(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise _BridgeError("mili-tts 桥进程未运行")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except OSError as e:
                raise _BridgeError(f"mili-tts 桥进程写入失败:{e}") from e

    # ---------- 合成 ----------

    def generate_stream_sync(
        self,
        text: str,
        *,
        speed: float = 1.0,
        voice: str | None = None,
        should_stop: Callable[[], bool] | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> list[bytes]:
        """阻塞式合成:一句一块 16bit PCM 回调并返回。should_stop 为真时尽早停。"""
        if not self._ready:
            raise RuntimeError(self._error or "mili-tts 未就绪")
        if should_stop and should_stop():
            return []
        chunks: list[bytes] = []
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            self._send(
                {
                    "id": req_id,
                    "type": "speak",
                    "text": text,
                    "voice": voice or self._cfg.voice,
                    "speed": float(speed),
                }
            )
            cancelled = False

            def on_tick() -> None:
                """轮询间隙检查打断:一旦 should_stop 置位立刻通知桥进程停。"""
                nonlocal cancelled
                if not cancelled and should_stop and should_stop():
                    cancelled = True
                    self._send({"id": req_id, "type": "cancel"})

            try:
                while True:
                    msg = self._read_message(
                        self._request_timeout, on_tick=on_tick if should_stop else None
                    )
                    if msg.get("id") != req_id:
                        continue  # 残留/无关消息,忽略
                    kind = msg.get("type")
                    if kind == "audio":
                        if cancelled:
                            continue  # 打断后到达的音频直接丢弃
                        pcm = base64.b64decode(msg.get("pcm") or "")
                        if pcm:
                            chunks.append(pcm)
                            if on_chunk:
                                on_chunk(pcm)
                    elif kind == "done":
                        return chunks
                    elif kind == "error":
                        raise RuntimeError(msg.get("message") or "mili-tts 合成失败")
            except _BridgeError as e:
                # 桥进程层面失败:标记不可用,由上层回退云端
                self._ready = False
                self._error = str(e)
                logger.error(f"[mili] {e}")
                raise

    async def generate_stream(
        self,
        text: str,
        *,
        speed: float = 1.0,
        voice: str | None = None,
        should_stop: Callable[[], bool] | None = None,
    ):
        """异步生成器:合成在阻塞线程里跑,块经队列送出;取消靠 should_stop。"""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes | None] = asyncio.Queue()

        def on_chunk(pcm: bytes) -> None:
            loop.call_soon_threadsafe(q.put_nowait, pcm)

        def run() -> None:
            try:
                self.generate_stream_sync(
                    text, speed=speed, voice=voice, should_stop=should_stop, on_chunk=on_chunk
                )
            except Exception as e:  # noqa: BLE001 — 错误以结束哨兵 + 日志传达
                logger.error(f"[mili] 合成失败:{e}")
            finally:
                loop.call_soon_threadsafe(q.put_nowait, None)

        task = loop.run_in_executor(None, run)
        try:
            while True:
                chunk = await q.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            if should_stop:
                should_stop()
        await asyncio.gather(task, return_exceptions=True)

    def synthesize_wav(self, text: str, *, speed: float = 1.0, voice: str | None = None) -> bytes:
        """整段合成并打包 WAV(供 /api/tts format=wav,如 speak.ps1)。"""
        chunks = self.generate_stream_sync(text, speed=speed, voice=voice)
        return pcm_to_wav(b"".join(chunks), self._sample_rate)
