<#
.SYNOPSIS
  Compiles the Python engine into a standalone engine.exe with Nuitka.

.DESCRIPTION
  Runs Nuitka on engine/main.py. The build options live in the "# nuitka-project:" lines at the top of
  that file, so this script and a manual `python -m nuitka engine/main.py` produce the same build.
  The result (engine.exe plus its DLLs and package folders) is copied into -Dest, which defaults to
  <repo>/bin. Sutra.exe looks for <its folder>/bin/engine.exe before it falls back to engine/main.py.

.PARAMETER Python
  The Python 3.11/3.12 that has engine/requirements.txt installed. Defaults to .venv\Scripts\python.exe.

.PARAMETER Dest
  Folder that receives engine.exe and its files. Defaults to <repo>\bin.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\build_engine.ps1
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [string]$Dest = "",
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
if (-not $Python) { $Python = Join-Path $Repo ".venv\Scripts\python.exe" }
if (-not $Dest) { $Dest = Join-Path $Repo "bin" }
if (-not (Test-Path $Python)) {
    throw "Python not found at $Python. Create the venv first: py -3.12 -m venv .venv ; .venv\Scripts\pip install -r engine\requirements.txt"
}

if (-not $SkipInstall) {
    Write-Host "Installing Nuitka into the build venv" -ForegroundColor Cyan
    & $Python -m pip install --disable-pip-version-check -q "nuitka>=2.7" ordered-set zstandard
    if ($LASTEXITCODE -ne 0) { throw "pip install nuitka failed" }
}

$Out = Join-Path $Repo "build\nuitka"
New-Item -ItemType Directory -Force -Path $Out | Out-Null

Write-Host "Compiling engine/main.py (this takes 10-30 minutes the first time)" -ForegroundColor Cyan
Push-Location $Repo
try {
    & $Python -m nuitka --output-dir="$Out" --jobs=$env:NUMBER_OF_PROCESSORS --msvc=latest "engine\main.py"
    if ($LASTEXITCODE -ne 0) { throw "Nuitka failed with exit code $LASTEXITCODE" }
} finally {
    Pop-Location
}

$Dist = Join-Path $Out "main.dist"
$Exe = Join-Path $Dist "engine.exe"
if (-not (Test-Path $Exe)) { throw "Nuitka finished but $Exe is missing" }

# Smoke test: the compiled engine must reach its handshake against a throwaway data folder.
Write-Host "Smoke-testing engine.exe" -ForegroundColor Cyan
$SmokeData = Join-Path ([IO.Path]::GetTempPath()) ("sutra-smoke-" + [guid]::NewGuid().ToString("N"))
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $Exe
$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.CreateNoWindow = $true
$psi.EnvironmentVariables["SUTRA_DATA_DIR"] = $SmokeData
$psi.EnvironmentVariables["SUTRA_TOKEN"] = "smoke-test-token"
$proc = [System.Diagnostics.Process]::Start($psi)
$line = $null
$ocr = $null
$readTask = $proc.StandardOutput.ReadLineAsync()
if ($readTask.Wait(60000)) { $line = $readTask.Result }
if ($line -and $line.StartsWith("SUTRA_READY")) {
    # The OCR status call imports PyMuPDF, RapidOCR and ONNX Runtime inside the compiled engine.
    $port = ($line.Substring("SUTRA_READY".Length).Trim() | ConvertFrom-Json).port
    try {
        $ocr = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/ocr/status" -Headers @{ "X-Sutra-Token" = "smoke-test-token" } -TimeoutSec 60
    } catch { $ocr = $null }
}
if (-not $proc.HasExited) { $proc.Kill(); $proc.WaitForExit() }
if (Test-Path $SmokeData) { Remove-Item -Recurse -Force -LiteralPath $SmokeData }
if (-not $line -or -not $line.StartsWith("SUTRA_READY")) {
    $err = $proc.StandardError.ReadToEnd()
    throw "engine.exe did not report SUTRA_READY. First line: '$line'. Stderr tail: $($err.Substring([Math]::Max(0, $err.Length - 800)))"
}
Write-Host "  $line" -ForegroundColor DarkGray
if (-not $ocr -or -not $ocr.backends.rapidocr) {
    throw "engine.exe started, but its OCR check failed. Is rapidocr-onnxruntime installed in the build venv?"
}
Write-Host "  OCR engines: RapidOCR $($ocr.backends.rapidocr), Windows OCR $($ocr.backends.winrt)" -ForegroundColor DarkGray

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
# Replace only what Nuitka produced last time; keep llama, whisper and mingit folders that live beside it.
$Manifest = Join-Path $Dest ".engine-files"
if (Test-Path $Manifest) {
    foreach ($rel in Get-Content $Manifest) {
        if (-not $rel) { continue }
        $target = Join-Path $Dest $rel
        $full = [IO.Path]::GetFullPath($target)
        if ($full.StartsWith([IO.Path]::GetFullPath($Dest)) -and (Test-Path -LiteralPath $full)) {
            Remove-Item -Recurse -Force -LiteralPath $full
        }
    }
}
$items = Get-ChildItem -LiteralPath $Dist -Force
$items | ForEach-Object { Copy-Item -Recurse -Force -LiteralPath $_.FullName -Destination $Dest }
$items | ForEach-Object { $_.Name } | Set-Content -Encoding UTF8 $Manifest

Write-Host "engine.exe is ready in $Dest" -ForegroundColor Green
