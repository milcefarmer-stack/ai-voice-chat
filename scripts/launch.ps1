# launch.ps1 — 一键召唤:后端没在跑就启动它, 然后打开浏览器页面。
# 由桌面快捷方式调用(scripts\launch.vbs 静默拉起), 也可手动运行。
param(
  [int]$Port = 3000,
  [string]$AppDir = (Split-Path -Parent $PSScriptRoot)
)
$ErrorActionPreference = 'Stop'
$url = "http://localhost:$Port"

function Test-Server {
  try { $null = Invoke-RestMethod -Uri "$url/api/config" -TimeoutSec 2; return $true } catch { return $false }
}

function Show-Error([string]$message) {
  try {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($message, '语音助手', 'OK', 'Error') | Out-Null
  } catch { }
}

if (-not (Test-Server)) {
  $startScript = Join-Path $AppDir 'scripts\start.ps1'
  $proc = Start-Process -FilePath 'powershell.exe' `
    -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', "`"$startScript`"", '-Port', $Port `
    -WindowStyle Hidden -PassThru -Wait
  if ($proc.ExitCode -ne 0 -or -not (Test-Server)) {
    Show-Error "启动失败。请查看日志:`n$AppDir\logs\server.log`n$AppDir\logs\server.err.log"
    exit 1
  }
}

Start-Process $url
