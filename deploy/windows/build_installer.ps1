# Stages everything the end-user Inno Setup installer packages
# (docs/ADR_WINDOWS_PORT.md section 2.10): a self-contained embeddable
# Python runtime with this project and its voice/resources extras
# installed into it, tts-serve's own server_pocketTTS.py script plus its
# tts-engine-common source (not pocket-tts/PyTorch themselves -- see
# setup_pocket_python.ps1's header for why those are provisioned on the
# end user's own machine instead, at install time, only when wanted),
# Rhubarb Lip Sync, and the already-built overlay -- nothing here assumes
# git, a system Python, or Qt on the end user's own machine; this script
# runs on the *release engineer's* dev machine, which has all three.
#
# Several third-party downloads (the Python runtime, Piper's default voice
# model, tts-serve, and Rhubarb) are pinned by exact version and verified by
# SHA256 before anything is extracted from them -- bump a $*Version below
# and update its $*Sha256 (the error message on a mismatch gives you the
# new one) to move to a newer release on purpose; this script refuses to
# silently pick up a different file at the same URL.
#
# Prerequisites this script does NOT build for you:
#   - overlay\build_win_release (run build_overlay_release.ps1 first)
#   - .venv (this project's own dev venv, built by deploy\sync_pip.sh --
#     the easiest already-on-this-machine source of a working `pip`
#     without fetching and running get-pip.py, which downloads and directly
#     executes a script sight-unseen; copying pip's own already-installed,
#     already-reviewed files does the same job more plainly)
#
# Usage: powershell -File deploy\windows\build_installer.ps1
#   [-StageDir deploy\windows\stage] [-CacheDir deploy\windows\build_cache]

param(
    [string]$StageDir = (Join-Path $PSScriptRoot "stage"),
    [string]$CacheDir = (Join-Path $PSScriptRoot "build_cache")
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$DevVenv = Join-Path $RepoRoot ".venv"
$OverlayRelease = Join-Path $RepoRoot "overlay\build_win_release"

# --- Pinned versions and their known-good hashes ---------------------------

$PythonVersion = "3.13.17"
$PythonEmbedSha256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
$PythonEmbedUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"

$RhubarbVersion = "1.14.0"
$RhubarbSha256 = "62fa416a8d5e382a3828ee4bef358ce520d0b4cabdeaea75a7ac266d098d1fe3"
$RhubarbUrl = "https://github.com/DanielSWolf/rhubarb-lip-sync/releases/download/v$RhubarbVersion/Rhubarb-Lip-Sync-$RhubarbVersion-Windows.zip"

$TtsServeVersion = "1.6"
$TtsServeSha256 = "854e3510de3bbe9d3e56c87ebb92ce42854a061ece69142ddc8cf04f230e5b5c"
$TtsServeUrl = "https://github.com/scorbo2/tts-serve/archive/refs/tags/$TtsServeVersion.tar.gz"

# Piper's own bundled default voice (section 2.10: Piper is the offline
# fallback once Pocket TTS is unreachable or not installed at all -- it
# needs a voice model on disk to do that, which nothing installed one
# before). en_US-ljspeech-medium, not the more commonly-suggested
# en_US-lessac-medium or -amy-medium or -ryan-medium: lessac's and amy's
# model cards each just point at a third-party dataset page for a license
# instead of stating one, and ryan's dataset is explicitly CC BY-NC-SA 4.0
# (non-commercial) -- ljspeech's model card states "License: public
# domain" for its dataset outright, and the LJ Speech dataset itself (public
# domain LibriVox recordings of public-domain texts) is independently known
# to be public domain; rhasspy/piper-voices as a whole is also tagged MIT.
$PiperVoiceName = "en_US-ljspeech-medium"
$PiperVoiceOnnxSha256 = "6f52a751e2349abe7a76735eb09dc1875298c77ea2342ffd2fef79ff81b87f22"
$PiperVoiceJsonSha256 = "141d612cc0a95ed7efc1ca936b845c2364967f2e9217c5dbfcf69fc4d6c65860"
$PiperVoiceBaseUrl = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ljspeech/medium"

function Get-VerifiedDownload([string]$Url, [string]$Sha256, [string]$Dest) {
    if (Test-Path $Dest) {
        $existing = (Get-FileHash $Dest -Algorithm SHA256).Hash
        if ($existing -ieq $Sha256) {
            Write-Output "-- using cached $(Split-Path $Dest -Leaf)"
            return
        }
    }
    Write-Output "-- downloading $Url"
    Invoke-WebRequest -Uri $Url -OutFile $Dest
    $actual = (Get-FileHash $Dest -Algorithm SHA256).Hash
    if ($actual -ine $Sha256) {
        Remove-Item $Dest -Force
        throw "hash mismatch for $Url`: expected $Sha256, got $actual -- a newer release moved, or this is not the file this script expects. Update the pin only if you meant to pick up that change."
    }
}

if (-not (Test-Path $DevVenv)) { throw "$DevVenv not found -- run deploy\sync_pip.sh first" }
if (-not (Test-Path (Join-Path $OverlayRelease "deskmate_overlay.exe"))) {
    throw "$OverlayRelease\deskmate_overlay.exe not found -- run deploy\windows\build_overlay_release.ps1 first"
}

New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null
if (Test-Path $StageDir) { Remove-Item -Recurse -Force $StageDir }
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

# --- 1. Embeddable Python runtime -------------------------------------------

Write-Output "=========================================================="
Write-Output " 1. Python runtime"
Write-Output "=========================================================="

$PythonZip = Join-Path $CacheDir "python-$PythonVersion-embed-amd64.zip"
Get-VerifiedDownload $PythonEmbedUrl $PythonEmbedSha256 $PythonZip
$PythonDir = Join-Path $StageDir "python"
Expand-Archive -Path $PythonZip -DestinationPath $PythonDir -Force

# Embeddable distributions ship with `import site` commented out in their
# ._pth file -- site-packages (and so pip, and everything pip installs)
# does not exist until this is turned on.
$PthFile = Join-Path $PythonDir "python313._pth"
(Get-Content $PthFile) -replace '^#import site$', 'import site' | Set-Content $PthFile

# No ensurepip/venv module in an embeddable distribution, and this script
# deliberately does not fetch-and-run get-pip.py (see this file's own
# header) -- copying pip's own package files from the dev venv is the same
# end state (a working `python.exe -m pip`) without executing a script
# sight-unseen.
$SitePackages = Join-Path $PythonDir "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $SitePackages | Out-Null
$PipDirs = Get-ChildItem (Join-Path $DevVenv "Lib\site-packages") -Directory | Where-Object { $_.Name -match '^pip($|-)' }
if (-not $PipDirs) { throw "no pip/pip-*.dist-info found under $DevVenv\Lib\site-packages" }
foreach ($d in $PipDirs) { Copy-Item $d.FullName (Join-Path $SitePackages $d.Name) -Recurse -Force }

$PythonExe = Join-Path $PythonDir "python.exe"
& $PythonExe -m pip --version
if ($LASTEXITCODE -ne 0) { throw "pip is not working in the staged runtime" }

Write-Output "-- installing setuptools/wheel (needed to build deskmate-brain's own wheel)"
& $PythonExe -m pip install --no-warn-script-location setuptools wheel
if ($LASTEXITCODE -ne 0) { throw "pip install setuptools/wheel failed" }

Write-Output "-- installing deskmate-brain (.[voice,resources]) from $RepoRoot"
& $PythonExe -m pip install --no-warn-script-location "$RepoRoot[voice,resources]"
if ($LASTEXITCODE -ne 0) { throw "pip install deskmate-brain failed" }

# brain/appearance/blender_gen.py and friends resolve Path(__file__).parents[2]
# / "blender" (a sibling two levels above brain/appearance/*.py) to find the
# Blender generator scripts -- true in a git checkout, where blender/ sits
# next to brain/; here brain/ is installed under Lib/site-packages, so
# blender/ has to be copied to sit next to it there instead, to make the
# exact same relative path resolve. status_page/ isn't declared as an
# installable package at all (pyproject.toml only packages brain*) but has
# no such cross-directory assumption of its own -- it just needs to be
# importable, so the same site-packages copy works for it too.
Copy-Item (Join-Path $RepoRoot "blender") (Join-Path $SitePackages "blender") -Recurse -Force
Copy-Item (Join-Path $RepoRoot "status_page") (Join-Path $SitePackages "status_page") -Recurse -Force

# --- 2. Piper's bundled default voice ---------------------------------------

Write-Output "=========================================================="
Write-Output " 2. Piper default voice ($PiperVoiceName)"
Write-Output "=========================================================="

$PiperOnnx = Join-Path $CacheDir "$PiperVoiceName.onnx"
$PiperJson = Join-Path $CacheDir "$PiperVoiceName.onnx.json"
Get-VerifiedDownload "$PiperVoiceBaseUrl/$PiperVoiceName.onnx" $PiperVoiceOnnxSha256 $PiperOnnx
Get-VerifiedDownload "$PiperVoiceBaseUrl/$PiperVoiceName.onnx.json" $PiperVoiceJsonSha256 $PiperJson

# Staged under its own directory, not straight into $StageDir, so
# setup_deskmate.ps1 can copy the two files as a pair by directory listing
# without naming them -- and named "default.*" here already (not the
# voice's own name) so that copy is a plain file copy, matching
# installer_config_template.toml's voice_model_path/voice_config_path
# ("default.onnx"/"default.onnx.json"), which do not vary with whichever
# upstream voice this script happens to pin.
$VoiceSeedDir = Join-Path $StageDir "voices_seed"
New-Item -ItemType Directory -Force -Path $VoiceSeedDir | Out-Null
Copy-Item $PiperOnnx (Join-Path $VoiceSeedDir "default.onnx") -Force
Copy-Item $PiperJson (Join-Path $VoiceSeedDir "default.onnx.json") -Force

# --- 3. Pocket TTS (the bundled default voice -- docs/ADR_WINDOWS_PORT.md 2.10) --
#
# Only server_pocketTTS.py and tts-engine-common's source are staged here;
# pocket-tts/PyTorch themselves are NOT installed into the embeddable
# runtime -- setup_pocket_python.ps1 installs those live, at install time,
# into a dedicated venv on the end user's own machine, only when Pocket
# TTS is actually wanted (see that script's header for why).

Write-Output "=========================================================="
Write-Output " 3. Pocket TTS (tts-serve's server script + tts-engine-common source)"
Write-Output "=========================================================="

$TtsServeTarball = Join-Path $CacheDir "tts-serve-$TtsServeVersion.tar.gz"
Get-VerifiedDownload $TtsServeUrl $TtsServeSha256 $TtsServeTarball
$TtsServeExtract = Join-Path $CacheDir "tts-serve-$TtsServeVersion"
if (Test-Path $TtsServeExtract) { Remove-Item -Recurse -Force $TtsServeExtract }
& "$env:WINDIR\System32\tar.exe" -xzf $TtsServeTarball -C $CacheDir
if ($LASTEXITCODE -ne 0) { throw "extracting $TtsServeTarball failed" }

# Not pip-installed into the embeddable runtime: PyTorch and the rest of
# pocket-tts's dependency tree (~1.3GB) used to be baked into every
# install's own bundled Python here, even for someone who declines Pocket
# TTS entirely in the wizard. deploy\windows\setup_pocket_python.ps1 now
# installs this live, at install time, into a dedicated venv -- only when
# Pocket TTS is actually wanted -- so this just stages tts-engine-common's
# own source directory (a few hundred KB) for that script to pip-install
# from, instead of installing it here itself.
$PocketDir = Join-Path $StageDir "tools\pocket_tts"
New-Item -ItemType Directory -Force -Path $PocketDir | Out-Null
Copy-Item (Join-Path $TtsServeExtract "impl\server_pocketTTS.py") $PocketDir -Force
Copy-Item (Join-Path $TtsServeExtract "tts-engine-common") (Join-Path $PocketDir "tts-engine-common-src") -Recurse -Force
Copy-Item (Join-Path $TtsServeExtract "LICENSE") (Join-Path $PocketDir "LICENSE-tts-serve.txt") -Force

# --- 4. Rhubarb Lip Sync ----------------------------------------------------

Write-Output "=========================================================="
Write-Output " 4. Rhubarb Lip Sync"
Write-Output "=========================================================="

$RhubarbZip = Join-Path $CacheDir "Rhubarb-Lip-Sync-$RhubarbVersion-Windows.zip"
Get-VerifiedDownload $RhubarbUrl $RhubarbSha256 $RhubarbZip
$RhubarbExtract = Join-Path $CacheDir "rhubarb-$RhubarbVersion"
if (Test-Path $RhubarbExtract) { Remove-Item -Recurse -Force $RhubarbExtract }
Expand-Archive -Path $RhubarbZip -DestinationPath $RhubarbExtract -Force
$RhubarbInner = Get-ChildItem $RhubarbExtract -Directory | Select-Object -First 1
$RhubarbDir = Join-Path $StageDir "tools\rhubarb"
New-Item -ItemType Directory -Force -Path $RhubarbDir | Out-Null
Copy-Item (Join-Path $RhubarbInner.FullName "rhubarb.exe") $RhubarbDir -Force
Copy-Item (Join-Path $RhubarbInner.FullName "res") (Join-Path $RhubarbDir "res") -Recurse -Force
Copy-Item (Join-Path $RhubarbInner.FullName "LICENSE.md") (Join-Path $RhubarbDir "LICENSE-rhubarb.md") -Force

# --- 5. Overlay (already built by build_overlay_release.ps1) ---------------

Write-Output "=========================================================="
Write-Output " 5. Overlay"
Write-Output "=========================================================="

$OverlayDir = Join-Path $StageDir "overlay"
New-Item -ItemType Directory -Force -Path $OverlayDir | Out-Null
Copy-Item (Join-Path $OverlayRelease "*") $OverlayDir -Recurse -Force -Exclude @("*.pdb")

# --- 6. Setup script, config template, licences -----------------------------

Write-Output "=========================================================="
Write-Output " 6. Setup script and config"
Write-Output "=========================================================="

Copy-Item (Join-Path $PSScriptRoot "setup_deskmate.ps1") $StageDir -Force
Copy-Item (Join-Path $PSScriptRoot "setup_pocket_python.ps1") $StageDir -Force
Copy-Item (Join-Path $PSScriptRoot "hotkey_probe.ps1") $StageDir -Force
Copy-Item (Join-Path $PSScriptRoot "run_hidden.ps1") $StageDir -Force
Copy-Item (Join-Path $PSScriptRoot "llm_setup_probe.ps1") $StageDir -Force
Copy-Item (Join-Path $PSScriptRoot "backup_state.ps1") $StageDir -Force
Copy-Item (Join-Path $PSScriptRoot "installer_config_template.toml") $StageDir -Force
Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $StageDir "LICENSE-deskmate.txt") -Force -ErrorAction SilentlyContinue
Copy-Item (Join-Path $PSScriptRoot "THIRD_PARTY_NOTICES.txt") $StageDir -Force

# --- 7. Installer version -----------------------------------------------
#
# deskmate.iss reads MyAppVersion from here instead of carrying its own
# copy, so a release that bumps pyproject.toml's version (.github/workflows/
# version-bump.yml) is what the installer picks up too -- nothing separate
# needs to touch the .iss file.

Write-Output "=========================================================="
Write-Output " 7. Installer version"
Write-Output "=========================================================="

$PyProject = Join-Path $RepoRoot "pyproject.toml"
$VersionMatch = Select-String -Path $PyProject -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1
if (-not $VersionMatch) { throw "no version = `"...`" line found in $PyProject" }
$AppVersion = $VersionMatch.Matches[0].Groups[1].Value
Write-Output "-- MyAppVersion = $AppVersion"
Set-Content -Path (Join-Path $StageDir "version.iss") -Value "#define MyAppVersion `"$AppVersion`"" -NoNewline

Write-Output "=========================================================="
Write-Output " $StageDir is ready. Next: compile deploy\windows\deskmate.iss"
Write-Output "=========================================================="
