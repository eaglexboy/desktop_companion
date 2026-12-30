# One-time (and safely re-runnable) setup: checks for required binaries,
# seeds config.toml and the appearance catalogs, and registers the
# Scheduled Tasks that start the companion (docs/ADR_WINDOWS_PORT.md §2.8:
# Task Scheduler at log-on, not a Windows service, because the overlay and
# the presence source both need the user's own desktop session).
#
# This is deploy/install.sh's counterpart. Read that file's header too --
# the policy is identical; only the tools differ. Does NOT build the
# Python venv (deploy/sync_pip.sh's job). It does build the overlay
# (cmake --build overlay/build_win), fetching Qt/MinGW/Ninja and Rhubarb
# Lip Sync first if neither is already on this machine -- each with its
# own y/N prompt; see overlay_toolchain_probe.ps1's own header for why
# those two downloads are "always latest" rather than pinned like
# everything else this project downloads.
#
# Usage: powershell -File deploy\windows\install.ps1

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ConfigDir = Join-Path $env:LOCALAPPDATA "deskmate"
$ConfigFile = $env:DESKMATE_CONFIG_FILE
if (-not $ConfigFile) { $ConfigFile = Join-Path $ConfigDir "config.toml" }
# Read before section 2 can create it -- setup_deskmate.ps1's own
# $IsFreshInstall, same purpose: gates the one-time "first look" build
# below (section 3.5) the same way it gates section 2's own seeding.
$IsFreshInstall = -not (Test-Path $ConfigFile)

Write-Output "=========================================================="
Write-Output " Deskmate install.ps1"
Write-Output "=========================================================="

# --- 1. Dependency checks -------------------------------------------------------
#
# Error messages deliberately mirror deploy/install.sh's own wording for
# the same facts, not new wording for the same checks.

$Missing = $false

# A script file, not a -c string: PowerShell's own re-quoting of a native
# command's arguments mangles embedded double quotes once the argument also
# contains newlines (confirmed live -- `split(".")` arrived at python as
# `split(.)`, a silent syntax error). A temp .py file sidesteps the whole
# quoting question.
$ConfigValueScript = Join-Path $env:TEMP "deskmate_install_config_value.py"
@'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
for key in sys.argv[2].split("."):
    data = data.get(key, {}) if isinstance(data, dict) else {}
if isinstance(data, str):
    print(data)
'@ | Set-Content -Path $ConfigValueScript -Encoding utf8

function Get-ConfigValue([string]$DottedKey) {
    # Reads one dotted key (e.g. "storage.workspace_dir") out of config.toml;
    # prints nothing (not an error) if the file or key doesn't exist yet,
    # or can't be parsed (e.g. a corrupted/non-UTF-8 config.toml) --
    # callers check for an empty result themselves.
    if (-not (Test-Path $ConfigFile)) { return "" }
    # `2>$null` alone does NOT suppress a native command's stderr while
    # $ErrorActionPreference = "Stop" (set at this script's very top) --
    # confirmed live: PowerShell still turns python's own stderr output
    # (e.g. a real traceback, from a config.toml it can't decode) into a
    # terminating NativeCommandError before the redirection discards it.
    # Swapping to "Continue" just for this one call is what actually lets
    # `2>$null` work the way it looks like it should.
    $PriorEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $result = python $ConfigValueScript $ConfigFile $DottedKey 2>$null
    }
    finally {
        $ErrorActionPreference = $PriorEap
    }
    return $result
}

$WorkspaceDir = Get-ConfigValue "storage.workspace_dir"
$VenvPython = ""
if ($WorkspaceDir) {
    $candidate = Join-Path $WorkspaceDir ".venv\Scripts\python.exe"
    if (Test-Path $candidate) { $VenvPython = $candidate }
}
$PythonExe = if ($VenvPython) { $VenvPython } else { "python" }

# Overlay toolchain (Qt/MinGW/Ninja) and Rhubarb detection/install --
# functions only, no side effects until actually called below.
. (Join-Path $PSScriptRoot "overlay_toolchain_probe.ps1")

# Pocket TTS detection/install -- same "functions only" rule. See that
# script's own header for why install.ps1 fetches tts-serve's source
# itself instead of reusing build_installer.ps1's packaged copy.
. (Join-Path $PSScriptRoot "pocket_tts_probe.ps1")

# Local resource sidecar detection/setup -- same "functions only" rule.
. (Join-Path $PSScriptRoot "resources_sidecar_probe.ps1")

# Storage paths + venv build -- same "functions only" rule. Dot-sourced
# here (not only inside the fresh-install branch below) so Find-DeskmateGitBash
# is available to the piper ensure-step (section 2.5) on a re-run too, where
# section 2's own venv build is skipped because config.toml already exists.
. (Join-Path $PSScriptRoot "storage_setup_probe.ps1")

$BlenderFound = $false
if (Get-Command blender -ErrorAction SilentlyContinue) {
    Write-Output "-- found blender on PATH"
    $BlenderFound = $true
}
else {
    $blenderGlob = Join-Path $env:ProgramFiles "Blender Foundation\Blender */blender.exe"
    if (Get-Item $blenderGlob -ErrorAction SilentlyContinue) {
        Write-Output "-- found blender under Program Files (brain/appearance/blender_locate.py finds this automatically)"
        $BlenderFound = $true
    }
    else {
        Write-Warning "blender not found. Not bundled (docs/ADR_WINDOWS_PORT.md section 2.10): install it from https://www.blender.org/download/ when you want new looks."
        Write-Output ""
        $OpenBlenderPage = Read-Host "   Open the Blender download page now? [y/N]"
        if ($OpenBlenderPage -match '^[Yy]') { Start-Process "https://www.blender.org/download/" }
    }
}

# Piper itself is checked and (if missing) installed in section 2.5, below
# -- after $VenvPython/$PythonExe are resolved to the real venv (section 2
# may still build that venv for the first time on a fresh install), not here
# where a fresh install's venv doesn't exist yet and the check would always
# report "missing" even though section 2 is about to fix that itself.

$RhubarbConfigured = Get-ConfigValue "voice.rhubarb_bin"
$RhubarbBin = Find-DeskmateRhubarb -ConfiguredPath $RhubarbConfigured
if ($RhubarbBin) {
    Write-Output "-- found rhubarb: $RhubarbBin"
}
else {
    Write-Warning "rhubarb not found. No winget/pip package exists for it."
    Write-Output ""
    $InstallRhubarb = Read-Host "   Download the latest Rhubarb Lip Sync release now? [y/N]"
    if ($InstallRhubarb -match '^[Yy]') {
        $RhubarbBin = Install-DeskmateRhubarb
        if (-not $RhubarbBin) { $RhubarbBin = Request-DeskmateManualRhubarb }
    }
    if ($RhubarbBin) {
        Write-Output "-- installed rhubarb: $RhubarbBin"
    }
    else {
        Write-Warning "rhubarb still not available. Download a release yourself from https://github.com/DanielSWolf/rhubarb-lip-sync/releases, extract it anywhere, and set voice.rhubarb_bin in config.toml to its path."
        $Missing = $true
    }
}

$OverlayExe = Join-Path $RepoRoot "overlay\build_win\deskmate_overlay.exe"
# An existing build is only reused if nothing it is made from changed since:
# after a git pull that touches the overlay, the old exe would otherwise be kept.
$OverlayStale = $false
if (Test-Path $OverlayExe) {
    $ExeTime = (Get-Item $OverlayExe).LastWriteTime
    $OverlaySources = @(Get-ChildItem (Join-Path $RepoRoot "overlay\src"), (Join-Path $RepoRoot "overlay\qml") -Recurse -File -ErrorAction SilentlyContinue) + @(Get-Item (Join-Path $RepoRoot "overlay\CMakeLists.txt"))
    $OverlayStale = [bool]($OverlaySources | Where-Object { $_.LastWriteTime -gt $ExeTime } | Select-Object -First 1)
    if ($OverlayStale) { Write-Output "-- $OverlayExe is older than the overlay sources -- rebuilding" }
}
if ((Test-Path $OverlayExe) -and -not $OverlayStale) {
    Write-Output "-- found $OverlayExe"
    # Resolved even though nothing needs building this run: the
    # deskmate-overlay task below needs these bin directories on PATH to
    # run at all -- a prebuilt deskmate_overlay.exe still dynamically links
    # Qt6Core.dll/libgcc_s_seh-1.dll/etc., which Task Scheduler's own
    # process environment does not have on PATH by default (confirmed
    # live: the task exits immediately and silently back to "Ready",
    # which also then never lets it connect to the brain).
    $QtKit = Find-DeskmateQtKit
    if (-not $QtKit) {
        Write-Warning "$OverlayExe exists but no Qt/MinGW/Ninja kit could be found anymore (checked C:\Qt and $(Join-Path $env:LOCALAPPDATA 'deskmate\toolchain\Qt')) -- the overlay task may still fail to start without its DLLs on PATH."
    }
}
else {
    $QtKit = Find-DeskmateQtKit
    if ($QtKit) {
        Write-Output "-- found Qt kit: $($QtKit.QtDir) (MinGW: $($QtKit.MingwDir), Ninja: $($QtKit.NinjaExe))"
        $MissingQtModules = @(Get-DeskmateMissingQtModules -QtDir $QtKit.QtDir)
        if ($MissingQtModules.Count -gt 0) {
            Write-Warning "this Qt kit is missing add-on modules the overlay needs: $($MissingQtModules -join ', '). Run C:\Qt\MaintenanceTool.exe > Add or remove components, tick them under 'Qt <version>', then re-run this script. The overlay build below will fail until they are installed."
        }
    }
    else {
        Write-Warning "no Qt + MinGW + Ninja toolchain found (checked C:\Qt and $(Join-Path $env:LOCALAPPDATA 'deskmate\toolchain\Qt'))."
        Write-Output ""
        $InstallToolchain = Read-Host "   Download and install Qt + MinGW + Ninja now? [y/N] (~1-2GB, several minutes, needs internet)"
        if ($InstallToolchain -match '^[Yy]') {
            $QtKit = Install-DeskmateQtKit -PythonExe $PythonExe
            # The automatic path (aqtinstall) was actually attempted and
            # failed -- Qt's own mirror network has been flaky in testing
            # (confirmed live more than once). Offers the manual
            # install-it-yourself path instead of giving up outright; a
            # declined download above never reaches here.
            if (-not $QtKit) { $QtKit = Request-DeskmateManualQtKit }
        }
    }
    if ($QtKit) {
        Write-Output "-- building the overlay (cmake, this takes a few minutes the first time)"
        $OverlayBuildDir = Join-Path $RepoRoot "overlay\build_win"
        $PriorPath = $env:PATH
        $BuildPath = "$($QtKit.MingwDir)\bin;$(Split-Path $QtKit.NinjaExe)"
        # Qt's own installer puts CMake in <Qt root>\Tools\CMake_64\bin but
        # never adds it to PATH, so a plain `cmake` fails on a machine that
        # only has Qt's copy. Use it for this build only (PATH is restored below).
        if (-not (Get-Command cmake -ErrorAction SilentlyContinue)) {
            $QtCMakeBin = Join-Path (Split-Path (Split-Path $QtKit.NinjaExe)) "CMake_64\bin"
            if (Test-Path (Join-Path $QtCMakeBin "cmake.exe")) {
                $BuildPath = "$QtCMakeBin;$BuildPath"
            }
        }
        $env:PATH = "$BuildPath;$env:PATH"
        try {
            if (-not (Get-Command cmake -ErrorAction SilentlyContinue)) {
                Write-Warning "cmake was not found on PATH or in Qt's Tools\CMake_64 folder, so the overlay can't be built. Tick 'CMake' under Developer and Designer Tools in Qt's MaintenanceTool, or run 'winget install Kitware.CMake', then open a new terminal and re-run this script."
            }
            else {
                & cmake -S (Join-Path $RepoRoot "overlay") -B $OverlayBuildDir -G Ninja `
                    -DCMAKE_PREFIX_PATH="$($QtKit.QtDir)" `
                    -DCMAKE_CXX_COMPILER="$($QtKit.MingwDir)\bin\g++.exe" `
                    -DCMAKE_C_COMPILER="$($QtKit.MingwDir)\bin\gcc.exe" `
                    -DCMAKE_MAKE_PROGRAM="$($QtKit.NinjaExe)"
                if ($LASTEXITCODE -eq 0) {
                    & cmake --build $OverlayBuildDir --target deskmate_overlay -j 8
                }
            }
        }
        finally {
            $env:PATH = $PriorPath
        }
    }
    if (Test-Path $OverlayExe) {
        Write-Output "-- built $OverlayExe"
    }
    else {
        Write-Warning "$OverlayExe not built yet -- run: cmake -B overlay\build_win overlay && cmake --build overlay\build_win"
        Write-Warning "it also needs Qt's and MinGW's bin directories on PATH to actually run (e.g. C:\Qt\6.12.1\mingw_64\bin and C:\Qt\Tools\mingw1510_64\bin) -- otherwise it exits immediately with a DLL-not-found error."
        $Missing = $true
    }
}

# Pocket TTS (docs/ADR_WINDOWS_PORT.md section 2.10): optional, never counts
# toward $Missing -- Piper remains the offline fallback either way, same as
# setup_pocket_python.ps1's own framing. Checked here (every run, like
# Blender/Rhubarb/the overlay above), not only on a fresh install: an
# upgrade re-run still finds and re-registers an already-set-up Pocket TTS,
# and still offers to set one up if it was declined before.
$PocketTts = Find-DeskmatePocketTts
if ($PocketTts) {
    Write-Output "-- found Pocket TTS already set up: $($PocketTts.PythonExe)"
}
else {
    Write-Output ""
    $InstallPocket = Read-Host "   Set up Pocket TTS (a higher-quality voice, served locally) now? [y/N] (PyTorch download, ~1GB, several minutes, needs internet)"
    if ($InstallPocket -match '^[Yy]') {
        $PocketTts = Install-DeskmatePocketTts
        # No single-file "download it yourself" equivalent here, unlike
        # Qt/Rhubarb -- this is a Python install plus a dedicated venv
        # plus pip packages from PyPI/PyTorch's own index, not one
        # downloadable thing. A plain retry is what's actually useful for
        # the likely failure (a transient network blip across several
        # different downloads in a row).
        while (-not $PocketTts) {
            $RetryPocket = Read-Host "   Pocket TTS setup failed (see above) -- try again now? [y/N]"
            if ($RetryPocket -notmatch '^[Yy]') { break }
            $PocketTts = Install-DeskmatePocketTts
        }
    }
    if (-not $PocketTts) { Write-Output "-- Pocket TTS not set up this run; Piper remains the offline fallback" }
}

# Local resource sidecar (docs/SPEC_RESOURCE_SIDECAR.md): optional, never
# counts toward $Missing -- it only drives the Admin app's Resources page/
# Overview charts for this machine, nothing the companion itself needs to
# run. $OverlayExe/$PocketTts were both already resolved above this run,
# so what gets followed reflects this run's own choices, not a fixed list.
$ResourcesToken = Find-DeskmateResourcesSidecar
if ($ResourcesToken) {
    Write-Output "-- found the resource sidecar already set up"
}
else {
    Write-Output ""
    $InstallSidecar = Read-Host "   Set up the local resource sidecar (CPU/RAM/GPU charts for this machine in the Admin app) now? [y/N]"
    if ($InstallSidecar -match '^[Yy]') {
        $ResourcesToken = Install-DeskmateResourcesSidecar -PythonExe $PythonExe -RepoRoot $RepoRoot -FollowOverlay (Test-Path $OverlayExe) -FollowPocketTts ([bool]$PocketTts)
    }
    if (-not $ResourcesToken) { Write-Output "-- resource sidecar not set up this run; this machine's charts stay unavailable" }
}
# Settings.model_validate (brain/config.py) validates config.toml's WHOLE
# tree regardless of which part of it anyone actually asked for -- so from
# here on, anything this script runs in-process that loads config.toml
# (brain.llm_setup_cli, brain.appearance_setup_cli) needs this env var
# already set the moment section 2 writes a `token =
# "env:STATUS_RESOURCES_TOKEN"` entry into it, same as it needs to be set
# for deskmate-brain/-status's own scheduled tasks later (confirmed live:
# the first-look build below failed outright without this). Set once, here,
# rather than narrowly around each call -- LLM setup (section 2) happens to
# run before the resources block gets written this run, so it hasn't hit
# this yet, but that's this run's ordering, not a guarantee.
if ($ResourcesToken) { $env:STATUS_RESOURCES_TOKEN = $ResourcesToken }

if ($Missing) {
    Write-Output "--------------------------------------------------------------"
    Write-Output " One or more dependencies are missing (see warnings above)."
    Write-Output " Continuing with the rest of setup regardless -- fix these"
    Write-Output " before actually running the daemon."
    Write-Output "--------------------------------------------------------------"
}

# --- 1.5. Seed Piper's default voice (never overwritten once it exists) --------

# Mirrors setup_deskmate.ps1's own identical step exactly, same $VoicesDir
# shape ("{LOCALAPPDATA}\deskmate\deploy\assets\voices" in that script's
# installer_config_template.toml) -- done unconditionally, before config.toml
# seeding below, so a fresh install's own voices_dir rewrite (section 2) has
# a real, already-populated directory to point at instead of leaving
# config.example.toml's own placeholder in place: without this, Piper (the
# only backend either "local" or "remote" active_backend ever falls back to)
# has no voice model to speak with and every synthesis attempt fails outright
# -- confirmed live, this is why voice silently stopped working end to end.
$VoicesDir = Join-Path $ConfigDir "deploy\assets\voices"
$DefaultVoice = Join-Path $VoicesDir "default.onnx"
if (Test-Path $DefaultVoice) {
    Write-Output "-- default Piper voice already present at $DefaultVoice, leaving it alone"
}
else {
    New-Item -ItemType Directory -Force -Path $VoicesDir | Out-Null
    # deploy\windows\stage\voices_seed only exists after build_installer.ps1
    # has built an installer; a plain checkout has no bundled voice, so fetch
    # the same pinned, checksummed file build_installer.ps1 would have bundled.
    $VoiceSeedDir = Join-Path $RepoRoot "deploy\windows\stage\voices_seed"
    $SeedOnnx = Join-Path $VoiceSeedDir "default.onnx"
    $SeedJson = Join-Path $VoiceSeedDir "default.onnx.json"
    try {
        if (-not ((Test-Path $SeedOnnx) -and (Test-Path $SeedJson))) {
            . (Join-Path $PSScriptRoot "piper_voice_pins.ps1")
            $VoiceCache = Join-Path $env:LOCALAPPDATA "deskmate\cache"
            New-Item -ItemType Directory -Force -Path $VoiceCache | Out-Null
            $SeedOnnx = Join-Path $VoiceCache "$PiperVoiceName.onnx"
            $SeedJson = Join-Path $VoiceCache "$PiperVoiceName.onnx.json"
            foreach ($f in @(
                    @("$PiperVoiceName.onnx", $PiperVoiceOnnxSha256, $SeedOnnx),
                    @("$PiperVoiceName.onnx.json", $PiperVoiceJsonSha256, $SeedJson))) {
                if (-not ((Test-Path $f[2]) -and ((Get-FileHash $f[2] -Algorithm SHA256).Hash -ieq $f[1]))) {
                    Write-Output "-- downloading Piper default voice file $($f[0])"
                    Invoke-WebRequest -Uri "$PiperVoiceBaseUrl/$($f[0])" -OutFile $f[2]
                    if ((Get-FileHash $f[2] -Algorithm SHA256).Hash -ine $f[1]) {
                        Remove-Item $f[2] -Force
                        throw "hash mismatch for $($f[0]) (expected $($f[1]))"
                    }
                }
            }
        }
        Copy-Item $SeedOnnx $DefaultVoice -Force
        Copy-Item $SeedJson (Join-Path $VoicesDir "default.onnx.json") -Force
    }
    catch {
        # Not fatal: the rest of setup (config, personality, look) is
        # independent of the voice, and Pocket TTS may still be configured.
        Write-Warning "could not seed the default Piper voice: $($_.Exception.Message). Download $PiperVoiceBaseUrl/$PiperVoiceName.onnx and .onnx.json by hand to $VoicesDir as default.onnx and default.onnx.json, then re-run this script."
    }
    if (Test-Path $DefaultVoice) { Write-Output "-- seeded default Piper voice at $DefaultVoice" }
}

# --- 2. Seed config.toml --------------------------------------------------------

New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
if (Test-Path $ConfigFile) {
    Write-Output "-- config already exists at $ConfigFile, leaving it alone"
}
else {
    Copy-Item (Join-Path $RepoRoot "config.example.toml") $ConfigFile
    # config.example.toml's own [shortcuts] defaults ("Meta+Alt+D"/"Meta+Alt+M")
    # are right for Linux (Meta = the rarely-claimed Super key) but wrong here:
    # Qt's MetaModifier maps straight to Win32 MOD_WIN, so unchanged they'd
    # register as literal Win+Alt+D/M -- Win+Alt+D is a hotkey Windows itself
    # already reserves (the taskbar clock flyout). Rewrite to the Windows-safe
    # Ctrl+Alt+* default installer_config_template.toml also uses, then test
    # even that below -- some other app on this machine may still have it.
    #
    # Every rewrite of $ConfigFile in this script writes with
    # [System.IO.File]::WriteAllText + a BOM-less UTF8Encoding, never
    # Set-Content: confirmed live, Windows PowerShell 5.1's Set-Content
    # defaults to the system ANSI codepage, which silently mangled
    # config.example.toml's own real em-dash (its "-- only [...]
    # placeholders" comment) into one invalid byte -- brain/config.py's
    # own UTF-8 reader then refused to load the file at all. Plain
    # `-Encoding utf8` isn't the fix either: on this PowerShell version it
    # prepends a UTF-8 BOM, which Python's tomllib also rejects outright
    # (confirmed live too) -- TOML files must have neither.
    # config.example.toml's own voices_dir is a REPLACE-ME placeholder
    # ("/path/to/deploy/storage/agent/assets/voices") -- same class of gap
    # as the shortcuts above, left unfixed until now: Piper (section 1.5's
    # own seeded voice lives at $VoicesDir) could never find a voice model
    # with that placeholder still in place, so every TTS request failed
    # outright regardless of active_backend.
    $VoicesDirEscaped = $VoicesDir -replace '\\', '/'
    $ConfigContent = (Get-Content $ConfigFile -Raw) `
        -replace 'toggle_interaction = "Meta\+Alt\+D"', 'toggle_interaction = "Ctrl+Alt+D"' `
        -replace 'push_to_talk\s*= "Meta\+Alt\+M"', 'push_to_talk       = "Ctrl+Alt+M"' `
        -replace 'voices_dir = "/path/to/deploy/storage/agent/assets/voices"', "voices_dir = `"$VoicesDirEscaped`""
    [System.IO.File]::WriteAllText($ConfigFile, $ConfigContent, [System.Text.UTF8Encoding]::new($false))
    Write-Output "-- seeded $ConfigFile from config.example.toml"

    . (Join-Path $PSScriptRoot "storage_setup_probe.ps1")
    $StoragePaths = Set-DeskmateStoragePaths -ConfigFile $ConfigFile
    if (Install-DeskmateVenv -RepoRoot $RepoRoot -ConfigFile $ConfigFile -WorkspaceDir $StoragePaths.WorkspaceDir) {
        # $PythonExe was resolved earlier in section 1, before config.toml
        # (and so storage.workspace_dir) existed -- it was "python" (the
        # system interpreter) the whole time. Re-resolved here to the venv
        # Install-DeskmateVenv just built, matching sync_pip.sh's own
        # VENV_DIR=".venv" -- everything below this point (the LLM setup
        # that needs `brain` importable) needs the real one.
        $FreshVenvPython = Join-Path $StoragePaths.WorkspaceDir ".venv\Scripts\python.exe"
        if (Test-Path $FreshVenvPython) {
            $PythonExe = $FreshVenvPython
            $VenvPython = $FreshVenvPython
        }
    }
    else {
        Write-Warning "the venv wasn't built automatically -- run 'bash deploy\sync_pip.sh -e .[dev,voice]' yourself, then re-run install.ps1 to finish LLM setup."
    }

    . (Join-Path $PSScriptRoot "hotkey_probe.ps1")
    $ToggleKey = Read-DeskmateWorkingHotkey -Label "toggle-interaction (opens/dismisses the input bar)" -Default "Ctrl+Alt+D"
    $PushToTalkKey = Read-DeskmateWorkingHotkey -Label "push-to-talk (microphone capture)" -Default "Ctrl+Alt+M"
    if ($ToggleKey -ne "Ctrl+Alt+D" -or $PushToTalkKey -ne "Ctrl+Alt+M") {
        # BOM-less UTF8Encoding, not Set-Content -- see the first rewrite
        # of $ConfigFile above for why.
        $ConfigContent = (Get-Content $ConfigFile -Raw) `
            -replace 'toggle_interaction = "Ctrl\+Alt\+D"', "toggle_interaction = `"$ToggleKey`"" `
            -replace 'push_to_talk\s*= "Ctrl\+Alt\+M"', "push_to_talk       = `"$PushToTalkKey`""
        [System.IO.File]::WriteAllText($ConfigFile, $ConfigContent, [System.Text.UTF8Encoding]::new($false))
        Write-Output "-- wrote the chosen shortcuts back to $ConfigFile"
    }

    # $RhubarbBin was resolved above, before config.toml existed to write
    # it into -- only overwrites the seeded "rhubarb" placeholder when this
    # run actually found or installed a real one; an existing config.toml
    # (the other branch of this if) is never touched, same "leave it
    # alone" rule as everything else in this seeding step.
    if ($RhubarbBin -and ($RhubarbBin -ne "rhubarb")) {
        $RhubarbBinEscaped = $RhubarbBin -replace '\\', '/'
        # BOM-less UTF8Encoding, not Set-Content -- see the first rewrite
        # of $ConfigFile above for why.
        $ConfigContent = (Get-Content $ConfigFile -Raw) `
            -replace 'rhubarb_bin = "rhubarb"', "rhubarb_bin = `"$RhubarbBinEscaped`""
        [System.IO.File]::WriteAllText($ConfigFile, $ConfigContent, [System.Text.UTF8Encoding]::new($false))
        Write-Output "-- set voice.rhubarb_bin to $RhubarbBin in $ConfigFile"
    }

    # Required, not deferred to the Admin app's first-run page: see
    # llm_setup_probe.ps1's own header for why this install fails outright
    # rather than finish with config.toml still pointed at
    # config.example.toml's own placeholder [llm.local] values.
    . (Join-Path $PSScriptRoot "llm_setup_probe.ps1")
    Set-DeskmateLocalLLM -PythonExe $PythonExe -ConfigFile $ConfigFile
    Set-DeskmateClassifierLLM -PythonExe $PythonExe -ConfigFile $ConfigFile

    # $PocketTts was resolved in section 1, before config.toml existed to
    # write it into -- only adds a [voice.tts.remote.pocket] entry when
    # this run actually found or set up Pocket TTS; an existing
    # config.toml (the other branch of this if) is never touched, same
    # "leave it alone" rule as everything else in this seeding step.
    if ($PocketTts) {
        # Mirrors setup_deskmate.ps1's own $PocketBlocks for a single
        # English instance (port 7500) -- see that script for the
        # multi-language shape the packaged installer offers.
        $PocketBlock = "[voice.tts.remote.pocket]`r`n" +
        "provider_type = `"tts_serve`"`r`n" +
        "base_url = `"http://127.0.0.1:7500`"`r`n" +
        "endpoint = `"/synthesize`"`r`n" +
        "capabilities_endpoint = `"/capabilities`"`r`n" +
        "priority = 20`r`n" +
        "enabled = true`r`n" +
        "timeout_s = 15.0`r`n" +
        "params = {}`r`n" +
        "languages = [`"en`"]`r`n" +
        "selection = `"fixed`""
        # BOM-less UTF8Encoding, not Set-Content -- see the first rewrite
        # of $ConfigFile above for why.
        $ConfigContent = (Get-Content $ConfigFile -Raw) `
            -replace 'voice_config_path = "default\.onnx\.json"', "voice_config_path = `"default.onnx.json`"`r`n`r`n$PocketBlock" `
            -replace '(\[voice\.tts\]\r?\nactive_backend = )"local"', '$1"remote"'
        [System.IO.File]::WriteAllText($ConfigFile, $ConfigContent, [System.Text.UTF8Encoding]::new($false))
        # Turned on here, not left on config.example.toml's own "local"
        # default: a fresh install that sets up Pocket TTS but still speaks
        # with nothing but Piper (silently, with no error -- "remote" vs
        # "local" changes TTSPool's own routing, not what's reachable) is a
        # working-as-designed trap, not a safe default -- confirmed live,
        # this is exactly how voice synthesis went unused for an entire
        # session despite Pocket running the whole time. Safe to flip
        # unconditionally: TTSPool.synthesize() (brain/voice/tts.py) still
        # falls back to local Piper the moment every remote (Pocket
        # included) is unreachable or cools down, so this never removes the
        # offline safety net, only stops hiding the working remote behind it.
        Write-Output "-- added a [voice.tts.remote.pocket] entry to $ConfigFile and set voice.tts.active_backend to `"remote`" (Piper stays as the automatic fallback)"
    }

    # $ResourcesToken was resolved in section 1, before config.toml existed
    # to write it into -- only adds a [status.resources.sources.workstation]
    # entry when this run actually found or set up the resource sidecar;
    # an existing config.toml (the other branch of this if) is never
    # touched, same "leave it alone" rule as everything else in this
    # seeding step. [status.resources] itself needs no change here --
    # config.example.toml's copy already carries that table, enabled by
    # its own default (brain/config.py's ResourcesConfig.enabled = True).
    if ($ResourcesToken) {
        # timeout_s set explicitly (ResourceSource's own default is 5.0s):
        # confirmed live, this sidecar's own /samples response regularly
        # takes 3+ seconds on this machine, because read_gpu() (status_page/
        # resources_collect.py) shells out to nvidia-smi twice per request --
        # its own 5-second CACHE_S never actually helps here either, since
        # the Admin app only polls every 30s (interval_s), always missing
        # the cache. 5.0s cuts it close enough to cause real, repeatable
        # "TimeoutError: timed out" failures on this GPU-bearing machine.
        $ResourcesBlock = "[status.resources.sources.workstation]`r`n" +
        "url = `"http://127.0.0.1:8781`"`r`n" +
        "token = `"env:STATUS_RESOURCES_TOKEN`"`r`n" +
        "timeout_s = 15.0"
        # BOM-less UTF8Encoding, not Set-Content -- see the first rewrite
        # of $ConfigFile above for why.
        $ConfigContent = (Get-Content $ConfigFile -Raw) `
            -replace '# token = "env:LLM_BOX_RESOURCES_TOKEN"', "# token = `"env:LLM_BOX_RESOURCES_TOKEN`"`r`n`r`n$ResourcesBlock"
        [System.IO.File]::WriteAllText($ConfigFile, $ConfigContent, [System.Text.UTF8Encoding]::new($false))
        Write-Output "-- added a [status.resources.sources.workstation] entry to $ConfigFile"
    }
}

# --- 2.5. Ensure Piper is available ----------------------------------------------
#
# Piper is the offline TTS fallback regardless of whether a remote engine is
# configured (brain/voice/tts.py's own module docstring: "Piper remains the
# offline fallback either way") -- without it, every reply silently loses
# its voice the moment the configured remote fails, or whenever none is
# configured at all (brain/pipeline.py's _speak only ever shows the text
# then; it never has anything to actually play). Checked here, after
# $VenvPython/$PythonExe are resolved to the real venv (section 2 above may
# have just built that venv for the first time) -- not back in section 1,
# where a fresh install's venv doesn't exist yet and the check would always
# report "missing" even on a run that is about to fix it. Installed in
# place when missing, not just warned about: sync_pip.sh only adds packages
# to an existing venv, it never wipes one, so this is safe on a re-run too
# (e.g. piper-tts was added as a dependency after this machine's venv was
# first built).
$piperOk = $false
if (Get-Command piper -ErrorAction SilentlyContinue) { $piperOk = $true }
if (-not $piperOk -and $VenvPython) {
    $piperCandidate = Join-Path (Split-Path $VenvPython) "piper.exe"
    if (Test-Path $piperCandidate) { $piperOk = $true }
}
if ($piperOk) {
    Write-Output "-- found piper"
}
elseif (-not $VenvPython) {
    Write-Warning "'piper' not found, and no project venv exists yet to install it into -- run 'bash deploy\sync_pip.sh -e .[dev,voice]' (builds the venv too), then re-run install.ps1."
}
else {
    $bashExe = Find-DeskmateGitBash
    if (-not $bashExe) {
        Write-Warning "'piper' not found, and Git Bash isn't either (installed alongside Git for Windows) -- can't install it automatically. Run it yourself: bash deploy\sync_pip.sh -e '.[dev,voice]'"
    }
    else {
        Write-Output "-- 'piper' not found in the project venv; installing it now: bash deploy/sync_pip.sh -e '.[dev,voice]'"
        $PriorConfigFileEnv = $env:DESKMATE_CONFIG_FILE
        $env:DESKMATE_CONFIG_FILE = $ConfigFile
        Push-Location $RepoRoot
        try {
            & $bashExe "deploy/sync_pip.sh" "-e" ".[dev,voice]" | Out-Host
        }
        finally {
            Pop-Location
            $env:DESKMATE_CONFIG_FILE = $PriorConfigFileEnv
        }
        $piperCandidate = Join-Path (Split-Path $VenvPython) "piper.exe"
        if ($LASTEXITCODE -eq 0 -and (Test-Path $piperCandidate)) {
            Write-Output "-- piper installed"
        }
        else {
            Write-Warning "installing piper failed (see output above) -- run it yourself: bash deploy\sync_pip.sh -e '.[dev,voice]'"
        }
    }
}

# --- 3. Seed appearance catalogs ------------------------------------------------

$DeployDir = Get-ConfigValue "storage.deploy_dir"
if ($DeployDir) {
    $CatalogsDir = Join-Path $DeployDir "assets\catalogs"
    New-Item -ItemType Directory -Force -Path $CatalogsDir | Out-Null
    foreach ($f in @("templates_catalog.json", "wardrobe_catalog.json")) {
        $dest = Join-Path $CatalogsDir $f
        if (Test-Path $dest) {
            Write-Output "-- $dest already seeded, leaving it alone"
        }
        else {
            Copy-Item (Join-Path $RepoRoot "brain\appearance\catalogs_seed\$f") $dest
            Write-Output "-- seeded $dest"
        }
    }
}
else {
    Write-Warning "storage.deploy_dir not resolvable from $ConfigFile -- skipping catalog seeding"
}

# --- 3.5. Give a fresh install a first look (random, catalog-valid) -------------
#
# Mirrors setup_deskmate.ps1's own section 3.5 exactly -- see that script's
# header comment for the full rationale (brain.appearance_setup_cli's own
# docstring too). Without this, a fresh install has no manifest.json and no
# built .glb at all -- nothing for the overlay to show -- until the user
# asks for a look or the companion's own reflection cycle gets around to it.
# Upgrades skip this: an existing install already has a look, and
# build-default is a no-op if one does, so the $IsFreshInstall gate here is
# belt-and-suspenders, not load-bearing.
if ($IsFreshInstall) {
    if (-not $BlenderFound) {
        Write-Output "-- skipping the first look: blender not found (install it later and the companion's own redesign cycle, or the Admin app's Build page, can still make one)"
    }
    elseif (-not (Test-DeskmateBrainImportable -PythonExe $PythonExe)) {
        Write-Output "-- skipping the first look: '$PythonExe' can't import brain yet"
    }
    else {
        Write-Output "-- building a first look (random choices; takes about 20 seconds) ..."
        # Push-Location first: brain/appearance/blender_gen.py does `from
        # blender.viseme_shapekeys import ...`, and unlike `brain` itself,
        # top-level blender/ is NOT part of the editable pip install
        # (pyproject.toml's [tool.setuptools.packages.find] only includes
        # "brain*") -- setup_deskmate.ps1's own packaged python.exe instead
        # has blender/ vendored straight into site-packages, which this
        # dev-clone venv does not. `-m` puts the *current working
        # directory* on sys.path[0] (confirmed live: the bare command
        # failed with "ModuleNotFoundError: No module named 'blender'" when
        # install.ps1 was invoked from outside $RepoRoot), so this only
        # needs cwd to actually be $RepoRoot -- same fix already applied
        # to resources_sidecar_probe.ps1's own python -c call, and for the
        # same underlying reason.
        Push-Location $RepoRoot
        try {
            $LookResult = (& $PythonExe -m brain.appearance_setup_cli build-default --config $ConfigFile | Select-Object -Last 1 | ConvertFrom-Json)
        }
        finally {
            Pop-Location
        }
        if ($LookResult.ok) {
            Write-Output "-- first look built ($($LookResult.base_template))"
        }
        else {
            Write-Warning "Could not build a first look ($($LookResult.error)). The companion's own redesign cycle, or the Admin app's Build page, can still make one later."
        }
    }
}

# --- 4. Register the Scheduled Tasks --------------------------------------------
#
# Registered but disabled, mirroring install.sh's own "installed, not yet
# enabled" split (it installs the unit files but never runs `systemctl
# --user enable --now` itself either) -- enabling and starting them is a
# separate, explicit step printed at the end.

if (-not $VenvPython) {
    Write-Warning "no venv python found at `$workspace_dir\.venv\Scripts\python.exe -- the brain/status/resources-agent tasks will be registered pointing at a python.exe that may not exist yet. Run deploy\sync_pip.sh and re-run install.ps1, or fix the task's action by hand afterward."
}

function Register-DeskmateTask {
    param(
        [string]$Name,
        [string]$Execute,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [ValidateSet("Logon", "Daily")][string]$TriggerKind,
        # Routes Execute/Arguments through run_hidden.ps1: a console-
        # subsystem exe (python.exe, powershell.exe) run directly by Task
        # Scheduler opens a real, visible console window at logon --
        # confirmed live; New-ScheduledTaskSettingsSet's own -Hidden flag
        # only hides the *task* from the Task Scheduler UI, not this.
        # A GUI-subsystem exe (deskmate-overlay) never gets a console
        # window either way, so this hides nothing extra for it -- it's
        # still set there anyway, because -HideConsole is also what routes
        # through run_hidden.ps1, the only thing that knows how to consume
        # -EnvVars below (see deskmate-overlay's own PATH requirement).
        [switch]$HideConsole,
        # One "NAME=VALUE" string per environment variable the task's own
        # process should see (e.g. the resource sidecar's own client
        # token, or deskmate-overlay's Qt/MinGW/Ninja PATH entries) --
        # only meaningful together with -HideConsole, since run_hidden.ps1
        # (which -HideConsole already routes through) is what actually
        # consumes a leading "ENV:..." argument and sets it before execing
        # the real command; Task Scheduler's own Arguments field has no
        # environment-variable syntax of its own.
        [string[]]$EnvVars = @()
    )
    if ($HideConsole) {
        $WrapperScript = Join-Path $PSScriptRoot "run_hidden.ps1"
        $EnvArgs = ($EnvVars | ForEach-Object { " `"ENV:$_`"" }) -join ""
        $Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$WrapperScript`"$EnvArgs `"$Execute`"" + $(if ($Arguments) { " $Arguments" } else { "" })
        $Execute = "powershell.exe"
    }
    # Every hidden task (-HideConsole, the backup and Pocket TTS tasks that
    # call powershell.exe themselves) runs powershell.exe with
    # -WindowStyle Hidden. That hides a classic console window, but on
    # Windows 11, where new console programs open in Windows Terminal by
    # default, the window appears anyway, then minimises (confirmed live).
    # `conhost.exe --headless` runs the same command with no window at all,
    # so nothing is created to hide. Applied here, in one place, so every
    # call site gets it.
    if ($Execute -ieq "powershell.exe" -and $Arguments -match '-WindowStyle Hidden') {
        $Arguments = "--headless powershell.exe $Arguments"
        $Execute = "conhost.exe"
    }
    if ($Arguments) {
        $action = New-ScheduledTaskAction -Execute $Execute -Argument $Arguments -WorkingDirectory $WorkingDirectory
    }
    else {
        $action = New-ScheduledTaskAction -Execute $Execute -WorkingDirectory $WorkingDirectory
    }
    if ($TriggerKind -eq "Logon") {
        # Scoped to the current user (-User), not every user's log-on: the
        # unscoped form needs administrator rights to register, which
        # contradicts the "no administrator rights" per-user install this
        # mirrors (docs/ADR_WINDOWS_PORT.md §2.10) -- confirmed live,
        # "Access is denied" without -User, registers fine with it.
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    }
    else {
        $trigger = New-ScheduledTaskTrigger -Daily -At "3:00AM"
    }
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Disable-ScheduledTask -TaskName $Name | Out-Null
    Write-Output "-- registered task '$Name' (disabled; see the enable instructions below)"
}

# $ResourcesToken (section 1) has to be re-supplied on every run, this
# one included: brain.main and status_page.app both resolve config.toml's
# whole Settings tree at startup (resources_sidecar_probe.ps1's own
# header explains why), and Register-ScheduledTask -Force below replaces
# each task's Action -- and so its environment -- from scratch every
# time, not just the first.
$ResourcesEnvVars = @(if ($ResourcesToken) { "STATUS_RESOURCES_TOKEN=$ResourcesToken" } else { @() })
Register-DeskmateTask -Name "deskmate-brain" -Execute $PythonExe -Arguments "-m brain.main" -WorkingDirectory $RepoRoot -TriggerKind Logon -HideConsole -EnvVars $ResourcesEnvVars
Register-DeskmateTask -Name "deskmate-status" -Execute $PythonExe -Arguments "-m status_page.app" -WorkingDirectory $RepoRoot -TriggerKind Logon -HideConsole -EnvVars $ResourcesEnvVars
# $QtKit (section 1) is $null when deskmate_overlay.exe was never
# built/found this run, or this run's own build failed -- the task is
# still registered either way (matching every other "missing dependency"
# gap in this script), just without the PATH fix-up, same as before this
# was added.
#
# Both Qt's own bin dir (Qt6Core.dll, Qt6Gui.dll, Qt6Qml.dll, ... -- what
# the exe actually links against) AND MinGW's bin dir (libgcc_s_seh-1.dll,
# libstdc++-6.dll, libwinpthread-1.dll -- the C++ runtime that both Qt's
# DLLs and the exe itself need) are required; NinjaExe's own directory is
# not included here -- Ninja is a build-time-only tool the running exe
# never loads anything from.
$OverlayEnvVars = @(if ($QtKit) { "PATH=$($QtKit.QtDir)\bin;$($QtKit.MingwDir)\bin" } else { @() })
Register-DeskmateTask -Name "deskmate-overlay" -Execute $OverlayExe -Arguments "" -WorkingDirectory $RepoRoot -TriggerKind Logon -HideConsole -EnvVars $OverlayEnvVars
Register-DeskmateTask -Name "deskmate-resources-agent" -Execute $PythonExe -Arguments "-m status_page.resources_agent --config `"$ConfigDir\resources-agent.toml`"" -WorkingDirectory $RepoRoot -TriggerKind Logon -HideConsole
# Already invokes powershell.exe directly -- -WindowStyle Hidden here
# needs no run_hidden.ps1 wrapper (-HideConsole would just nest a second
# powershell.exe inside the first for no benefit).
Register-DeskmateTask -Name "deskmate-backup" -Execute "powershell.exe" -Arguments "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RepoRoot\deploy\windows\backup_state.ps1`"" -WorkingDirectory $RepoRoot -TriggerKind Daily
if ($PocketTts) {
    # Already invokes powershell.exe directly (to reach run_hidden.ps1,
    # which sets POCKET_TTS_* before execing Pocket's own venv python) --
    # same reason -HideConsole is skipped here as for deskmate-backup
    # above. Matches setup_deskmate.ps1's own $PocketArgs shape exactly
    # (English only here; see that script for the multi-language form).
    #
    # "LOG:..." (run_hidden.ps1's own convention) points Pocket's merged
    # stdout+stderr at exactly the file brain/logsetup.py's log_path("pocket-tts")
    # computes, i.e. the same path the Admin app already tails for any
    # name in [status] units (see the status.units line added below) --
    # without this, Pocket's own process (third-party code that never
    # calls configure_logging itself) writes no log at all on Windows.
    $PocketWrapperScript = Join-Path $PSScriptRoot "run_hidden.ps1"
    $PocketLogFile = Join-Path $ConfigDir "logs\pocket-tts.log"
    $PocketArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$PocketWrapperScript`" `"LOG:$PocketLogFile`" `"ENV:POCKET_TTS_HOST=127.0.0.1`" `"ENV:POCKET_TTS_MODEL=english`" `"ENV:POCKET_TTS_PORT=7500`" `"ENV:HF_HUB_DISABLE_SYMLINKS_WARNING=1`" `"$($PocketTts.PythonExe)`" `"$($PocketTts.Server)`""
    Register-DeskmateTask -Name "deskmate-pocket-tts" -Execute "powershell.exe" -Arguments $PocketArgs -WorkingDirectory $RepoRoot -TriggerKind Logon
    # Only meaningful on the fresh-install path (the $IsFreshInstall branch
    # in section 2 above, which is the only place this placeholder default
    # survives to be rewritten) -- an existing config.toml is never touched,
    # same "leave it alone" rule as everything else in this seeding step,
    # so an upgrade that newly enables Pocket TTS does not get this for free.
    if ($IsFreshInstall) {
        $ConfigContent = (Get-Content $ConfigFile -Raw) `
            -replace 'units = \["deskmate-brain", "deskmate-overlay"\]', 'units = ["deskmate-brain", "deskmate-overlay", "deskmate-pocket-tts"]'
        [System.IO.File]::WriteAllText($ConfigFile, $ConfigContent, [System.Text.UTF8Encoding]::new($false))
        Write-Output "-- added deskmate-pocket-tts to [status] units in $ConfigFile so its log shows on the Admin app's Logs page"
    }
}

# --- 5. Admin app URL, log tailing, auto-start, and the start-now question -----

$StatusHost = Get-ConfigValue "status.host"; if (-not $StatusHost) { $StatusHost = "127.0.0.1" }
$StatusPort = Get-ConfigValue "status.port"; if (-not $StatusPort) { $StatusPort = "8780" }
Write-Output "-- Admin app: http://${StatusHost}:${StatusPort}/"
Write-Output "-- the Admin app asks for an access token once per browser. Show it with:"
Write-Output "     $PythonExe -m brain.auth"

$LogDir = Join-Path $ConfigDir "logs"
Write-Output "-- each process logs to its own rotating file under $LogDir\ (brain.log, status.log, ...)."
Write-Output "   Tail one live, the same way journalctl -f would: Get-Content `"$LogDir\brain.log`" -Tail 50 -Wait"

# Same wording and same [y/N] default as install.sh/setup_deskmate.ps1's own
# "Enable auto-start at login now?" question (docs/WINDOWS_PORT_FINDINGS.md's
# "five more gaps" entry) -- only *enables* the Logon trigger here, never
# starts anything itself; "Start Companion now?" below is the separate,
# explicit step for that, same split install.sh/setup_deskmate.ps1 don't need
# (systemctl enable --now and their own single prompt do both at once) but
# a dev re-run of this script benefits from: starting the companion right
# now, to test a change, shouldn't silently also flip on login auto-start.
$ResourcesAgentReady = Test-Path (Join-Path $ConfigDir "resources-agent.toml")
$AllTaskNames = @("deskmate-brain", "deskmate-status") + $(if (Test-Path $OverlayExe) { "deskmate-overlay" }) + $(if ($PocketTts) { "deskmate-pocket-tts" })

Write-Output ""
$EnableNow = Read-Host "-- Enable auto-start at login now? [y/N]"
if ($EnableNow -match '^[Yy]') {
    $toEnable = $AllTaskNames + @("deskmate-backup")
    if ($ResourcesAgentReady) { $toEnable += "deskmate-resources-agent" }
    foreach ($t in $toEnable) { Enable-ScheduledTask -TaskName $t | Out-Null }
    Write-Output "-- enabled: $($toEnable -join ', ')"
    if (-not $ResourcesAgentReady) { Write-Output "   (deskmate-resources-agent skipped -- no resources-agent.toml yet: docs/SPEC_RESOURCE_SIDECAR.md)" }
}
else {
    Write-Output "-- not enabled. Do it yourself later with:"
    Write-Output ("     Enable-ScheduledTask -TaskName " + (($AllTaskNames + @("deskmate-backup")) -join ", "))
    Write-Output "   (deskmate-resources-agent once you have written resources-agent.toml: docs/SPEC_RESOURCE_SIDECAR.md)"
}

Write-Output ""
$StartNow = Read-Host "-- Start Companion now? [Y/n]"
if ($StartNow -notmatch '^[Nn]') {
    & (Join-Path $PSScriptRoot "start_companion.ps1")
}
else {
    Write-Output "-- not started. To start the companion later, run:"
    Write-Output "     powershell -File `"$PSScriptRoot\start_companion.ps1`""
}

if ($DeployDir -and (Get-ChildItem (Join-Path $DeployDir "personalities") -Filter "personality.json" -Recurse -ErrorAction SilentlyContinue)) {
    Write-Output "-- personalities already exist; edit them on the Admin app's Personalities page"
}
else {
    Write-Output "-- a default personality is created for you the first time the brain starts. Go to the"
    Write-Output "   Admin app's Personalities page to set its temperament, or to create another."
}

Remove-Item -Path $ConfigValueScript -ErrorAction SilentlyContinue

Write-Output "=========================================================="
Write-Output " install.ps1 complete."
Write-Output "=========================================================="
