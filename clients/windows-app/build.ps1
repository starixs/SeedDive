# Assemble a local portable desktop only. Never alter the source runtime or an existing package.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Brain,
    [Parameter(Mandatory)][string]$Output,
    [string]$CoreCargoHome,
    [string]$SpeakerModels = (Join-Path $PSScriptRoot '..\..\.scratch\voice-tests'),
    [string]$BuildRoot = (Join-Path $PSScriptRoot '..\..\.scratch\tauri-007')
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path "$PSScriptRoot/../..").Path
$brainDir = (Resolve-Path -LiteralPath $Brain).Path
if (!(Test-Path -LiteralPath "$brainDir/python/python.exe")) {throw "Expected the bundled Windows brain folder"}
if (Test-Path -LiteralPath $Output) {throw "Choose a fresh output directory"}
$root = [IO.Path]::GetFullPath($BuildRoot, (Get-Location).Path)
$env:CARGO_PROFILE_DEV_DEBUG = '0'
function Build-DesktopComponent([string]$Manifest, [string]$Target, [string[]]$Options) {
    $env:CARGO_TARGET_DIR = Join-Path $root $Target
    cargo build --manifest-path $Manifest --locked @Options
    if ($LASTEXITCODE) {throw "Build failed for $Target"}
}
$original = $env:CARGO_HOME
try {
    if ($CoreCargoHome) { $env:CARGO_HOME = (Resolve-Path -LiteralPath $CoreCargoHome).Path }
    Build-DesktopComponent "$repo/clients/Cargo.toml" 'core' @('-p','freefall-windows','--bin','stardive-windows')
} finally { $env:CARGO_HOME = $original }
Build-DesktopComponent "$PSScriptRoot/src-tauri/Cargo.toml" 'target' @()
$dest = (New-Item -ItemType Directory -Path $Output).FullName
New-Item -ItemType Directory -Path "$dest/bin" | Out-Null
Copy-Item -LiteralPath "$root/core/debug/stardive-windows.exe" -Destination "$dest/bin/"
Copy-Item -LiteralPath "$root/target/debug/StarDiveDesktop.exe" -Destination $dest
Copy-Item -LiteralPath "$PSScriptRoot/bridge.py","$PSScriptRoot/native.py","$repo/windows-ui/desktop.toml","$repo/LICENSE","$repo/NOTICE.md" -Destination $dest
New-Item -ItemType Directory -Path "$dest/LICENSES" | Out-Null
Copy-Item -LiteralPath "$repo/LICENSES/Freefall-MIT.txt" -Destination "$dest/LICENSES/"
# Only the embedded interpreter, dependencies and bundled speech files are reused.
# Always source freefall itself from this checkout.
robocopy $brainDir "$dest/brain" /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /XD __pycache__ "$brainDir/python/Lib/site-packages/freefall" /XF *.pyc VisionSample0.exe VisionSample1.exe
if ($LASTEXITCODE -ge 8) {throw 'Runtime copy failed'}
robocopy "$repo/src/freefall" "$dest/brain/python/Lib/site-packages/freefall" /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /XD __pycache__ /XF *.pyc
if ($LASTEXITCODE -ge 8) {throw 'Python source copy failed'}
$assets = "$dest/brain/python/Lib/site-packages/freefall/audio/speaker_models"
New-Item -ItemType Directory -Force -Path $assets | Out-Null
foreach ($name in @("3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx", "silero_vad.onnx")) {
    Copy-Item -LiteralPath (Join-Path $SpeakerModels $name) -Destination $assets
}
Copy-Item -LiteralPath (Join-Path $SpeakerModels 'SILERO-LICENSE.txt') -Destination "$dest/LICENSES/"
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.audio.windows_speaker import Speaker, detector; Speaker(); detector()"
if ($LASTEXITCODE) {throw 'Could not load speaker models'}
# Only the small VAD is bundled. The two optional speaker models are fetched on user request.
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.audio.windows_frontend import model, BUNDLED; model(BUNDLED, 'silero_vad.onnx', download=True)"
if ($LASTEXITCODE) {throw 'Voice activity detector installation failed'}
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.config import RAIXIS_SEED; from freefall.server import windows_ui; print(RAIXIS_SEED)"
if ($LASTEXITCODE) {throw 'Could not load the Python service'}
Get-FileHash "$dest/StarDiveDesktop.exe","$dest/bin/stardive-windows.exe"
