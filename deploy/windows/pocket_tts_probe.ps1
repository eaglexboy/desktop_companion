# Detects or installs Pocket TTS (docs/ADR_WINDOWS_PORT.md section 2.10) for
# install.ps1 -- the dev/from-source counterpart to setup_deskmate.ps1's own
# Pocket TTS wiring. English only here (one [voice.tts.remote.pocket]
# instance); setup_deskmate.ps1's own $PocketLanguageTable covers more
# languages, for the packaged installer's wizard, which this script has no
# equivalent of. Dot-sourced by install.ps1; defines functions only, no side
# effects of its own.
#
# tts-serve's own server script and tts-engine-common source aren't checked
# into this repo -- they come from a separate GitHub project
# (github.com/scorbo2/tts-serve), pinned by exact version and verified by
# SHA256, same discipline as every other pinned download in this project.
# build_installer.ps1 fetches this identical tarball once, at release-build
# time, into the packaged installer's own stage directory; this script
# fetches it directly, at install.ps1 run time, into
# %LOCALAPPDATA%\deskmate\tools\pocket_tts instead, since install.ps1 has no
# separate stage/build step of its own. Installing pocket-tts/PyTorch
# themselves is still setup_pocket_python.ps1's job either way -- see that
# script's own header for why those live in a dedicated venv, not here.

$TtsServeVersion = "1.6"
$TtsServeSha256 = "854e3510de3bbe9d3e56c87ebb92ce42854a061ece69142ddc8cf04f230e5b5c"
$TtsServeUrl = "https://github.com/scorbo2/tts-serve/archive/refs/tags/$TtsServeVersion.tar.gz"

function Find-DeskmatePocketTts {
    # Silent on a hit: the staged server script, a working dedicated venv,
    # and the deskmate-pocket-tts scheduled task must all already exist --
    # anything less (e.g. a half-finished prior run) is treated as "not set
    # up yet", so install.ps1's own y/N prompt offers to finish it instead
    # of silently leaving Pocket half-wired.
    $installRoot = Join-Path $env:LOCALAPPDATA "deskmate"
    $server = Join-Path $installRoot "tools\pocket_tts\server_pocketTTS.py"
    $venvPython = Join-Path $env:LOCALAPPDATA "deskmate\pocket-venv\Scripts\python.exe"
    if (-not (Test-Path $server)) { return $null }
    if (-not (Test-Path $venvPython)) { return $null }
    try {
        & $venvPython --version *> $null
        if ($LASTEXITCODE -ne 0) { return $null }
    }
    catch {
        return $null
    }
    if (-not (Get-ScheduledTask -TaskName "deskmate-pocket-tts" -ErrorAction SilentlyContinue)) { return $null }
    return @{ PythonExe = $venvPython; Server = $server }
}

function Install-DeskmatePocketTts {
    # Never throws: every failure (no internet, a hash mismatch, a failed
    # extract, a failed Ensure-PocketPython) is caught and reported as
    # $null, matching Install-DeskmateQtKit/Install-DeskmateRhubarb's own
    # "fall back to not available this run" contract in
    # overlay_toolchain_probe.ps1 -- install.ps1 treats Pocket TTS as
    # optional (Piper remains the offline fallback), never as a reason to
    # fail the whole install.
    try {
        $installRoot = Join-Path $env:LOCALAPPDATA "deskmate"
        $cacheDir = Join-Path $installRoot "cache"
        New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null

        $tarball = Join-Path $cacheDir "tts-serve-$TtsServeVersion.tar.gz"
        $needsDownload = $true
        if (Test-Path $tarball) {
            $existing = (Get-FileHash $tarball -Algorithm SHA256).Hash
            if ($existing -ieq $TtsServeSha256) { $needsDownload = $false }
        }
        if ($needsDownload) {
            # Write-Host, not Write-Output: install.ps1 captures this
            # function's own return value into a variable ($PocketTts =
            # Install-DeskmatePocketTts) -- see setup_pocket_python.ps1's
            # own comment on the identical bug this caused there, confirmed
            # live, for the same reason.
            Write-Host "-- downloading tts-serve $TtsServeVersion (Pocket TTS's server script)"
            Invoke-WebRequest -Uri $TtsServeUrl -OutFile $tarball
            $actual = (Get-FileHash $tarball -Algorithm SHA256).Hash
            if ($actual -ine $TtsServeSha256) {
                Remove-Item $tarball -Force -ErrorAction SilentlyContinue
                throw "hash mismatch for $TtsServeUrl`: expected $TtsServeSha256, got $actual"
            }
        }

        $extractDir = Join-Path $cacheDir "tts-serve-$TtsServeVersion"
        if (Test-Path $extractDir) { Remove-Item -Recurse -Force $extractDir }
        & "$env:WINDIR\System32\tar.exe" -xzf $tarball -C $cacheDir
        if ($LASTEXITCODE -ne 0) { throw "extracting $tarball failed" }

        $pocketDir = Join-Path $installRoot "tools\pocket_tts"
        New-Item -ItemType Directory -Force -Path $pocketDir | Out-Null
        Copy-Item (Join-Path $extractDir "impl\server_pocketTTS.py") $pocketDir -Force
        Copy-Item (Join-Path $extractDir "tts-engine-common") (Join-Path $pocketDir "tts-engine-common-src") -Recurse -Force
        Copy-Item (Join-Path $extractDir "LICENSE") (Join-Path $pocketDir "LICENSE-tts-serve.txt") -Force

        . (Join-Path $PSScriptRoot "setup_pocket_python.ps1")
        $pocketPython = Ensure-PocketPython -InstallRoot $installRoot
        if (-not $pocketPython) { return $null }
        return @{ PythonExe = $pocketPython; Server = (Join-Path $pocketDir "server_pocketTTS.py") }
    }
    catch {
        Write-Warning "Pocket TTS setup failed ($($_.Exception.Message)); continuing without it. Piper remains the offline fallback."
        return $null
    }
}
