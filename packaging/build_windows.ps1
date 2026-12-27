# autodeme Windows 桌面客户端一键打包脚本（Phase 1: PyInstaller --onedir）
# 用法：在仓库根目录以 PowerShell 执行：
#   powershell -ExecutionPolicy Bypass -File packaging/build_windows.ps1

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

Write-Host "[1/4] 检查 Python 3.12 环境..." -ForegroundColor Cyan
if (-not (Test-Path ".venv-win")) {
    py -3.12 -m venv .venv-win
}

$Py = Join-Path $Root ".venv-win\Scripts\python.exe"

Write-Host "[2/4] 安装项目与桌面打包依赖（pywebview + pyinstaller）..." -ForegroundColor Cyan
& $Py -m pip install --upgrade pip
& $Py -m pip install -e . "pywebview>=5.3" "pyinstaller>=6.11"

Write-Host "[3/4] 执行 PyInstaller --onedir 构建..." -ForegroundColor Cyan
& $Py -m PyInstaller packaging/autodeme.spec --clean --noconfirm

$Exe = Join-Path $Root "dist\autodeme\autodeme.exe"
if (-not (Test-Path $Exe)) {
    throw "构建失败：未生成 $Exe"
}

Write-Host "[4/4] 打包归档为 Zip..." -ForegroundColor Cyan
$OutZip = Join-Path $Root "dist\autodeme-windows-x64.zip"
if (Test-Path $OutZip) {
    Remove-Item $OutZip -Force
}
Compress-Archive -Path "dist\autodeme\*" -DestinationPath $OutZip

Write-Host "完成！可执行目录：dist\autodeme\  归档包：$OutZip" -ForegroundColor Green
