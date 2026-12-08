#requires -Version 5.1
$ErrorActionPreference = "Stop"

try {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = $utf8NoBom
    $OutputEncoding = $utf8NoBom
} catch {}

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RootDir

function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $candidates = @(
        "$env:USERPROFILE\.local\bin\uv.exe",
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links\uv.exe",
        "$env:LOCALAPPDATA\Programs\uv\uv.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    $wingetFound = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Filter "uv.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($wingetFound) { return $wingetFound.FullName }
    return $null
}

Write-Host "[1/4] Checking uv package manager..." -ForegroundColor Cyan
$uv = Find-Uv
if (-not $uv) {
    Write-Host "      uv not found. Installing uv automatically..." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id astral-sh.uv -e --source winget --accept-package-agreements --accept-source-agreements | Out-Host
    }
    $uv = Find-Uv
    if (-not $uv) {
        Write-Host "      Falling back to official Astral installer..." -ForegroundColor Yellow
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
        $uv = Find-Uv
    }
    if (-not $uv) {
        throw "Failed to install uv automatically. Please install uv from https://docs.astral.sh/uv/ and re-run install.bat."
    }
}
Write-Host "      Using uv: $uv" -ForegroundColor Green

Write-Host "[2/4] Setting up isolated Python 3.12 virtual environment..." -ForegroundColor Cyan
& $uv sync --python 3.12
if ($LASTEXITCODE -ne 0) {
    throw "uv sync failed (exit code $LASTEXITCODE)."
}

Write-Host "[3/4] Checking / downloading offline SenseVoice-Small (INT8) model (~228 MB)..." -ForegroundColor Cyan
$pythonExe = Join-Path $RootDir ".venv\Scripts\python.exe"
$pythonwExe = Join-Path $RootDir ".venv\Scripts\pythonw.exe"
& $pythonExe (Join-Path $RootDir "download_model.py")
if ($LASTEXITCODE -ne 0) {
    throw "Model download failed (exit code $LASTEXITCODE)."
}

Write-Host "[4/4] Creating desktop and Start Menu shortcuts..." -ForegroundColor Cyan
$wsh = New-Object -ComObject WScript.Shell
$entryPyw = Join-Path $RootDir "run_app.pyw"
$icoPath = Join-Path $RootDir "assets\mic.ico"

$shortcutPaths = @(
    (Join-Path $RootDir "本地语音输入.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "本地语音输入.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\本地语音输入.lnk")
)

foreach ($lnkPath in $shortcutPaths) {
    try {
        $parent = Split-Path -Parent $lnkPath
        if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
        $sc = $wsh.CreateShortcut($lnkPath)
        $sc.TargetPath = $pythonwExe
        $sc.Arguments = "`"$entryPyw`""
        $sc.WorkingDirectory = $RootDir
        if (Test-Path $icoPath) { $sc.IconLocation = "$icoPath,0" }
        $sc.Description = "Local Offline Voice Input (SenseVoice-Small)"
        $sc.Save()
        Write-Host "      Created: $lnkPath" -ForegroundColor Green
    } catch {
        Write-Warning "Could not create shortcut $lnkPath : $_"
    }
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  Installation Complete!" -ForegroundColor Green
Write-Host "  Double-click '本地语音输入' on your Desktop to launch." -ForegroundColor Green
Write-Host "  Press Right Alt to start recording, press again to input." -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green
