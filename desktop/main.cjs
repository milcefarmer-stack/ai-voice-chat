// 语音助手 — Electron 桌面壳
// 职责:确保本地语音后端在跑(没跑就用 scripts/start.ps1 静默拉起) → 在原生窗口加载页面 → 自动授权麦克风。
// 后端仍是项目里的 Python 服务(pipecat + FastAPI),这里只负责"像软件一样"的窗口体验。
const { app, BrowserWindow, Menu, session, shell } = require('electron');
const path = require('node:path');
const fs = require('node:fs');
const http = require('node:http');
const { spawn, execFileSync } = require('node:child_process');

const APP_URL = 'http://127.0.0.1:3000';
const TITLEBAR = { color: '#0d0e14', symbolColor: '#c7cede', height: 34 };

function resolveAppDir() {
  if (process.env.VOICE_CHAT_DIR) return process.env.VOICE_CHAT_DIR;
  try {
    const cfg = JSON.parse(fs.readFileSync(path.join(__dirname, 'config.json'), 'utf8'));
    if (cfg.appDir) return cfg.appDir;
  } catch {
    /* 开发态没有 config.json,退回上一级目录 */
  }
  return path.resolve(__dirname, '..');
}

const APP_DIR = resolveAppDir();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 桌面壳自己的排查日志 → logs/desktop.log
function dlog(...parts) {
  try {
    const dir = path.join(APP_DIR, 'logs');
    fs.mkdirSync(dir, { recursive: true });
    const ts = new Date().toLocaleString('sv-SE');
    fs.appendFileSync(path.join(dir, 'desktop.log'), `${ts} ${parts.join(' ')}\n`, 'utf8');
  } catch {
    /* 日志失败不影响启动 */
  }
}

function checkBackend(timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.get(`${APP_URL}/api/config`, { timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on('timeout', () => {
      req.destroy();
      resolve(false);
    });
    req.on('error', () => resolve(false));
  });
}

function startBackend() {
  const script = path.join(APP_DIR, 'scripts', 'start.ps1');
  return new Promise((resolve) => {
    const child = spawn(
      'powershell.exe',
      ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', script],
      { cwd: APP_DIR, windowsHide: true, stdio: 'ignore' },
    );
    child.on('error', () => resolve(false));
    child.on('exit', (code) => resolve(code === 0));
  });
}

async function ensureBackend() {
  if (await checkBackend()) {
    dlog('后端已在运行,直接复用');
    return true;
  }
  dlog('后端未运行,调用 scripts/start.ps1 拉起');
  const started = await startBackend();
  dlog(`start.ps1 结束: ${started ? '成功' : '失败/异常退出'}`);
  for (let i = 0; i < 20; i += 1) {
    if (await checkBackend()) {
      dlog('后端已就绪');
      return true;
    }
    await sleep(500);
  }
  dlog('后端启动超时(/api/config 未就绪)');
  return false;
}

function allowMicrophone() {
  const ses = session.defaultSession;
  const MIC_PERMISSIONS = new Set(['media', 'audioCapture', 'microphone']);
  ses.setPermissionRequestHandler((_wc, permission, callback) => {
    callback(MIC_PERMISSIONS.has(permission));
  });
  ses.setPermissionCheckHandler((_wc, permission) => MIC_PERMISSIONS.has(permission));
}

// 关窗口时把后端一起停掉(scripts/start.ps1 会把 PID 写进 .server.pid)
function stopBackend() {
  const pidFile = path.join(APP_DIR, '.server.pid');
  let pid = null;
  try {
    const raw = fs.readFileSync(pidFile, 'utf8').trim();
    if (/^\d+$/.test(raw)) pid = Number(raw);
  } catch {
    return;
  }
  if (!pid) return;
  // 先确认这个 PID 还是 python,避免 PID 被系统复用后误杀别的程序
  try {
    const out = execFileSync('tasklist', ['/FI', `PID eq ${pid}`, '/NH'], {
      encoding: 'utf8',
      windowsHide: true,
    });
    if (!/python/i.test(out)) {
      dlog(`关闭时跳过后端清理:PID ${pid} 已不是 python`);
      return;
    }
  } catch {
    /* tasklist 查不到就按原 PID 试一次 */
  }
  try {
    process.kill(pid);
    dlog(`关闭桌面壳:已停止后端 PID ${pid}`);
  } catch (e) {
    dlog(`停止后端 PID ${pid} 失败: ${e.message}`);
  }
  try {
    fs.unlinkSync(pidFile);
  } catch {
    /* 删不掉不影响退出 */
  }
}

function createWindow() {
  const win = new BrowserWindow({
    width: 480,
    height: 840,
    minWidth: 380,
    minHeight: 600,
    show: false,
    backgroundColor: '#0d0e14',
    title: '语音助手',
    icon: path.join(__dirname, 'icon.ico'),
    titleBarStyle: 'hidden',
    titleBarOverlay: TITLEBAR,
    webPreferences: { contextIsolation: true, sandbox: true, spellcheck: false },
  });
  win.once('ready-to-show', () => win.show());
  // 页面里出现外链一律交给系统浏览器,窗口只留在本机助手页面
  win.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.on('will-navigate', (event, url) => {
    if (!url.startsWith(APP_URL)) {
      event.preventDefault();
      shell.openExternal(url);
    }
  });
  win.webContents.on('did-fail-load', (_e, code, desc, url) => {
    dlog(`页面加载失败: ${code} ${desc} ${url}`);
  });
  win.webContents.on('did-finish-load', () => {
    dlog(`页面加载完成: ${win.webContents.getURL()}`);
  });
  win.webContents.on('render-process-gone', (_e, details) => {
    dlog(`渲染进程退出: ${details.reason} (exitCode=${details.exitCode})`);
  });
  return win;
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');
  // 本地页面跟随后端重建,别用 Chromium 的磁盘缓存(否则改完前端还看到旧界面)
  app.commandLine.appendSwitch('disable-http-cache');

  app.on('second-instance', () => {
    const [win] = BrowserWindow.getAllWindows();
    if (win) {
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
    }
  });

  app.whenReady().then(async () => {
    dlog(`桌面壳启动: electron=${process.versions.electron} appDir=${APP_DIR}`);
    Menu.setApplicationMenu(null);
    allowMicrophone();
    try {
      await session.defaultSession.clearCache();
    } catch {
      /* 清缓存失败不影响启动 */
    }
    const win = createWindow();
    const splash = path.join(__dirname, 'splash.html');
    await win.loadFile(splash);
    const ready = await ensureBackend();
    if (ready) {
      await win.loadURL(APP_URL);
    } else {
      await win.loadFile(splash, { query: { error: '1' } });
    }
  });

  app.on('window-all-closed', () => {
    app.quit();
  });

  app.on('will-quit', () => {
    stopBackend();
  });
}
