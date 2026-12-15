<#
.SYNOPSIS
  Builds Sutra.exe and engine.exe and packs a portable folder and .zip.

.DESCRIPTION
  1. npm run tauri build      -> src-tauri\target\release\Sutra.exe (the UI is embedded in it)
  2. scripts\build_engine.ps1 -> bin\engine.exe and its files (Nuitka standalone)
  3. Optional -BundleTools: downloads the latest llama.cpp (CPU or Vulkan), whisper.cpp and MinGit
     release zips from GitHub into bin\llama, bin\whisper and bin\mingit, so the setup wizard
     finds them without downloading anything.
  4. Copies the browser extension and the guides, then zips the folder.

  Models are never bundled: the .gguf files are downloaded by the setup wizard into
  %LOCALAPPDATA%\Sutra\models, or you drop them there yourself.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\package_portable.ps1
  powershell -ExecutionPolicy Bypass -File scripts\package_portable.ps1 -BundleTools -LlamaVariant vulkan
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [string]$OutDir = "",
    [switch]$BundleTools,
    [ValidateSet("cpu", "vulkan")][string]$LlamaVariant = "cpu",
    [switch]$SkipTauri,
    [switch]$SkipEngine
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Repo = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $Repo "dist" }
$Version = (Get-Content (Join-Path $Repo "src-tauri\tauri.conf.json") -Raw | ConvertFrom-Json).version
$Stage = Join-Path $OutDir "Sutra"
$Zip = Join-Path $OutDir "Sutra-$Version-win-x64-portable.zip"

function Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }

if (-not $SkipTauri) {
    Step "Building Sutra.exe (npm run tauri build)"
    Push-Location $Repo
    try {
        npm run tauri build
        if ($LASTEXITCODE -ne 0) { throw "tauri build failed" }
    } finally { Pop-Location }
}
$SutraExe = Join-Path $Repo "src-tauri\target\release\Sutra.exe"
if (-not (Test-Path $SutraExe)) { throw "Missing $SutraExe. Run without -SkipTauri." }

if (-not $SkipEngine) {
    Step "Compiling engine.exe with Nuitka"
    $engineArgs = @{ Dest = (Join-Path $Repo "bin") }
    if ($Python) { $engineArgs.Python = $Python }
    & (Join-Path $PSScriptRoot "build_engine.ps1") @engineArgs
}
if (-not (Test-Path (Join-Path $Repo "bin\engine.exe"))) { throw "Missing bin\engine.exe. Run without -SkipEngine." }

Step "Staging $Stage"
if (Test-Path $Stage) { Remove-Item -Recurse -Force -LiteralPath $Stage }
New-Item -ItemType Directory -Force -Path (Join-Path $Stage "bin") | Out-Null
Copy-Item $SutraExe $Stage
# The Aurora HUD's chimes are Tauri resources; a portable Sutra.exe looks for them next to itself.
Copy-Item -Recurse -Force (Join-Path $Repo "src-tauri\sounds") (Join-Path $Stage "sounds")
Get-ChildItem -LiteralPath (Join-Path $Repo "bin") -Force |
    Where-Object { $_.Name -notin @("llama", "whisper", "mingit") } |
    ForEach-Object { Copy-Item -Recurse -Force -LiteralPath $_.FullName -Destination (Join-Path $Stage "bin") }

if ($BundleTools) {
    $headers = @{ "User-Agent" = "sutra-packager"; "Accept" = "application/vnd.github+json" }
    function Get-LatestAsset($repo, $pattern) {
        $rel = Invoke-RestMethod -Headers $headers -Uri "https://api.github.com/repos/$repo/releases/latest"
        $asset = $rel.assets | Where-Object { $_.name -match $pattern } | Select-Object -First 1
        if (-not $asset) { throw "No asset matching $pattern in the latest $repo release" }
        return $asset
    }
    function Install-Tool($name, $repo, $pattern) {
        $asset = Get-LatestAsset $repo $pattern
        Step "Bundling $name ($($asset.name))"
        $cache = Join-Path $Repo "build\downloads"
        New-Item -ItemType Directory -Force -Path $cache | Out-Null
        $file = Join-Path $cache $asset.name
        if (-not (Test-Path $file)) { Invoke-WebRequest -Headers $headers -Uri $asset.browser_download_url -OutFile $file }
        $target = Join-Path $Stage "bin\$name"
        Expand-Archive -Force -LiteralPath $file -DestinationPath $target
    }
    Install-Tool "llama" "ggml-org/llama.cpp" "^llama-b\d+-bin-win-$LlamaVariant-x64\.zip$"
    Install-Tool "whisper" "ggml-org/whisper.cpp" "^whisper-bin-x64\.zip$"
    Install-Tool "mingit" "git-for-windows/git" "^MinGit-[\d.]+(\.windows\.\d+)?-64-bit\.zip$"
}

Step "Adding the browser extension and guides"
Copy-Item -Recurse -Force (Join-Path $Repo "browser-extension") (Join-Path $Stage "browser-extension")
foreach ($doc in @("README.md", "BUILD_WINDOWS.md", "LICENSE")) {
    $p = Join-Path $Repo $doc
    if (Test-Path $p) { Copy-Item $p $Stage }
}
@"
Sutra $Version (portable)

Run Sutra.exe. Your data lives in %LOCALAPPDATA%\Sutra (database, models, quarantine, macros).
Set SUTRA_DATA_DIR before launching to keep it somewhere else, such as a USB drive.
The first launch opens the setup wizard, which downloads Qwen3-4B and anything else that is missing.
"@ | Set-Content -Encoding UTF8 (Join-Path $Stage "READ ME FIRST.txt")

Step "Zipping $Zip"
if (Test-Path $Zip) { Remove-Item -Force -LiteralPath $Zip }
Compress-Archive -Path $Stage -DestinationPath $Zip -CompressionLevel Optimal
$size = [Math]::Round((Get-Item $Zip).Length / 1MB, 1)
Write-Host "Done: $Zip ($size MB)" -ForegroundColor Green
