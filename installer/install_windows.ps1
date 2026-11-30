$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$sourceExe = Join-Path $here "Doulv.exe"
if (-not (Test-Path $sourceExe)) {
    throw "没有找到 Doulv.exe，请把安装包完整解压后再运行。"
}

$installDir = Join-Path $env:LOCALAPPDATA "Programs\Doulv"
New-Item -ItemType Directory -Force -Path $installDir | Out-Null
Copy-Item $sourceExe (Join-Path $installDir "Doulv.exe") -Force
Copy-Item (Join-Path $here "uninstall_windows.ps1") (Join-Path $installDir "uninstall_windows.ps1") -Force

$shell = New-Object -ComObject WScript.Shell

$startMenuDir = [Environment]::GetFolderPath("Programs")
$startShortcut = Join-Path $startMenuDir "豆绿减脂搭子.lnk"
$shortcut = $shell.CreateShortcut($startShortcut)
$shortcut.TargetPath = Join-Path $installDir "Doulv.exe"
$shortcut.WorkingDirectory = $installDir
$shortcut.IconLocation = Join-Path $installDir "Doulv.exe"
$shortcut.Description = "豆绿 · 减脂搭子"
$shortcut.Save()

$desktopDir = [Environment]::GetFolderPath("Desktop")
$desktopShortcut = Join-Path $desktopDir "豆绿减脂搭子.lnk"
$shortcut = $shell.CreateShortcut($desktopShortcut)
$shortcut.TargetPath = Join-Path $installDir "Doulv.exe"
$shortcut.WorkingDirectory = $installDir
$shortcut.IconLocation = Join-Path $installDir "Doulv.exe"
$shortcut.Description = "豆绿 · 减脂搭子"
$shortcut.Save()

Write-Host ""
Write-Host "安装完成：$installDir\Doulv.exe"
Write-Host "已创建桌面和开始菜单快捷方式。"
Write-Host "数据保存在：$env:APPDATA\Doulv\data"
Write-Host ""
Start-Process (Join-Path $installDir "Doulv.exe")
