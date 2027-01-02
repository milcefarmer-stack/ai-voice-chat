/**
 * AI 语音对话 - 前端(pipecat 管线版)
 *
 * 职责收窄为三件事:采集(浏览器 AEC)+ 本地 VAD/智能打断 + 播放。
 * 识别、思考、合成都由服务端 pipecat 管线完成,经 WebSocket 交互。
 *
 * 交互(与旧版一致):
 *   - 免点击:直接说话,说完自动识别并回答
 *   - 智能打断:短插话("嗯")不打断,AI 从暂停点继续;持续说话才打断
 *   - 也可打字提问(完整打断语义)
 */

import { InterjectionBuffer } from './interjectionBuffer';
import { InterruptionStateMachine } from './interruption';
import { AudioPlayer } from './player';
import { alignFoldEnd, compactionProgress } from './summaryCut';

(() => {
  'use strict';

  // ---------- 配置(与 settings.InterruptSettings 默认值一致,可由 .env 调整) ----------
  const SUSTAIN_MS = 500; // 持续说话超过此时长才升级为打断
  const MERGE_TIMEOUT_MS = 3000; // 短插话等待后续话语的合并窗口

  // 桌面壳(Electron)下显示标题栏拖拽区
  if (/Electron/i.test(navigator.userAgent)) document.documentElement.classList.add('is-desktop');

  // ---------- DOM ----------
  const configBar = document.getElementById('config-bar') as HTMLElement;
  const chatLog = document.getElementById('chat-log') as HTMLElement;
  const listenIndicator = document.getElementById('listen-indicator') as HTMLElement;
  const listenText = document.getElementById('listen-text') as HTMLElement;
  const listenBtn = document.getElementById('listen-btn') as HTMLButtonElement;
  const clearBtn = document.getElementById('clear-btn') as HTMLButtonElement;
  const sendBtn = document.getElementById('send-btn') as HTMLButtonElement;
  const textInput = document.getElementById('text-input') as HTMLInputElement;
  const statusEl = document.getElementById('status') as HTMLElement;
  const langSelect = document.getElementById('lang-select') as HTMLSelectElement;
  const speedSelect = document.getElementById('speed-select') as HTMLSelectElement;
const voiceSelect = document.getElementById('voice-select') as HTMLSelectElement;
const compactBar = document.getElementById('compact-bar') as HTMLElement;
const compactRingFg = document.getElementById('compact-ring-fg') as unknown as SVGCircleElement;
const compactText = document.getElementById('compact-text') as HTMLElement;
  const thinkingSelect = document.getElementById('thinking-select') as HTMLSelectElement;
  const sttWarning = document.getElementById('stt-warning') as HTMLElement;
  const micSelect = document.getElementById('mic-select') as HTMLSelectElement;
  const historyBtn = document.getElementById('history-btn') as HTMLButtonElement;
  const historyPanel = document.getElementById('history-panel') as HTMLElement;
  const soulBtn = document.getElementById('soul-btn') as HTMLButtonElement;
  const soulPanel = document.getElementById('soul-panel') as HTMLElement;
  const soulSelect = document.getElementById('soul-select') as HTMLSelectElement;
  const soulNewName = document.getElementById('soul-new-name') as HTMLInputElement;
  const soulNew = document.getElementById('soul-new') as HTMLButtonElement;
  const soulDelete = document.getElementById('soul-delete') as HTMLButtonElement;
  const soulText = document.getElementById('soul-text') as HTMLTextAreaElement;
  const soulSave = document.getElementById('soul-save') as HTMLButtonElement;
  const soulApply = document.getElementById('soul-apply') as HTMLButtonElement;
  const soulCancel = document.getElementById('soul-cancel') as HTMLButtonElement;
  const soulMsg = document.getElementById('soul-msg') as HTMLElement;
  const historyListEl = document.createElement('div');
  historyListEl.className = 'history-list';
  historyPanel.appendChild(historyListEl);

  // ---------- 客户端排查日志:批量上报到后端 logs/frontend.log ----------
  type LogLevel = 'info' | 'warn' | 'error';
  interface LogEntry {
    ts: string;
    level: LogLevel;
    msg: string;
  }
  const logQueue: LogEntry[] = [];
  let logTimer: number | null = null;

  function stamp(): string {
    const d = new Date();
    const p = (n: number, w = 2) => String(n).padStart(w, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
  }

  function log(level: LogLevel, msg: string): void {
    if (level === 'error') console.error('[voice]', msg);
    else if (level === 'warn') console.warn('[voice]', msg);
    else console.info('[voice]', msg);
    logQueue.push({ ts: stamp(), level, msg });
    if (logTimer !== null) return;
    logTimer = window.setTimeout(() => {
      logTimer = null;
      void flushLog();
    }, 1000);
  }

  async function flushLog(): Promise<void> {
    if (!logQueue.length) return;
    const entries = logQueue.splice(0, logQueue.length);
    try {
      await fetch('/api/client-log', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ entries }),
        keepalive: true,
      });
    } catch {
      /* 后端不可用时丢弃,避免无限堆积 */
    }
  }

  window.addEventListener('pagehide', () => {
    void flushLog();
  });
  window.addEventListener('error', (e) => {
    log('error', `window.error: ${e.message} @ ${e.filename || ''}:${e.lineno || 0}`);
  });
  window.addEventListener('unhandledrejection', (e) => {
    log('error', `unhandledrejection: ${String(e.reason)}`);
  });

  function newSessionId(): string {
    try {
      return crypto.randomUUID();
    } catch {
      return 's' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
    }
  }

  // ---------- 状态 ----------
  interface ChatMessage {
    role: 'user' | 'assistant';
    content: string;
    ts?: number; // 毫秒时间戳,给后端算「距上一条消息多久」
  }
  let sessionId = localStorage.getItem('sessionId') || newSessionId();
  localStorage.setItem('sessionId', sessionId);
  const history: ChatMessage[] = [];
  // 旧对话摘要:history[0..summarizedUpTo) 已被压进 summary,原样带入上下文的是最近 CONTEXT_LIMIT 条
  let summary = '';
  let summarizedUpTo = 0;
  const CONTEXT_LIMIT = 24;
  const SUMMARY_TRIGGER = CONTEXT_LIMIT + 10; // 未摘要消息超过 34 条就压一次
  let summarizing = false;
  let summarizeFailedAt = 0;

  let micVad: MicVADInstance | null = null;
  let listening = true;
  let ws: WebSocket | null = null;
  let reconnectTimer: number | null = null;
  let autoPaused = false; // 因页面隐藏自动暂停,回到页面时自动恢复
  let micStream: MediaStream | null = null;
  let restartingMic = false;
  /** 短插话超时也没等到下一句时,时长够这个阈值就单独送识别(太短的"嗯"丢掉) */
  const INTERJECTION_DELIVER_SAMPLES = 8000; // 16kHz × 0.5s

  const player = new AudioPlayer();
  let speechCandidate = false;

  // 当前回答的气泡(流式文本)
  let assistantBubble: HTMLDivElement | null = null;
  let assistantText = '';
  // 本轮回答是否被打断:打断后丢弃后续 bot_text,只保留实际播出来的文本进历史
  let interruptedTurn = false;
  // 本轮回答收到的音频字节数(排查"没声音"用)
  let turnAudioBytes = 0;
  let turnAudioWarned = false;

  // 语速:会话级,改动后重连生效
  const savedSpeed = localStorage.getItem('tts-speed');
  if (savedSpeed) speedSelect.value = savedSpeed;
  function currentSpeed(): number {
    return Number(speedSelect.value) || 1.0;
  }

  // 深度思考:会话级,改动后重连生效(与语速一致)
  const savedThinking = localStorage.getItem('llm-thinking');
  if (savedThinking === 'on' || savedThinking === 'off') thinkingSelect.value = savedThinking;
  function currentThinking(): 'on' | 'off' {
    return thinkingSelect.value === 'off' ? 'off' : 'on';
  }

  // 音色:会话级,改动后重连生效(与语速/思考一致)
  const savedVoice = localStorage.getItem('tts-voice');
  if (savedVoice && Array.from(voiceSelect.options).some((o) => o.value === savedVoice)) {
    voiceSelect.value = savedVoice;
  }
  function currentVoice(): string {
    return voiceSelect.value || 'suqing';
  }

  // 定时器包装:window.setTimeout 必须以 window 为 this 调用。
  // 直接放 { setTimeout, clearTimeout } 进对象,调用时 this 变成该对象,
  // 浏览器里会抛 TypeError: Illegal invocation(整段语音被静默丢掉,日志里是 unhandledrejection)。
  const timers = {
    setTimeout: (fn: () => void, ms: number): number => window.setTimeout(fn, ms),
    clearTimeout: (id: unknown): void => window.clearTimeout(id as number),
  };

  // ---------- 打断状态机 ----------
  const machine = new InterruptionStateMachine(
    {
      pauseBotAudio: () => player.pause(),
      resumeBotAudio: () => player.resume(),
      beginInterrupt: () => {
        player.discard();
        interruptedTurn = true;
        send({ type: 'interrupt' });
        setStatus('🎤 正在听…(AI 思考继续)');
      },
    },
    timers,
    SUSTAIN_MS,
  );

  const interjections = new InterjectionBuffer(
    timers,
    MERGE_TIMEOUT_MS,
    () => {
      const pending = interjections.take();
      if (pending && pending.length >= INTERJECTION_DELIVER_SAMPLES) {
        sendUtterance(pending); // 没等到下一句:说过的整句也别吞掉
      } else {
        setStatus('🟢 聆听中…');
      }
    },
  );

  // ---------- 历史持久化 ----------
  let persistTimer: ReturnType<typeof setTimeout> | null = null;
  function persistSession(): void {
    if (persistTimer) clearTimeout(persistTimer);
    persistTimer = setTimeout(async () => {
      try {
        await fetch('/api/history', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: sessionId, messages: history, summary, summarizedCount: summarizedUpTo }),
        });
      } catch (e) {
        console.warn('保存历史失败:', e);
      }
    }, 400);
  }

  /**
   * 旧对话滚动摘要:历史超过 50 条时,把「除最近 40 条以外」的未摘要部分交给后端压成摘要。
   * 摘要与折叠位置随会话持久化,重连/刷新后仍能带上。
   */
  const COMPACT_RING_LEN = 2 * Math.PI * 7.5; // 与 svg 里 r=7.5 对应

  function updateCompactBar(): void {
    const pending = Math.max(0, history.length - summarizedUpTo);
    const p = compactionProgress(pending, SUMMARY_TRIGGER);
    compactBar.hidden = false;
    compactBar.classList.toggle('summarizing', summarizing);
    compactRingFg.style.strokeDashoffset = String(COMPACT_RING_LEN * (1 - p.percent / 100));
    compactText.textContent = summarizing ? '整理中' : `${p.percent}%`;
    compactBar.title =
      `记忆压缩 ${p.used}/${p.total} 条` +
      (summarizing
        ? ' · 正在整理旧对话…'
        : p.remaining > 0
          ? ` · 还差 ${p.remaining} 条触发摘要`
          : ' · 即将压缩') +
      `\n旧消息超过 ${SUMMARY_TRIGGER} 条自动压成摘要，最近 ${CONTEXT_LIMIT} 条原话保留` +
      `\n已归档前 ${summarizedUpTo} 条 · 摘要 ${summary.length} 字`;
  }

  async function maybeSummarize(): Promise<void> {
    if (summarizing) return;
    if (history.length - summarizedUpTo <= SUMMARY_TRIGGER) return;
    if (Date.now() - summarizeFailedAt < 30000) return;
    const foldEnd = alignFoldEnd(history, history.length - CONTEXT_LIMIT, summarizedUpTo);
    const chunk = history.slice(summarizedUpTo, foldEnd);
    if (!chunk.length) return;
    summarizing = true;
    updateCompactBar();
    try {
      const r = await fetch('/api/summary', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ summary, messages: chunk }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = (await r.json()) as { summary?: string };
      const next = (d.summary || '').trim();
      if (!next) throw new Error('返回了空摘要');
      summary = next;
      summarizedUpTo = foldEnd;
      persistSession();
      log('info', `旧对话已压成摘要:折叠 ${chunk.length} 条,摘要 ${summary.length} 字,保留最近 ${CONTEXT_LIMIT} 条`);
    } catch (err) {
      summarizeFailedAt = Date.now();
      log('warn', `旧对话摘要生成失败(30 秒后重试): ${String(err)}`);
    } finally {
      summarizing = false;
      updateCompactBar();
    }
  }

  function fmtTime(ts: number): string {
    const d = new Date(ts);
    const p = (n: number) => String(n).padStart(2, '0');
    return `${d.getMonth() + 1}/${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function renderMessages(msgs: ChatMessage[]): void {
    chatLog.innerHTML = '';
    for (const m of msgs) {
      const div = document.createElement('div');
      div.className = `msg ${m.role}`;
      div.textContent = m.content;
      chatLog.appendChild(div);
    }
    chatLog.scrollTop = chatLog.scrollHeight;
    updateCompactBar();
  }

  // ---------- WebSocket ----------
  function connect(): void {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (ws) {
      // 丢开旧连接:解绑回调,避免它触发额外一条重连链(双连接/重复会话)
      const old = ws;
      old.onopen = null;
      old.onmessage = null;
      old.onclose = null;
      old.onerror = null;
      try {
        old.close();
      } catch {
        /* 忽略 */
      }
      ws = null;
    }
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
      const u = history.filter((m) => m.role === 'user').length;
      const a = history.filter((m) => m.role === 'assistant').length;
      log('info', `ws 已连接 → 发送 hello(历史 ${history.length} 条,用户 ${u} / 助手 ${a};带最近 ${Math.min(history.length, CONTEXT_LIMIT)} 条 + 摘要 ${summary.length} 字,思考=${currentThinking()})`);
      send({ type: 'hello', messages: history.slice(-CONTEXT_LIMIT), summary, speed: currentSpeed(), thinking: currentThinking(), voice: currentVoice() });
      flushOutbox();
      if (listening) setStatus('🟢 聆听中…');
    };
    ws.onmessage = (e) => {
      try {
        handleServer(JSON.parse(e.data));
      } catch {
        /* 非法消息忽略 */
      }
    };
    ws.onclose = () => {
      ws = null;
      if (!listening) return;
      log('warn', 'ws 断开,3s 后重连');
      setStatus('⚠️ 与服务断开,3s 后重连…');
      reconnectTimer = window.setTimeout(connect, 3000);
    };
    ws.onerror = () => {
      log('warn', 'ws 连接出错');
      ws?.close();
    };
  }

  // 断线期间的上行消息先排队,重连后补发,避免"说了没反应"
  const outbox: string[] = [];
  function send(obj: Record<string, unknown>): void {
    const data = JSON.stringify(obj);
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(data);
      return;
    }
    if (obj.type === 'hello') return; // hello 由 onopen 自己发
    outbox.push(data);
    if (outbox.length > 40) outbox.shift();
  }

  function flushOutbox(): void {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    while (outbox.length) ws.send(outbox.shift() as string);
  }

  interface ServerMsg {
    type: string;
    data?: string;
    rate?: number;
    content?: string;
    message?: string;
    spoken?: string;
    interrupted?: boolean;
  }

  function handleServer(msg: ServerMsg): void {
    switch (msg.type) {
      case 'audio': {
        const raw = base64ToBytes(msg.data || '');
        turnAudioBytes += raw.length;
        if (player.suspended && !turnAudioWarned) {
          turnAudioWarned = true;
          log('warn', '收到音频但 AudioContext 处于 suspended(可能放不出声)');
        }
        if (raw.length >= 2) player.feed(raw.buffer as ArrayBuffer, msg.rate || 24000);
        setStatus('🔊 正在回答…(说话可打断)');
        break;
      }
      case 'bot_text': {
        if (interruptedTurn && assistantBubble) break; // 被打断:模型还在流式生成,但用户没在听,不显示也不记
        if (!assistantBubble) {
          assistantBubble = addMessage('assistant', '') as HTMLDivElement;
          assistantText = '';
        }
        assistantText += msg.content || '';
        assistantBubble.textContent = assistantText;
        chatLog.scrollTop = chatLog.scrollHeight;
        break;
      }
      case 'bot_end': {
        // spoken 是服务端实际推给播放器的文本;被打断时只保留这一段,
        // 避免「用户没听到的后半段」回灌上下文把模型带偏
        const spoken = typeof msg.spoken === 'string' ? msg.spoken.trim() : '';
        const wasInterrupted = interruptedTurn || msg.interrupted === true;
        const finalText = wasInterrupted ? spoken : assistantText.trim() || spoken;
        if (!assistantBubble && finalText) {
          assistantBubble = addMessage('assistant', '') as HTMLDivElement;
        }
        if (assistantBubble) {
          assistantBubble.textContent = wasInterrupted
            ? finalText
              ? `${finalText} …`
              : '（已被打断）'
            : assistantBubble.textContent || '';
        }
        if (finalText) {
          history.push({ role: 'assistant', content: finalText, ts: Date.now() });
          persistSession();
          updateCompactBar();
        }
        assistantBubble = null;
        assistantText = '';
        interruptedTurn = false;
        log(
          'info',
          wasInterrupted
            ? `bot_end(被打断, 只保留播放部分 ${finalText.length} 字)`
            : `bot_end(回答结束, ${finalText.length} 字)`,
        );
        settleStatusAfterPlayback();
        void maybeSummarize();
        break;
      }
      case 'user_text': {
        log('info', `识别/用户文本: ${msg.content || ''}`);
        turnAudioBytes = 0;
        turnAudioWarned = false;
        const said = (msg.content || '').trim();
        addMessage('user', said);
        if (said) {
          // 用户话轮也要进历史/上下文,否则重连和重载后 LLM 只看到助手自己说过的话
          history.push({ role: 'user', content: said, ts: Date.now() });
          persistSession();
          updateCompactBar();
        }
        setStatus('💭 思考中…');
        break;
      }
      case 'notice': {
        log('info', `服务端提示: ${msg.message || ''}`);
        setStatus(msg.message || '');
        break;
      }
      case 'error': {
        log('error', `服务端错误: ${msg.message || '服务出错'}`);
        addMessage('system', `⚠️ ${msg.message || '服务出错'}`);
        setStatus('❌ ' + (msg.message || '服务出错'));
        break;
      }
      default:
        break;
    }
  }

  // ---------- 语音话轮上行 ----------
  function sendUtterance(audio: Float32Array): void {
    const bytes = float32ToInt16(audio);
    log('info', `上行语音 ${(audio.length / 16000).toFixed(2)}s → 服务端`);
    send({ type: 'utterance', data: bytesToBase64(bytes), rate: 16000 });
    setStatus('🧠 识别中…');
  }

  // ---------- VAD 事件 ----------
  function onSpeechStart(): void {
    speechCandidate = true;
    log('info', `VAD 语音开始 (botSpeaking=${player.active})`);
    if (!player.active) setStatus('🎤 正在听…');
  }

  function onSpeechRealStart(): void {
    speechCandidate = true;
    machine.speechConfirmed(player.active);
    log('info', `VAD 确认真实语音 (botSpeaking=${player.active}, state=${machine.state})`);
    if (machine.state === 'idle') setStatus('🎤 正在听…');
  }

  function onVADMisfire(): void {
    speechCandidate = false;
    log('info', 'VAD 误触发(忽略)');
    if (!player.active) setStatus('🟢 聆听中…');
  }

  function onSpeechEnd(audio: Float32Array): void {
    speechCandidate = false;
    if (!audio || audio.length < 1600) {
      log('info', `VAD 语音结束但太短被丢弃 (${((audio?.length || 0) / 16000).toFixed(2)}s)`);
      setStatus(player.active ? '🔊 正在回答…' : '🟢 聆听中…');
      return;
    }
    const decision = machine.speechEnded();
    log('info', `VAD 语音结束 ${(audio.length / 16000).toFixed(2)}s → ${decision.kind}`);
    if (decision.kind === 'interjection') {
      interjections.add(audio); // 短插话:等合并窗口内的下一句
      return;
    }
    const buffered = interjections.take();
    const utterance = buffered ? concatFloat32(buffered, audio) : audio;
    sendUtterance(utterance);
  }

  function onVadError(e: unknown): void {
    const err = e as { name?: string; message?: string };
    log('error', `VAD 错误: ${err?.name || 'Error'} ${err?.message || String(e)}`);
    if (err && (err.name === 'NotAllowedError' || err.message?.includes('permission'))) {
      setStatus('❌ 麦克风权限被拒绝,请在浏览器地址栏允许麦克风。');
      sttWarning.hidden = false;
    } else {
      setStatus('⚠️ VAD 异常:' + (err?.message || String(e)));
    }
  }

  // ---------- 打字输入(完整打断) ----------
  function submitText(): void {
    const text = textInput.value.trim();
    if (!text) return;
    textInput.value = '';
    log('info', `上行文字: ${text.slice(0, 80)}`);
    player.discard();
    machine.reset();
    interjections.clear();
    send({ type: 'interrupt' });
    interruptedTurn = true;
    send({ type: 'text', content: text });
    // 用户气泡由服务端回显的 user_text 统一渲染,这里不本地插入,避免重复
    setStatus('💭 思考中…');
  }

  // ---------- 聆听开关 ----------
  function setListening(on: boolean): void {
    log('info', `聆听开关: on=${on}`);
    listening = on;
    if (on) autoPaused = false;
    if (on) {
      listenBtn.textContent = '⏸ 暂停聆听';
      listenIndicator.hidden = false;
      listenText.textContent = '正在聆听,直接说话即可';
      connect();
      setStatus('🟢 聆听中…');
      if (!micVad) {
        micRetryCount = 0;
        void initVAD().then((ok) => {
          if (!ok && listening) {
            addMessage('system', `❌ 麦克风不可用: ${lastMicError}(5 秒后自动重试)`);
            scheduleMicRetry('麦克风不可用');
          }
        });
        return;
      }
      void Promise.resolve(micVad.start()).catch(onVadError);
    } else {
      if (micVad) micVad.pause();
      player.discard();
      machine.reset();
      interjections.clear();
      listenBtn.textContent = '▶ 开始聆听';
      listenIndicator.hidden = true;
      setStatus('⏸ 已暂停聆听(可用文字输入)');
    }
  }

  // ---------- 历史会话 ----------
  async function refreshHistoryList(): Promise<void> {
    if (historyPanel.hidden) return;
    try {
      const r = await fetch('/api/history');
      const d = await r.json();
      const list = d.sessions || [];
      historyListEl.innerHTML = '';
      if (!list.length) {
        const e = document.createElement('div');
        e.className = 'history-empty';
        e.textContent = '暂无历史对话';
        historyListEl.appendChild(e);
        return;
      }
      for (const s of list) {
        const item = document.createElement('div');
        item.className = 'history-item';
        if (s.id === sessionId) item.classList.add('current');
        const info = document.createElement('div');
        info.className = 'history-item-info';
        const title = document.createElement('div');
        title.className = 'history-item-title';
        title.textContent = s.title;
        const meta = document.createElement('div');
        meta.className = 'history-item-meta';
        meta.textContent = `${fmtTime(s.updatedAt)} · ${s.count} 条`;
        info.appendChild(title);
        info.appendChild(meta);
        const btns = document.createElement('div');
        btns.className = 'history-item-btns';
        const load = document.createElement('button');
        load.textContent = '加载';
        load.dataset.load = s.id;
        const del = document.createElement('button');
        del.textContent = '删除';
        del.className = 'danger';
        del.dataset.del = s.id;
        btns.appendChild(load);
        btns.appendChild(del);
        item.appendChild(info);
        item.appendChild(btns);
        historyListEl.appendChild(item);
      }
    } catch (e) {
      console.warn('读取历史失败:', e);
      historyListEl.innerHTML = '<div class="history-empty">历史读取失败</div>';
    }
  }

  historyBtn.addEventListener('click', () => {
    historyPanel.hidden = !historyPanel.hidden;
    if (!historyPanel.hidden) void refreshHistoryList();
  });

  type SoulItem = { name: string; content: string };
  let soulList: SoulItem[] = [];
  let activeSoul = '';

  function renderSoulOptions(selectName?: string): void {
    const keep = selectName ?? soulSelect.value;
    soulSelect.innerHTML = '';
    for (const s of soulList) {
      const o = document.createElement('option');
      o.value = s.name;
      o.textContent = s.name + (s.name === activeSoul ? '（当前）' : '');
      soulSelect.appendChild(o);
    }
    if (keep && soulList.some((s) => s.name === keep)) soulSelect.value = keep;
    const cur = soulList.find((s) => s.name === soulSelect.value);
    soulText.value = cur ? cur.content : '';
  }

  async function refreshSouls(): Promise<void> {
    const r = await fetch('/api/souls');
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = (await r.json()) as { active?: string; souls?: SoulItem[] };
    soulList = Array.isArray(d.souls) ? d.souls : [];
    activeSoul = d.active || '';
  }

  async function openSoulEditor(): Promise<void> {
    try {
      await refreshSouls();
      soulMsg.textContent = '';
      soulPanel.hidden = false;
      historyPanel.hidden = true;
      renderSoulOptions(activeSoul);
      soulText.focus();
    } catch (err) {
      setStatus('❌ 读取人设失败:' + String(err));
    }
  }

  function newSoul(): void {
    const name = soulNewName.value.trim();
    if (!name) {
      soulMsg.textContent = '先输入新人设名称';
      return;
    }
    if (soulList.some((s) => s.name === name)) {
      soulMsg.textContent = '同名的人设已经有了';
      return;
    }
    soulList.push({ name, content: '' });
    soulNewName.value = '';
    renderSoulOptions(name);
    soulMsg.textContent = '新建中,写好人设后点保存';
    soulText.focus();
  }

  async function persistSoul(): Promise<boolean> {
    const name = soulSelect.value;
    if (!name) {
      soulMsg.textContent = '先新建或选择一个人设';
      return false;
    }
    const text = soulText.value.trim();
    if (!text) {
      soulMsg.textContent = '人设不能为空';
      return false;
    }
    soulSave.disabled = true;
    soulApply.disabled = true;
    try {
      const r = await fetch('/api/souls/' + encodeURIComponent(name), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ soul: text }),
      });
      const d = (await r.json().catch(() => ({}))) as { detail?: string; active?: string };
      if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
      const entry = soulList.find((s) => s.name === name);
      if (entry) entry.content = text;
      if (typeof d.active === 'string') activeSoul = d.active;
      soulMsg.textContent = `已保存「${name}」`;
      log('info', `人设「${name}」已保存(${text.length} 字)`);
      return true;
    } catch (err) {
      soulMsg.textContent = `保存失败:${err instanceof Error ? err.message : String(err)}`;
      return false;
    } finally {
      soulSave.disabled = false;
      soulApply.disabled = false;
    }
  }

  async function applySoul(): Promise<void> {
    const name = soulSelect.value;
    if (!(await persistSoul())) return;
    try {
      const r = await fetch('/api/souls/active', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      activeSoul = name;
      soulPanel.hidden = true;
      log('info', `当前人设切换为「${name}」,重连生效`);
      setStatus(`当前人设:${name},重连生效…`);
      connect();
    } catch (err) {
      soulMsg.textContent = `切换失败:${err instanceof Error ? err.message : String(err)}`;
    }
  }

  async function deleteSoul(): Promise<void> {
    const name = soulSelect.value;
    if (!name) return;
    if (!window.confirm(`删除人设「${name}」?`)) return;
    try {
      const r = await fetch('/api/souls/' + encodeURIComponent(name), { method: 'DELETE' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      await refreshSouls();
      renderSoulOptions(activeSoul);
      soulMsg.textContent = `已删除「${name}」`;
      log('info', `人设「${name}」已删除`);
    } catch (err) {
      soulMsg.textContent = `删除失败:${err instanceof Error ? err.message : String(err)}`;
    }
  }

  soulBtn.addEventListener('click', () => void openSoulEditor());
  soulSelect.addEventListener('change', () => {
    renderSoulOptions(soulSelect.value);
    soulMsg.textContent =
      soulSelect.value === activeSoul ? '' : `当前生效的是「${activeSoul}」`;
  });
  soulNew.addEventListener('click', newSoul);
  soulDelete.addEventListener('click', () => void deleteSoul());
  soulCancel.addEventListener('click', () => {
    soulPanel.hidden = true;
  });
  soulSave.addEventListener('click', () => {
    void persistSoul().then((ok) => {
      if (ok && soulSelect.value === activeSoul) {
        soulPanel.hidden = true;
        connect();
      }
    });
  });
  soulApply.addEventListener('click', () => void applySoul());

  historyListEl.addEventListener('click', async (e) => {
    const target = e.target as HTMLElement;
    const loadBtn = target.closest('[data-load]') as HTMLElement | null;
    const delBtn = target.closest('[data-del]') as HTMLElement | null;
    if (loadBtn) {
      const id = loadBtn.dataset.load!;
      try {
        const r = await fetch('/api/history/' + id);
        if (!r.ok) throw new Error('会话不存在或已删除');
        const d = await r.json();
        sessionId = id;
        localStorage.setItem('sessionId', sessionId);
        history.length = 0;
        history.push(...(d.session.messages || []));
        summary = d.session.summary || '';
        summarizedUpTo = Math.min(Number(d.session.summarizedUpTo) || 0, history.length);
        renderMessages(history);
        setStatus(`已加载历史对话(${history.length} 条)。`);
        historyPanel.hidden = true;
        void refreshHistoryList();
        connect(); // 新历史 = 新服务端会话
      } catch (err) {
        setStatus('❌ 加载历史失败:' + (err as Error).message);
      }
    } else if (delBtn) {
      try {
        await fetch('/api/history/' + delBtn.dataset.del, { method: 'DELETE' });
        void refreshHistoryList();
      } catch (err) {
        console.warn('删除失败:', err);
      }
    }
  });

  function startNewConversation(): void {
    player.discard();
    machine.reset();
    interjections.clear();
    sessionId = newSessionId();
    localStorage.setItem('sessionId', sessionId);
    history.length = 0;
    summary = '';
    summarizedUpTo = 0;
    renderMessages([]);
    assistantBubble = null;
    assistantText = '';
    setStatus('已开始新对话。');
    void refreshHistoryList();
    connect();
  }

  async function restoreSession(): Promise<void> {
    try {
      const r = await fetch('/api/history/' + sessionId);
      if (!r.ok) return;
      const d = await r.json();
      history.push(...(d.session.messages || []));
      summary = d.session.summary || '';
      summarizedUpTo = Math.min(Number(d.session.summarizedUpTo) || 0, history.length);
      renderMessages(history);
      updateCompactBar();
      if (history.length) {
        setStatus(`已恢复上次对话(${history.length} 条)。`);
      }
    } catch (e) {
      console.warn('恢复会话失败:', e);
    }
  }

  // ---------- 工具 ----------
  function addMessage(role: string, content: string): HTMLElement {
    const div = document.createElement('div');
    div.className = `msg ${role}`;
    div.textContent = content;
    chatLog.appendChild(div);
    chatLog.scrollTop = chatLog.scrollHeight;
    return div;
  }

  function setStatus(text: string): void {
    statusEl.textContent = text;
  }

  /**
   * 回答合成结束后,声音还要播一会儿(bot_end 走紧急消息,会先于排队音频到达)。
   * 等播放器真正空闲再把状态从"正在回答"切回"聆听中",最多等 60 秒。
   */
  function settleStatusAfterPlayback(attempt = 0): void {
    if (attempt > 200) return;
    if (player.active) {
      setTimeout(() => settleStatusAfterPlayback(attempt + 1), 300);
      return;
    }
    if (statusEl.textContent.startsWith('🔊') || statusEl.textContent.startsWith('💭')) {
      setStatus(listening ? '🟢 聆听中…' : '⏸ 已暂停聆听(可用文字输入)');
    }
    if (turnAudioBytes > 0) {
      log('info', `本轮回答音频 ${turnAudioBytes} 字节 ≈ ${(turnAudioBytes / 48000).toFixed(1)}s(24kHz 16bit)`);
      turnAudioBytes = 0;
      turnAudioWarned = false;
    }
  }

  function float32ToInt16(f32: Float32Array): ArrayBuffer {
    const buf = new ArrayBuffer(f32.length * 2);
    const view = new DataView(buf);
    for (let i = 0; i < f32.length; i++) {
      const s = Math.max(-1, Math.min(1, f32[i]));
      view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return buf;
  }

  function concatFloat32(a: Float32Array, b: Float32Array): Float32Array {
    const out = new Float32Array(a.length + b.length);
    out.set(a, 0);
    out.set(b, a.length);
    return out;
  }

  function bytesToBase64(bytes: ArrayBuffer): string {
    const arr = new Uint8Array(bytes);
    let bin = '';
    const CHUNK = 0x8000;
    for (let i = 0; i < arr.length; i += CHUNK) {
      bin += String.fromCharCode(...arr.subarray(i, i + CHUNK));
    }
    return btoa(bin);
  }

  function base64ToBytes(b64: string): Uint8Array {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  // ---------- 配置 ----------
  function renderConfig(cfg: Record<string, unknown>): void {
    const asrInfo =
      cfg.asrProvider === 'local-sherpa'
        ? `本地 sherpa-onnx · SenseVoice${cfg.asrLocalReady ? '' : '(加载中…)'}`
        : cfg.asrProvider === 'siliconflow'
          ? `<code>${cfg.asrModel}</code>`
          : '浏览器识别';
    const ttsInfo =
      cfg.ttsProvider === 'local-mili'
        ? `本地 mili-tts${cfg.ttsLocalReady ? '' : '(加载中…)'}`
        : cfg.ttsAvailable
          ? `<code>${cfg.ttsModel}</code> · <code>${cfg.ttsVoice}</code>`
          : '无合成';
    configBar.innerHTML =
      `LLM:<code>${cfg.baseUrl}</code> / <code>${cfg.model}</code> · ` +
      `识别:${asrInfo} · 合成:${ttsInfo}`;
  }

  // ---------- 麦克风采集 / 电平表 ----------
  let meterCtx: AudioContext | null = null;
  let meterSource: MediaStreamAudioSourceNode | null = null;
  let meterRaf = 0;
  let lastMicSignalAt = performance.now();
  let micSilentWarned = false;

  function startMicMeter(stream: MediaStream): void {
    const bar = document.getElementById('mic-level');
    if (!bar) return;
    try {
      if (!meterCtx) meterCtx = new AudioContext();
      void meterCtx.resume().catch(() => {});
      if (meterSource) meterSource.disconnect();
      meterSource = meterCtx.createMediaStreamSource(stream);
      const analyser = meterCtx.createAnalyser();
      analyser.fftSize = 512;
      meterSource.connect(analyser);
      const buf = new Uint8Array(analyser.fftSize);
      lastMicSignalAt = performance.now();
      const loop = (): void => {
        analyser.getByteTimeDomainData(buf);
        let peak = 0;
        for (let i = 0; i < buf.length; i += 1) {
          const v = Math.abs(buf[i] - 128) / 128;
          if (v > peak) peak = v;
        }
        if (peak > 0) {
          lastMicSignalAt = performance.now();
          if (micSilentWarned) {
            micSilentWarned = false;
            addMessage('system', '🎤 麦克风有信号了。');
          }
        }
        bar.style.width = `${Math.min(100, Math.round(peak * 500))}%`;
        meterRaf = requestAnimationFrame(loop);
      };
      cancelAnimationFrame(meterRaf);
      loop();
    } catch (err) {
      console.warn('麦克风电平表启动失败:', err);
    }
  }

  /** 自己拿麦克风流:固定 16k 单声道 + 3A 参数,并盯住 track 断开、把设备名显示在光球提示上 */
  async function openMicStream(): Promise<MediaStream> {
    const deviceId = localStorage.getItem('mic-device') || '';
    const audio: MediaTrackConstraints = {
      channelCount: 1,
      echoCancellation: true,
      autoGainControl: true,
      noiseSuppression: true,
    };
    if (deviceId) audio.deviceId = { exact: deviceId };
    const stream = await navigator.mediaDevices.getUserMedia({ audio });
    micStream = stream;
    const track = stream.getAudioTracks()[0];
    if (track) {
      const label = track.label || '默认麦克风';
      log('info', `麦克风流已打开: ${label} (track=${track.readyState}, deviceId=${track.getSettings().deviceId || '默认'})`);
      document.querySelector('.orb')?.setAttribute('title', `麦克风:${label}`);
      track.addEventListener('ended', () => {
        if (stream === micStream) handleMicLost('麦克风连接断开'); // 旧流被替换掉的 ended 不算
      });
    }
    startMicMeter(stream);
    void refreshMicDevices();
    return stream;
  }

  /** 麦克风下拉框:列出可用输入设备(需先拿到麦克风权限才能读到设备名) */
  async function refreshMicDevices(): Promise<void> {
    try {
      const devices = (await navigator.mediaDevices.enumerateDevices()).filter(
        (d) => d.kind === 'audioinput' && d.deviceId !== 'default' && d.deviceId !== 'communications',
      );
      const saved = localStorage.getItem('mic-device') || '';
      micSelect.innerHTML = '';
      const auto = document.createElement('option');
      auto.value = '';
      auto.textContent = '系统默认';
      micSelect.appendChild(auto);
      for (const d of devices) {
        const o = document.createElement('option');
        o.value = d.deviceId;
        o.textContent = d.label || '麦克风';
        micSelect.appendChild(o);
      }
      micSelect.value = [...micSelect.options].some((o) => o.value === saved) ? saved : '';
    } catch (err) {
      console.warn('枚举麦克风失败:', err);
    }
  }

  /** 设备被拔掉/蓝牙掉线/系统切换输入设备:重建采集链路,别让 VAD 对着一路静音空转 */
  let micRetryTimer: number | null = null;
  let micRetryCount = 0;
  let lastMicError = '';
  let micDropTimes: number[] = [];

  function clearMicRetry(): void {
    if (micRetryTimer !== null) {
      clearTimeout(micRetryTimer);
      micRetryTimer = null;
    }
  }

  function scheduleMicRetry(reason: string): void {
    clearMicRetry();
    if (!listening) return;
    if (micRetryCount >= 5) {
      micRetryCount = 0;
      addMessage('system', '⛔ 麦克风重连多次失败:检查设备是否被其他程序独占/被静音,或换个麦克风,然后点「开始聆听」重试。');
      log('error', '麦克风重连连续失败(5 次),已停止自动重试');
      return;
    }
    micRetryCount += 1;
    log('info', `将在 5 秒后重试麦克风(第 ${micRetryCount}/5 次)`);
    micRetryTimer = window.setTimeout(() => {
      micRetryTimer = null;
      if (listening && !micVad) handleMicLost(reason, true);
    }, 5000);
  }

  function handleMicLost(reason: string, fromRetry = false): void {
    if (!listening || restartingMic) return;
    if (!fromRetry) micRetryCount = 0;
    restartingMic = true;
    clearMicRetry();
    log('warn', `麦克风需要重连: ${reason} (listening=${listening})`);
    if (reason.includes('断开')) {
      const now = Date.now();
      micDropTimes = micDropTimes.filter((t) => now - t < 60000);
      micDropTimes.push(now);
      if (micDropTimes.length >= 3) {
        micDropTimes = [];
        addMessage('system', '⚠️ 这个麦克风 1 分钟内连续断开了 3 次:设备/驱动可能不稳定,建议在下方「麦克风」里换个输入设备。');
      }
    }
    addMessage('system', `🔄 ${reason},正在重连麦克风…`);
    setStatus('🔄 正在重连麦克风…');
    void (async () => {
      let ok = false;
      try {
        try {
          await micVad?.destroy?.();
        } catch {
          /* 忽略 */
        }
        micVad = null;
        micStream = null;
        ok = await initVAD();
      } catch (err) {
        onVadError(err);
      } finally {
        restartingMic = false;
      }
      if (ok) {
        const label = micStream?.getAudioTracks()[0]?.label || '麦克风';
        micRetryCount = 0;
        log('info', `麦克风重连成功: ${label}`);
        addMessage('system', `✅ 麦克风已重连: ${label}`);
      } else {
        log('error', `麦克风重连失败: ${lastMicError || reason}`);
        addMessage('system', `❌ 麦克风重连失败: ${lastMicError || reason}(将自动重试)`);
        scheduleMicRetry(reason);
      }
    })();
  }

  async function createMicVad(): Promise<void> {
    micVad = await window.vad.MicVAD.new({
      model: 'v5',
      baseAssetPath: '/vendor/vad/',
      onnxWASMBasePath: '/vendor/ort/',
      getStream: openMicStream,
      resumeStream: openMicStream,
      pauseStream: async (stream) => {
        stream.getTracks().forEach((t) => t.stop());
      },
      onSpeechStart,
      onSpeechRealStart,
      onVADMisfire,
      onSpeechEnd,
      onError: onVadError,
      // 停顿容忍:redemptionMs 是「说完后要静默多久才判定话轮结束」。
      // 500ms 太急,人说话中间换气/找词就会被切断,改成从容的 1200ms;
      // 前补白 800ms 覆盖首音节,minSpeechMs 400ms 过滤咳嗽/杂音。
      redemptionMs: 1200,
      preSpeechPadMs: 800,
      minSpeechMs: 400,
    });
    log('info', 'VAD 参数: 静默判定 1200ms / 前补白 800ms / 最短语音 400ms');
  }

  // ---------- VAD 初始化 ----------
  let vadAnnounced = false;
  async function initVAD(): Promise<boolean> {
    if (!window.vad || !window.vad.MicVAD) {
      sttWarning.hidden = false;
      setStatus('⚠️ VAD 库加载失败,请刷新页面重试。');
      lastMicError = 'VAD 库加载失败';
      return false;
    }
    try {
      await createMicVad();
      if (!listening) micVad?.pause();
      sttWarning.hidden = true;
      if (listening) {
        listenIndicator.hidden = false;
        setStatus('🟢 聆听中…');
      }
      if (!vadAnnounced) {
        vadAnnounced = true;
        addMessage('system', '✅ 麦克风就绪:直接说话即可,说完整句后自动识别。');
      }
      return true;
    } catch (err) {
      const e = err as { name?: string; message?: string };
      lastMicError = `${e?.name || 'Error'}: ${e?.message || String(err)}`;
      log('error', `VAD/MicVAD 初始化失败: ${lastMicError}`);
      micVad = null;
      sttWarning.hidden = false;
      setStatus('❌ 麦克风不可用:' + lastMicError + '(仍可使用文字输入)');
      return false;
    }
  }

  // ---------- 事件 ----------
  listenBtn.addEventListener('click', () => setListening(!listening));
  sendBtn.addEventListener('click', submitText);
  textInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') submitText();
  });
  clearBtn.addEventListener('click', startNewConversation);
  speedSelect.addEventListener('change', () => {
    localStorage.setItem('tts-speed', speedSelect.value);
    connect(); // 语速会话级生效:重连
  });
  voiceSelect.addEventListener('change', () => {
    localStorage.setItem('tts-voice', currentVoice());
    log('info', `音色切换 → ${currentVoice()},重连生效`);
    connect(); // 音色会话级生效:重连
  });
  thinkingSelect.addEventListener('change', () => {
    localStorage.setItem('llm-thinking', currentThinking());
    log('info', `思考开关切换 → ${currentThinking()},重连生效`);
    connect(); // 思考会话级生效:重连
  });
  // 浏览器自动播放策略:首次需要用户手势
  document.addEventListener(
    'pointerdown',
    () => void player.unlock(),
    { once: true, capture: true },
  );
  document.addEventListener('visibilitychange', () => {
    log('info', `页面可见性变化: hidden=${document.hidden}, listening=${listening}, autoPaused=${autoPaused}`);
    if (document.hidden) {
      if (listening) {
        autoPaused = true; // 页面不可见时先放掉麦克风,回来自动恢复
        setListening(false);
      }
    } else if (autoPaused) {
      autoPaused = false;
      setListening(true);
    }
  });

  // 系统输入设备变化(插拔耳机 / 蓝牙切换 / 改默认设备):重建采集链路
  navigator.mediaDevices?.addEventListener?.('devicechange', () => {
    log('info', '系统输入设备发生变化(devicechange)');
    void refreshMicDevices();
    if (listening) handleMicLost('检测到麦克风设备变化');
  });

  // 手动换输入设备:记住选择并重建采集链路
  micSelect.addEventListener('change', () => {
    if (micSelect.value) localStorage.setItem('mic-device', micSelect.value);
    else localStorage.removeItem('mic-device');
    log('info', `选择麦克风: ${micSelect.selectedOptions[0]?.textContent || '(系统默认)'}`);
    handleMicLost('切换了麦克风设备');
  });

  // 兜底巡检:track 悄悄挂了(某些蓝牙驱动不发 ended)也能发现;顺带发现"完全没信号"
  window.setInterval(() => {
    if (!listening || restartingMic) return;
    const track = micStream?.getAudioTracks()[0];
    if (micStream && (!track || track.readyState === 'ended')) {
      handleMicLost('麦克风已断开');
      return;
    }
    if (meterCtx && !micSilentWarned && performance.now() - lastMicSignalAt > 8000) {
      micSilentWarned = true;
      log('warn', '麦克风连续 8 秒没有任何信号(疑似被静音/占用了)');
      addMessage(
        'system',
        '⚠️ 麦克风连续 8 秒没有任何信号:检查一下硬件静音键 / 系统输入音量,或换个输入设备(鼠标停在左上角麦克风图标上能看到当前设备名)。',
      );
      setStatus('⚠️ 麦克风没有信号(检查是否静音)');
    }
  }, 4000);

  // ---------- 启动 ----------
  addMessage('system', '你好!对着麦克风直接说话即可开始对话;AI 回答时说话可以打断它。');

  fetch('/api/config')
    .then((r) => r.json())
    .then(async (cfg) => {
      configBar.hidden = false;
      renderConfig(cfg);
      const voices = (cfg as { ttsVoices?: unknown }).ttsVoices;
      if (Array.isArray(voices) && voices.length) {
        const keep = currentVoice();
        voiceSelect.innerHTML = '';
        for (const v of voices) {
          const opt = document.createElement('option');
          opt.value = String(v);
          opt.textContent = String(v);
          voiceSelect.appendChild(opt);
        }
        if (Array.from(voiceSelect.options).some((o) => o.value === keep)) voiceSelect.value = keep;
      }
      log(
        'info',
        `前端启动: electron=${/Electron/i.test(navigator.userAgent)} model=${cfg.model} ` +
          `asr=${cfg.asrProvider}(${cfg.asrLocalReady}) tts=${cfg.ttsProvider}(${cfg.ttsLocalReady}) ` +
          `sr=${cfg.ttsSampleRate || 0} voice=${cfg.ttsVoice || ''}`,
      );
      void refreshHistoryList();
      const micOk = await initVAD();
      if (!micOk) {
        log('warn', `麦克风初始化失败: ${lastMicError}`);
        addMessage('system', `⚠️ 麦克风暂时不可用: ${lastMicError}(5 秒后自动重试)`);
        scheduleMicRetry('麦克风初始化失败');
      }
      await restoreSession();
      connect();
      if (cfg.asrProvider === 'local-sherpa' || cfg.ttsProvider === 'local-mili') {
        setTimeout(async () => {
          try {
            renderConfig(await (await fetch('/api/config')).json());
          } catch {
            /* 忽略 */
          }
        }, 8000);
      }
    })
    .catch(() => setStatus('⚠️ 无法加载配置,请确认服务已启动。'));
})();
