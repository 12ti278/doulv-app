$ErrorActionPreference = "SilentlyContinue"

$installDir = Join-Path $env:LOCALAPPDATA "Programs\Doulv"
$startShortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "豆绿减脂搭子.lnk"
$desktopShortcut = Join-Path ([Environment]::GetFolderPath("Desktop")) "豆绿减脂搭子.lnk"

Remove-Item $startShortcut -Force
Remove-Item $desktopShortcut -Force
Remove-Item $installDir -Recurse -Force

Write-Host "已卸载豆绿。"
Write-Host "你的数据仍保留在：$env:APPDATA\Doulv\data"
Write-Host "如需彻底删除，请手动删除这个目录。"
