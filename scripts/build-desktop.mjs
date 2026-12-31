/**
 * build-desktop.mjs — 把 Electron 桌面壳打包成可双击的 Windows 应用:
 *   release/语音助手-win32-x64/语音助手.exe
 * 步骤:构建前端 → 复制 Electron 运行时 → 把 desktop/ 应用代码放进 resources/app。
 */
import { execFileSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const electronDist = path.join(root, 'node_modules', 'electron', 'dist');
if (!existsSync(path.join(electronDist, 'electron.exe'))) {
  throw new Error('未找到 Electron 运行时,请先运行:node node_modules/electron/install.js');
}

// 1. 前端
execFileSync(process.execPath, [path.join(root, 'scripts', 'build-web.mjs')], {
  cwd: root,
  stdio: 'inherit',
});

// 2. 组装发布目录
const outDir = path.join(root, 'release', '语音助手-win32-x64');
rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });
cpSync(electronDist, outDir, { recursive: true });
renameSync(path.join(outDir, 'electron.exe'), path.join(outDir, '语音助手.exe'));

// 3. 应用代码(id 固定,这样用户数据目录不会随 exe 改名变化)
const appDir = path.join(outDir, 'resources', 'app');
mkdirSync(appDir, { recursive: true });
const desktopDir = path.join(root, 'desktop');
for (const file of ['main.cjs', 'splash.html', 'package.json']) {
  cpSync(path.join(desktopDir, file), path.join(appDir, file));
}
cpSync(path.join(root, 'assets', 'voice-chat.ico'), path.join(appDir, 'icon.ico'));
cpSync(path.join(root, 'assets', 'voice-chat.ico'), path.join(desktopDir, 'icon.ico'));
// 打包后告知桌面壳后端项目在哪(仍在本机项目目录里跑)
writeFileSync(
  path.join(appDir, 'config.json'),
  JSON.stringify({ appDir: root }, null, 2),
  'utf8',
);

// 4. 完成
console.log(`✅ 桌面应用已打包 → ${path.join(outDir, '语音助手.exe')}`);
