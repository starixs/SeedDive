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

# Pin FireRedVAD streaming weights with exact SHA-256 digests matching src/freefall/audio/speaker_embedding.py.
# ERes2NetV2 speaker verification weights (68.1 MB) are downloaded on demand only when the user enrolls a voiceprint.
$VadSpecs = @(
    @{
        Name = 'firered_vad.onnx'
        Sha256 = 'e91eb229a5f7c91d76976b186d89fa0798141abd473bcc06113a67ccfcf401f6'
        Urls = @(
            'https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker/firered_vad.onnx',
            'https://hf-mirror.com/Mazino0/fire-red-streaming-vad-onnx/resolve/main/firered_vad.onnx',
            'https://huggingface.co/Mazino0/fire-red-streaming-vad-onnx/resolve/main/firered_vad.onnx'
        )
    },
    @{
        Name = 'cmvn.json'
        Sha256 = 'f3dabbc5d611fd2d73edadb0730909b4f03ac93538cff75c6a43c23f4cd771b4'
        Urls = @(
            'https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker/cmvn.json',
            'https://hf-mirror.com/Mazino0/fire-red-streaming-vad-onnx/resolve/main/cmvn.json',
            'https://huggingface.co/Mazino0/fire-red-streaming-vad-onnx/resolve/main/cmvn.json'
        )
    }
)
New-Item -ItemType Directory -Force -Path $SpeakerModels | Out-Null
foreach ($spec in $VadSpecs) {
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
        if (-not $ok) { throw "Failed to fetch verified FireRedVAD asset $($spec.Name)" }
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

# Bundle FireRedVAD into brain/models/firered-vad/ so speaker_embedding.bundled_vad_dirs() discovers it
# automatically and brain hotfixes (boot.py) never lose the pinned ONNX weights.
$vadDest = "$dest/brain/models/firered-vad"
New-Item -ItemType Directory -Force -Path $vadDest | Out-Null
foreach ($name in @('firered_vad.onnx', 'cmvn.json')) {
    Copy-Item -LiteralPath (Join-Path $SpeakerModels $name) -Destination $vadDest
}

# Build-time strict FireRedVAD smoke assertion (mirrors scripts/dmg_brain.py zero-degradation gate).
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.audio.silero import SileroDetector; v = SileroDetector(require_firered=True); assert v.available and v.backend == 'firered', v.reason; assert 0.0 <= v.feed(bytes(640)) <= 1.0"
if ($LASTEXITCODE) { throw 'Bundled FireRedVAD strict smoke check failed' }
& "$dest/brain/python/python.exe" -I -B -X utf8 "$dest/brain/boot.py" -m freefall.cli --version
if ($LASTEXITCODE) { throw 'Could not boot the bundled Python service via boot.py' }
& "$dest/brain/python/python.exe" -I -B -X utf8 -c "from freefall.config import RAIXIS_SEED; from freefall.server import windows_ui; print(RAIXIS_SEED)"
if ($LASTEXITCODE) { throw 'Could not load the Python service' }
Get-FileHash "$dest/StarDiveDesktop.exe", "$dest/bin/stardive-windows.exe"
