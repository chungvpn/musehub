# MuseHub Windows 本機編譯腳本
# ---------------------------------------------------------------------------
# 不想等 GitHub Actions 時，可以在自己的 Windows 上編譯同一個 MuseHub.exe。
# 需要：Windows 10/11、Python 3.12（安裝時勾 "Add python.exe to PATH"）。
#
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -SkipTests
#
# 產出：dist\MuseHub.exe 與專案根目錄的 MuseHub-win64.zip（exe＋使用說明）。
# GitHub Actions（.github/workflows/build-windows.yml）跑的是同一組步驟。
# ---------------------------------------------------------------------------

param(
    [string]$Python = "python",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
Write-Host "== 專案資料夾：$root"

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "== 建立虛擬環境 .venv"
    & $Python -m venv .venv
}
$py = Join-Path $root ".venv\Scripts\python.exe"

Write-Host "== 安裝相依套件"
& $py -m pip install --upgrade pip --quiet
& $py -m pip install -r requirements.txt pyinstaller pytest pytest-asyncio --quiet
if ($LASTEXITCODE -ne 0) { throw "pip install 失敗" }

if (-not $SkipTests) {
    Write-Host "== 執行測試"
    & $py -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "測試失敗，先修好再編譯" }
}

Write-Host "== PyInstaller 編譯"
& $py -m PyInstaller --noconfirm --clean packaging\musehub.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失敗" }
if (-not (Test-Path "dist\MuseHub.exe")) { throw "找不到 dist\MuseHub.exe" }
"{0:N1} MB" -f ((Get-Item dist\MuseHub.exe).Length / 1MB)

Write-Host "== Smoke test：啟動 exe 並呼叫 /healthz"
$smoke = Join-Path $env:TEMP ("musehub-build-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $smoke | Out-Null
$env:HUB_NO_BROWSER = "1"
$env:HUB_DATA_DIR = Join-Path $smoke "data"
$env:HUB_ENV_FILE = Join-Path $smoke ".env"
$outLog = Join-Path $smoke "out.log"
$proc = Start-Process -FilePath ".\dist\MuseHub.exe" -PassThru `
            -RedirectStandardOutput $outLog -RedirectStandardError (Join-Path $smoke "err.log")
$ok = $false
for ($i = 0; $i -lt 120; $i++) {
    Start-Sleep -Seconds 1
    if ($proc.HasExited) { break }
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8080/healthz" -UseBasicParsing -TimeoutSec 3
        if ($resp.StatusCode -eq 200) { $ok = $true; break }
    } catch { }
}
if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force }
if (-not $ok) {
    Get-Content $outLog -ErrorAction SilentlyContinue
    throw "MuseHub.exe 沒有回應 /healthz"
}
Write-Host "== /healthz OK"
Get-Content $outLog | Select-Object -First 20

Write-Host "== 打包 MuseHub-win64.zip"
Remove-Item -Recurse -Force package -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path package | Out-Null
Copy-Item dist\MuseHub.exe package\MuseHub.exe
# ASCII 檔名進 zip，避免解壓後在檔案總管變亂碼（內容仍是繁體中文）
Copy-Item "packaging\使用說明-Windows.txt" "package\README-Windows.txt"
Compress-Archive -Path package\* -DestinationPath MuseHub-win64.zip -Force
Remove-Item -Recurse -Force package
Get-Item MuseHub-win64.zip | Select-Object Name, Length
Write-Host "完成：$root\MuseHub-win64.zip"
