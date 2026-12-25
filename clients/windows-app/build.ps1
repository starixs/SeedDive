# Assemble the reproducible Windows Tauri desktop bundle (release + static CRT by default).
# Never alters the source runtime or an existing output directory.
[CmdletBinding()]
param(
    [string]$Brain = '',
    [Parameter(Mandatory)][string]$Output,
    [ValidateSet('release', 'debug')][string]$Profile = 'release',
    [string]$HostPython = 'python',
    [string]$Version = '',
    [string]$CoreCargoHome = '',
    [string]$SpeakerModels = (Join-Path $PSScriptRoot '..\..\.scratch\voice-tests'),
    [string]$BuildRoot = (Join-Path $PSScriptRoot '..\..\.scratch\tauri-build'),
    [string]$CacheDir = ''
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repo = (Resolve-Path "$PSScriptRoot/../..").Path
if (Test-Path -LiteralPath $Output) { throw "Choose a fresh output directory: $Output" }

if (-not $Version) {
    $Version = (& $HostPython -I -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path(r'$repo/pyproject.toml').read_text(encoding='utf-8'))['project']['version'])").Trim()
    if ($LASTEXITCODE -ne 0 -or -not $Version) { throw "Could not read version from pyproject.toml" }
}

if ($CacheDir -and -not $PSBoundParameters.ContainsKey('SpeakerModels')) {
    $SpeakerModels = Join-Path $CacheDir 'speaker-models'
}

if (-not $Brain) {
    $defaultBrain = Join-Path $repo 'clients\windows\packaging\out\stage\brain'
    if (-not (Test-Path -LiteralPath (Join-Path $defaultBrain 'python\python.exe'))) {
        Write-Host "Building fresh pinned Windows brain ($Version) via build-msi.ps1 -SkipMsi"
        $msiArgs = @{ HostPython = $HostPython; Version = $Version; SkipMsi = $true }
        if ($CacheDir) { $msiArgs['CacheDir'] = $CacheDir }
        & (Join-Path $repo 'clients\windows\packaging\build-msi.ps1') @msiArgs
        if ($LASTEXITCODE -ne 0) { throw "Failed to stage pinned Windows brain" }
    }
    $Brain = $defaultBrain
}
$brainDir = (Resolve-Path -LiteralPath $Brain).Path
if (!(Test-Path -LiteralPath "$brainDir/python/python.exe")) { throw "Expected the bundled Windows brain folder at $brainDir" }

# Pin speaker models with exact SHA-256 digests matching src/freefall/audio/windows_speaker.py.
# Auto-downloads into $SpeakerModels when missing so clean CI runners and dev machines match identically.
$SpeakerSpecs = @(
    @{
        Name = '3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx'
        Sha256 = 'e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25'
        Urls = @(
            'https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx',
            'https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx'
        )
    },
    @{
        Name = 'silero_vad.onnx'
        Sha256 = '2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f'
        Urls = @(
            'https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker/silero_vad.onnx',
            'https://raw.githubusercontent.com/snakers4/silero-vad/v5.1.2/src/silero_vad/data/silero_vad.onnx'
        )
    }
)
New-Item -ItemType Directory -Force -Path $SpeakerModels | Out-Null
foreach ($spec in $SpeakerSpecs) {
    $file = Join-Path $SpeakerModels $spec.Name
    $ok = $false
    if (Test-Path -LiteralPath $file) {
        $got = (Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLowerInvariant()
        if ($got -eq $spec.Sha256) { $ok = $true }
        else { Remove-Item -LiteralPath $file -Force }
    }
    if (-not $ok) {
        $tmp = "$file.part"
        foreach ($url in $spec.Urls) {
            try {
                Write-Host "Downloading $($spec.Name) from $url"
                Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing -TimeoutSec 120
                $got = (Get-FileHash -Algorithm SHA256 -LiteralPath $tmp).Hash.ToLowerInvariant()
                if ($got -eq $spec.Sha256) {
                    Move-Item -LiteralPath $tmp -Destination $file -Force
                    $ok = $true
                    break
                }
                Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
            } catch {
                Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
            }
        }
        if (-not $ok) { throw "Failed to fetch verified speaker model $($spec.Name)" }
    }
}
$sileroLicense = Join-Path $SpeakerModels 'SILERO-LICENSE.txt'
if (-not (Test-Path -LiteralPath $sileroLicense)) {
    foreach ($url in @(
        'https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker/SILERO-LICENSE.txt',
        'https://raw.githubusercontent.com/snakers4/silero-vad/v5.1.2/LICENSE'
    )) {
        try {
            Invoke-WebRequest -Uri $url -OutFile $sileroLicense -UseBasicParsing -TimeoutSec 30
            if ((Get-Item -LiteralPath $sileroLicense).Length -gt 50) { break }
        } catch {
            Remove-Item -LiteralPath $sileroLicense -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path -LiteralPath $sileroLicense)) {
        Set-Content -LiteralPath $sileroLicense -Encoding utf8 -Value "MIT License - Silero VAD (https://github.com/snakers4/silero-vad/blob/v5.1.2/LICENSE)"
    }
}

$root = [IO.Path]::GetFullPath([IO.Path]::Combine((Get-Location).Path, $BuildRoot))
$profileFlags = @(if ($Profile -eq 'release') { '--release' })
$subDir = if ($Profile -eq 'release') { 'release' } else { 'debug' }

function Build-DesktopComponent([string]$Manifest, [string]$Target, [string[]]$Options) {
    $cargoHome = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { Join-Path $HOME '.cargo' }
    $prevFlags = $env:RUSTFLAGS
    $prevTarget = $env:CARGO_TARGET_DIR
    try {
        # Static CRT (+crt-static) ensures clean Windows machines without VC++ Redistributable launch cleanly.
        $env:RUSTFLAGS = "-C target-feature=+crt-static --remap-path-prefix=$repo=freefall --remap-path-prefix=$cargoHome=cargo"
        $env:CARGO_TARGET_DIR = Join-Path $root $Target
        if ($Profile -eq 'debug') { $env:CARGO_PROFILE_DEV_DEBUG = '0' }
        cargo build --manifest-path $Manifest --locked @profileFlags @Options
        if ($LASTEXITCODE) { throw "Build failed for $Target" }
    } finally {
        $env:RUSTFLAGS = $prevFlags
        $env:CARGO_TARGET_DIR = $prevTarget
    }
}

$original = $env:CARGO_HOME
try {
    if ($CoreCargoHome) { $env:CARGO_HOME = (Resolve-Path -LiteralPath $CoreCargoHome).Path }
    Build-DesktopComponent "$repo/clients/Cargo.toml" 'core' @('-p', 'freefall-windows', '--bin', 'stardive-windows')
} finally {
    $env:CARGO_HOME = $original
}
Build-DesktopComponent "$PSScriptRoot/src-tauri/Cargo.toml" 'target' @()

$dest = (New-Item -ItemType Directory -Path $Output).FullName
New-Item -ItemType Directory -Path "$dest/bin" | Out-Null
Copy-Item -LiteralPath "$root/core/$subDir/stardive-windows.exe" -Destination "$dest/bin/"
Copy-Item -LiteralPath "$root/target/$subDir/StarDiveDesktop.exe" -Destination $dest

# Verify neither Rust binary imports VC++ runtime DLLs (VCRUNTIME140.dll / MSVCP140.dll) missing on clean Windows.
foreach ($exe in @("$dest/bin/stardive-windows.exe", "$dest/StarDiveDesktop.exe")) {
    & $HostPython -I (Join-Path $repo 'scripts\ci\check_msi.py') imports $exe
    if ($LASTEXITCODE -ne 0) { throw "Binary $exe depends on an external Visual C++ runtime DLL" }
}

Copy-Item -LiteralPath "$PSScriptRoot/bridge.py", "$PSScriptRoot/native.py", "$repo/windows-ui/desktop.toml", "$repo/LICENSE", "$repo/NOTICE.md" -Destination $dest
New-Item -ItemType Directory -Path "$dest/LICENSES" | Out-Null
Copy-Item -LiteralPath "$repo/LICENSES/Freefall-MIT.txt" -Destination "$dest/LICENSES/"

# Reuse embedded interpreter, verified dependencies, boot.py, manifest.json and SenseVoice model.
# Always source freefall itself from this checkout so no stale code can leak in.
robocopy $brainDir "$dest/brain" /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /XD __pycache__ "$brainDir/python/Lib/site-packages/freefall" /XF *.pyc build-edition.txt VisionSample0.exe VisionSample1.exe
if ($LASTEXITCODE -ge 8) { throw 'Runtime copy failed' }
robocopy "$repo/src/freefall" "$dest/brain/python/Lib/site-packages/freefall" /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /XD __pycache__ /XF *.pyc
if ($LASTEXITCODE -ge 8) { throw 'Python source copy failed' }
& "$dest/brain/python/python.exe" -I -B "$repo/scripts/stage_edition.py" "$dest/brain/python/Lib/site-packages/freefall"
if ($LASTEXITCODE) { throw 'Could not stage the desktop build edition' }

& "$dest/brain/python/python.exe" -I -B "$repo/scripts/windows_pillow.py"
if ($LASTEXITCODE) { throw "Windows Pillow check failed" }

$bootSrc = Join-Path $repo 'scripts\brain_boot.py'
if (Test-Path -LiteralPath $bootSrc) {
    Copy-Item -LiteralPath $bootSrc -Destination "$dest/brain/boot.py" -Force
}
$lockHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $repo 'scripts\brain-lock-windows.txt')).Hash.ToLowerInvariant()
$manifestObj = @{
    python = 'python/python.exe'
    deps_sha256 = $lockHash
    freefall = @{ version = $Version }
} | ConvertTo-Json -Depth 4
[IO.File]::WriteAllText("$dest/brain/manifest.json", ($manifestObj + "`n"), [Text.UTF8Encoding]::new($false))

$assets = "$dest/brain/python/Lib/site-packages/freefall/audio/speaker_models"
New-Item -ItemType Directory -Force -Path $assets | Out-Null
foreach ($name in @('3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx', 'silero_vad.onnx')) {
    Copy-Item -LiteralPath (Join-Path $SpeakerModels $name) -Destination $assets
}
Copy-Item -LiteralPath $sileroLicense -Destination "$dest/LICENSES/"

& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.audio.windows_speaker import Speaker, detector; Speaker(); detector()"
if ($LASTEXITCODE) { throw 'Could not load speaker models' }
# The independent dictation/Seed filter only bundles its VAD. Enrollment models are opt-in.
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.audio.windows_frontend import model, BUNDLED; model(BUNDLED, 'silero_vad.onnx', download=True)"
if ($LASTEXITCODE) { throw 'Voice activity detector installation failed' }
& "$dest/brain/python/python.exe" -I -B -X utf8 "$dest/brain/boot.py" -m freefall.cli --version
if ($LASTEXITCODE) { throw 'Could not boot the bundled Python service via boot.py' }
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.config import RAIXIS_SEED; from freefall.server import windows_ui; print(RAIXIS_SEED)"
if ($LASTEXITCODE) { throw 'Could not load the Python service' }
Get-FileHash "$dest/StarDiveDesktop.exe", "$dest/bin/stardive-windows.exe"
