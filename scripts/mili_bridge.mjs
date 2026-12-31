// mili-tts 桥进程：在 Node 里跑官方 WebAssembly 推理，通过 stdin/stdout 的 NDJSON 协议对外服务。
//
// 用法：node scripts/mili_bridge.mjs   （模型目录由 MILI_TTS_DIR 指定，默认 models/tts/mili）
//
// 协议（一行一条 JSON，stdout 只输出协议消息，日志一律走 stderr）：
//   入：{"id":1,"type":"speak","text":"你好。","voice":"suqing","speed":1.0}
//       {"id":1,"type":"cancel"}
//   出：{"type":"ready","sampleRate":24000,"hop":256,"voices":["suqing","linxi","luchuan"]}
//       {"type":"audio","id":1,"pcm":"<base64 16bit 单声道 PCM>","sampleRate":24000}
//       {"type":"done","id":1,"cancelled":false}
//       {"type":"error","id":1,"message":"..."}
//
// 说明：wasm 合成是同步的，一个句子一次算完；打断在句与句之间生效（cancel 先入队，
// 当前句算完就停），所以取消粒度 = 一句，实测一句 3 秒音频约 0.1 秒算完。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const DIR = path.resolve(ROOT, process.env.MILI_TTS_DIR || 'models/tts/mili');
const LOG = (...args) => console.error('[mili-bridge]', ...args);
const send = (msg) => process.stdout.write(`${JSON.stringify(msg)}\n`);

// 只有支持 relaxed SIMD 的运行时才认这份探针（与官方 demo 一致）
const RELAXED_PROBE = new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0, 1, 5, 1, 96, 0, 1, 123, 3, 2, 1, 0, 10, 15, 1, 13, 0,
  65, 1, 253, 15, 65, 2, 253, 15, 253, 128, 2, 11]);

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

/** Float32 [-1,1] → 16bit LE PCM。 */
function toPcm16(audio) {
  const pcm = Buffer.allocUnsafe(audio.length * 2);
  for (let i = 0; i < audio.length; i++) {
    const s = clamp(audio[i], -1, 1);
    pcm.writeInt16LE(Math.round(s * (s < 0 ? 32768 : 32767)), i * 2);
  }
  return pcm;
}

let mod, mili, sampleRate = 0;
const adapterHandles = new Map(); // voice 名 → wasm 里的 adapter handle

function copyIntoWasm(bytes) {
  const at = mod.reserve(bytes.length);
  new Uint8Array(mod.wasm_memory().buffer, at, bytes.length).set(bytes);
}

function loadAssets(files) {
  const voiceNames = files.voices.map((v) => v.voice);
  mili.load_yomi(fs.readFileSync(path.join(DIR, files.yomi.name)));
  copyIntoWasm(fs.readFileSync(path.join(DIR, files.trunk.name)));
  mili.load_trunk();
  for (const v of files.voices) {
    copyIntoWasm(fs.readFileSync(path.join(DIR, v.file.name)));
    adapterHandles.set(v.voice, mili.load_adapter());
  }
  // 预热：跑一句，把首帧开销挡在启动阶段
  const warm = JSON.parse(mili.read('你好。'));
  if (warm.length) {
    const s = warm[0];
    mili.speak(s.symbols, Uint8Array.from(s.tones), adapterHandles.get(voiceNames[0]), 1.0, 0, 0).free();
  }
  sampleRate = mili.sample_rate();
  return voiceNames;
}

/** 合成一整段文本（mili 自己按句切分），逐句吐出 PCM。 */
async function speak(job, isCancelled) {
  const { id, text, voice, speed } = job;
  const handle = adapterHandles.get(voice);
  if (handle === undefined) {
    send({ type: 'error', id, message: `未知音色 ${voice}，可选：${[...adapterHandles.keys()].join('/')}` });
    return;
  }
  let sentences;
  try {
    sentences = JSON.parse(mili.read(text));
  } catch (e) {
    send({ type: 'error', id, message: `文本前端失败：${e.message || e}` });
    return;
  }
  for (const s of sentences) {
    if (isCancelled(id)) break;
    // 让出一轮事件循环，好接收排队中的 cancel
    await new Promise((resolve) => setImmediate(resolve));
    if (isCancelled(id)) break;
    const effectiveSpeed = clamp(speed * (s.default_speed ?? 1), 0.25, 4.0);
    let speech;
    try {
      speech = mili.speak(s.symbols, Uint8Array.from(s.tones), handle, effectiveSpeed, 0, 0);
      const audio = speech.audio();
      speech.free();
      if (!audio.length) continue;
      send({ type: 'audio', id, pcm: toPcm16(audio).toString('base64'), sampleRate });
    } catch (e) {
      send({ type: 'error', id, message: `合成失败：${e.message || e}` });
      return;
    }
  }
  send({ type: 'done', id, cancelled: isCancelled(id) });
}

// ---------- 启动 ----------
async function main() {
  const files = JSON.parse(fs.readFileSync(path.join(DIR, 'files.json'), 'utf8'));
  const build = WebAssembly.validate(RELAXED_PROBE) ? 'relaxed' : 'simd';
  const { glue, wasm } = files[build];
  mod = await import(new URL(`file://${path.join(DIR, glue).replace(/\\/g, '/')}`).href);
  await mod.default({ module_or_path: fs.readFileSync(path.join(DIR, wasm.name)) });
  mili = new mod.Mili();
  const voices = loadAssets(files);
  LOG(`就绪：${voices.join('/')} @ ${sampleRate}Hz（${build}）`);
  send({ type: 'ready', sampleRate, hop: mili.hop(), voices });
}

// ---------- 请求队列 ----------
const pending = [];
let busy = false;
const cancelled = new Set();

function isCancelled(id) {
  return cancelled.has(id);
}

async function pump() {
  if (busy) return;
  busy = true;
  try {
    while (pending.length) {
      const job = pending.shift();
      if (job.type === 'speak') {
        if (cancelled.has(job.id)) {
          send({ type: 'done', id: job.id, cancelled: true });
          cancelled.delete(job.id);
          continue;
        }
        await speak(job, isCancelled);
        cancelled.delete(job.id);
      }
    }
  } finally {
    busy = false;
  }
}

function onMessage(msg) {
  if (!msg || typeof msg !== 'object') return;
  if (msg.type === 'speak') {
    if (typeof msg.id !== 'number' || typeof msg.text !== 'string') return;
    pending.push({
      type: 'speak',
      id: msg.id,
      text: msg.text,
      voice: msg.voice || 'suqing',
      speed: Number.isFinite(msg.speed) && msg.speed > 0 ? msg.speed : 1.0,
    });
    pump();
  } else if (msg.type === 'cancel') {
    cancelled.add(msg.id);
  }
}

let buffer = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => {
  buffer += chunk;
  let nl;
  while ((nl = buffer.indexOf('\n')) >= 0) {
    const line = buffer.slice(0, nl).trim();
    buffer = buffer.slice(nl + 1);
    if (!line) continue;
    try {
      onMessage(JSON.parse(line));
    } catch (e) {
      LOG('无法解析的请求：', e.message);
    }
  }
});
process.stdin.on('end', () => process.exit(0));

main().catch((e) => {
  LOG('启动失败：', e?.stack || e);
  send({ type: 'fatal', message: e?.message || String(e) });
  process.exit(1);
});
