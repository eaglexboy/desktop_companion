# Provisions a Python environment for Pocket TTS alone, at install time, on the end
# user's own machine -- docs/ADR_WINDOWS_PORT.md section 2.10. Dot-sourced by
# setup_deskmate.ps1; defines functions only, no side effects of its own.
#
# Why this exists: Pocket TTS needs PyTorch (~550MB) plus pocket-tts/av/sympy, which
# used to be baked into every installer's own bundled Python unconditionally -- even
# for someone who declines Pocket TTS in the wizard. The brain daemon and overlay
# never need any of this (Pocket already runs as its own separate process, talked to
# only over HTTP, exactly like any other [voice.tts.remote.*] entry) -- so none of it
# belongs in the one Python every install carries. Instead, only when Pocket TTS is
# actually wanted, this script finds or installs a real Python and builds one small,
# dedicated venv for Pocket's own packages, pip-installed live from the real indexes.
#
# This needs internet access and can take a few minutes; every failure path returns
# $null rather than throwing, so a caller (setup_deskmate.ps1) can fall back to "Pocket
# TTS not available this run, Piper remains the offline fallback" instead of failing
# the whole install over it.
#
# Python's own ceiling, not an arbitrary choice: pocket-tts 4.0.1 itself declares
# `requires-python = "<3.15,>=3.10"` on PyPI (refuses 3.15+ outright), and onnxruntime/
# torch/ctranslate2 all stop publishing Windows wheels past cp314 as of this writing --
# three independent constraints that agree on the same ceiling. 3.14.11 (the newest
# patch of the newest version still inside that ceiling, as of this writing) is what
# gets installed when nothing suitable is already present; 3.11 (this project's own
# floor, pyproject.toml's `requires-python`) is the oldest accepted when reusing an
# existing install.

$PocketPythonVersion = "3.14.11"
# Obtained by downloading the real file and hashing it (this project's usual
# discipline for every pinned third-party download) -- python.org's FTP listing
# publishes a GPG signature and a SPDX file for this release, not a plain SHA256,
# so there is no second published hash to cross-check against; this one detects a
# changed file at the same URL, which is what it is for.
$PocketPythonSha256 = "6151191bc5710e215e92edd214056313415330105e563c8028b78054539dabae"
$PocketPythonUrl = "https://www.python.org/ftp/python/$PocketPythonVersion/python-$PocketPythonVersion-amd64.exe"

# Pinned on PyPI (not a SHA256 download -- pip itself verifies these from PyPI's
# own index metadata): build_installer.ps1 no longer installs these itself -- this
# script does, at install time, into Pocket's own dedicated venv instead of the
# shared embeddable runtime.
$PocketTtsSpec = "pocket-tts==4.0.1"
$LoguruSpec = "loguru==0.8.0"
# pocket-tts 4.0.1 only requires tokenizers>=0.21, with no upper bound, and
# tokenizers 1.0 removed Tokenizer.get_vocab_size(), which pocket-tts calls at
# startup (AttributeError, the server never comes up). Stay on 0.x until
# pocket-tts supports 1.x.
$TokenizersSpec = "tokenizers>=0.21,<1"
$TorchExtraIndex = "https://download.pytorch.org/whl/cpu"

function Get-PocketCandidatePythons {
    # Every place a python.org-style per-user or per-machine install registers
    # itself (PEP 514): HKCU for a per-user install (InstallAllUsers=0, what this
    # project's own per-user install uses and the only kind it ever creates
    # itself), HKLM and its WOW6432Node mirror for an all-users one someone else
    # may have. Registry lookup, not `py -0p`, so this works even when the `py`
    # launcher itself was never installed (Include_launcher=0 is this script's
    # own default for a Python it provisions, see Install-DeskmatePython).
    $found = @()
    foreach ($root in @(
            "HKCU:\Software\Python\PythonCore",
            "HKLM:\Software\Python\PythonCore",
            "HKLM:\Software\WOW6432Node\Python\PythonCore"
        )) {
        if (-not (Test-Path $root)) { continue }
        Get-ChildItem $root -ErrorAction SilentlyContinue | ForEach-Object {
            $bareVer = $_.PSChildName -replace "-32$", "" -replace "-64$", "" -replace "-arm64$", ""
            if ($bareVer -notmatch "^3\.(1[1-4])$") { return }
            $ipKey = Join-Path $_.PSPath "InstallPath"
            if (-not (Test-Path $ipKey)) { return }
            $dir = (Get-ItemProperty $ipKey -ErrorAction SilentlyContinue).'(default)'
            if (-not $dir) { return }
            $exe = Join-Path $dir "python.exe"
            if (Test-Path $exe) {
                $found += [PSCustomObject]@{ Version = [double]$bareVer; Path = $exe }
            }
        }
    }
    return $found
}

function Find-SuitablePython {
    # Highest already-installed version first (closest to the real ceiling above),
    # each one actually run (not just "the registry says it is here") before being
    # trusted -- a stale registry entry pointing at a since-removed install is a
    # real possibility this project has already hit once this session (an
    # unrelated BIOS/virtualization check), not a hypothetical to skip guarding.
    $candidates = Get-PocketCandidatePythons | Sort-Object Version -Descending
    foreach ($c in $candidates) {
        try {
            $verOut = & $c.Path --version 2>&1
            if ($LASTEXITCODE -eq 0 -and $verOut -match "Python 3\.(1[1-4])\.") {
                return $c.Path
            }
        }
        catch {
            continue
        }
    }
    return $null
}

function Remove-StalePythonRegistration {
    # The Python installer is idempotent per version: if "Python <version>"
    # is still registered as installed (typically because its folder was
    # deleted by hand, or an earlier uninstall left the entry behind) it
    # exits 0 and installs nothing, so there is no python.exe and no error.
    # Removes that leftover entry, and returns $true only if it ran an
    # uninstall. Refuses (returns $false) whenever the version's own
    # PythonCore registration points at a python.exe that exists: that is
    # a working Python of the user's, not a leftover, and removing it would
    # be wrong. Also refuses unless exactly one entry matches.
    param([Parameter(Mandatory)][string]$Version)
    $mm = ($Version -split '\.')[0..1] -join '.'
    $installPathKey = "HKCU:\Software\Python\PythonCore\$mm\InstallPath"
    if (Test-Path $installPathKey) {
        $registered = (Get-Item $installPathKey).GetValue("")
        if ($registered -and (Test-Path (Join-Path $registered "python.exe"))) { return $false }
    }
    $entries = @(Get-ChildItem "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall" -ErrorAction SilentlyContinue |
        ForEach-Object { Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue } |
        Where-Object { $_.DisplayName -like "Python $Version*" -and $_.QuietUninstallString })
    if ($entries.Count -ne 1) { return $false }
    if ($entries[0].QuietUninstallString -notmatch '^"([^"]+)"\s*(.*)$') { return $false }
    $uninstallExe = $Matches[1]
    $uninstallArgs = @($Matches[2] -split '\s+' | Where-Object { $_ })
    if ($uninstallArgs.Count -eq 0) { $uninstallArgs = @("/uninstall", "/quiet") }
    Write-Host "-- Python $Version is still registered as installed, but its files are gone; removing the stale entry first"
    try {
        $proc = Start-Process -FilePath $uninstallExe -ArgumentList $uninstallArgs -Wait -PassThru
        return ($proc.ExitCode -eq 0)
    }
    catch { return $false }
}

function Install-DeskmatePython {
    param([Parameter(Mandatory)][string]$CacheDir)
    $installer = Join-Path $CacheDir "python-$PocketPythonVersion-amd64.exe"
    $needsDownload = $true
    if (Test-Path $installer) {
        $existingHash = (Get-FileHash $installer -Algorithm SHA256).Hash
        if ($existingHash -ieq $PocketPythonSha256) { $needsDownload = $false }
    }
    if ($needsDownload) {
        # Write-Host, not Write-Output: every caller up the chain (Ensure-
        # PocketPython, Install-DeskmatePocketTts) captures this function's
        # own return value into a variable ($exe = ...) -- Write-Output text
        # joins straight into that captured value instead of just printing,
        # confirmed live: it corrupted the deskmate-pocket-tts scheduled
        # task's own baked-in python.exe path with this exact progress text,
        # concatenated, so Task Scheduler tried to execute the sentence
        # itself as a command and the task died instantly.
        Write-Host "-- downloading Python $PocketPythonVersion for Pocket TTS (not bundled -- see setup_pocket_python.ps1)"
        Invoke-WebRequest -Uri $PocketPythonUrl -OutFile $installer
        $actual = (Get-FileHash $installer -Algorithm SHA256).Hash
        if ($actual -ine $PocketPythonSha256) {
            Remove-Item $installer -Force -ErrorAction SilentlyContinue
            throw "hash mismatch for $PocketPythonUrl`: expected $PocketPythonSha256, got $actual"
        }
    }
    # A dedicated TargetDir, never shared with anything else on this machine --
    # not found by Get-PocketCandidatePythons either (that only looks at the
    # registry's own PythonCore keys, which InstallAllUsers=0 still writes under
    # HKCU, so a *second* run of this function would in fact find this one and
    # skip reinstalling; the Test-Path check below is what actually makes this
    # function itself idempotent on repeat runs, belt-and-suspenders).
    $targetDir = Join-Path $env:LOCALAPPDATA "Programs\deskmate-python314"
    $exe = Join-Path $targetDir "python.exe"
    if (-not (Test-Path $exe)) {
        Write-Host "-- installing Python $PocketPythonVersion (per-user, no administrator rights, for Pocket TTS only) to $targetDir"
        $installArgs = @(
            "/quiet", "InstallAllUsers=0", "PrependPath=0", "Include_launcher=0",
            "Include_test=0", "Include_doc=0", "Include_tcltk=0", "Include_pip=1",
            "TargetDir=`"$targetDir`""
        )
        $proc = Start-Process -FilePath $installer -ArgumentList $installArgs -Wait -PassThru
        if ($proc.ExitCode -ne 0) {
            throw "the Python $PocketPythonVersion installer exited with code $($proc.ExitCode)"
        }
        if (-not (Test-Path $exe) -and (Remove-StalePythonRegistration -Version $PocketPythonVersion)) {
            $proc = Start-Process -FilePath $installer -ArgumentList $installArgs -Wait -PassThru
            if ($proc.ExitCode -ne 0) {
                throw "the Python $PocketPythonVersion installer exited with code $($proc.ExitCode)"
            }
        }
    }
    if (-not (Test-Path $exe)) {
        throw "Python $PocketPythonVersion install did not produce $exe. If Settings > Apps lists 'Python $PocketPythonVersion (64-bit)', uninstall it there and re-run this script; the installer does nothing while that entry exists."
    }
    return $exe
}

function Initialize-PocketVenv {
    param(
        [Parameter(Mandatory)][string]$BasePythonExe,
        [Parameter(Mandatory)][string]$VenvDir,
        [Parameter(Mandatory)][string]$TtsEngineCommonSrc
    )
    $venvPython = Join-Path $VenvDir "Scripts\python.exe"
    if (Test-Path $venvPython) {
        $ok = $false
        try {
            & $venvPython --version *> $null
            $ok = ($LASTEXITCODE -eq 0)
        }
        catch { $ok = $false }
        if ($ok) {
            # A venv built before the tokenizers pin existed has tokenizers 1.x
            # and a Pocket server that cannot start; pip makes this a no-op when
            # the version is already right.
            & $venvPython -m pip install --no-warn-script-location --quiet $TokenizersSpec
            return $venvPython
        }
        Write-Host "-- the existing Pocket TTS venv at $VenvDir looks broken; rebuilding it"
        Remove-Item -Recurse -Force $VenvDir -ErrorAction SilentlyContinue
    }
    Write-Host "-- creating Pocket TTS's own Python environment at $VenvDir"
    & $BasePythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { return $null }
    # tts-engine-common's own pyproject.toml makes numpy/soundfile an optional
    # `audio` extra, on the explicit (and, for this venv, wrong) assumption
    # that "servers install soundfile anyway" -- true only in the old shared-
    # runtime world, where deskmate-brain's own pyproject.toml already
    # required soundfile for everyone. This venv has no such sibling
    # package, so the extra has to be asked for directly, or
    # server_pocketTTS.py's own `import soundfile as sf` fails at startup
    # (caught live: a real `ModuleNotFoundError` from a real run of this
    # exact venv before this line was added).
    & $venvPython -m pip install --no-warn-script-location --quiet "$TtsEngineCommonSrc[audio]"
    if ($LASTEXITCODE -ne 0) { return $null }
    Write-Host "-- installing $PocketTtsSpec (CPU-only PyTorch build, avoids several GB of CUDA wheels)"
    & $venvPython -m pip install --no-warn-script-location --quiet $LoguruSpec $PocketTtsSpec $TokenizersSpec --extra-index-url $TorchExtraIndex
    if ($LASTEXITCODE -ne 0) { return $null }
    return $venvPython
}

function Ensure-PocketPython {
    # Top-level entry point: find-or-install a base Python, then find-or-build
    # Pocket's own venv from it. Never throws -- every failure (no internet, a
    # hash mismatch, a failed install, a failed pip install) is caught here and
    # reported as $null, so the caller can fall back to "not available this
    # run" instead of failing the whole install over Pocket TTS specifically.
    param([Parameter(Mandatory)][string]$InstallRoot)
    $venvDir = Join-Path $env:LOCALAPPDATA "deskmate\pocket-venv"
    $venvPython = Join-Path $venvDir "Scripts\python.exe"
    # Checked again here, before any detection or network work at all: an
    # upgrade whose venv already exists and works should cost nothing extra,
    # not even the registry scan Find-SuitablePython would otherwise do.
    if (Test-Path $venvPython) {
        try {
            & $venvPython --version *> $null
            if ($LASTEXITCODE -eq 0) { return $venvPython }
        }
        catch {}
    }
    $ttsEngineCommonSrc = Join-Path $InstallRoot "tools\pocket_tts\tts-engine-common-src"
    try {
        $base = Find-SuitablePython
        if ($base) {
            Write-Host "-- found a suitable existing Python for Pocket TTS: $base"
        }
        else {
            $cacheDir = Join-Path $env:LOCALAPPDATA "deskmate\cache"
            New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
            $base = Install-DeskmatePython -CacheDir $cacheDir
        }
        return Initialize-PocketVenv -BasePythonExe $base -VenvDir $venvDir -TtsEngineCommonSrc $ttsEngineCommonSrc
    }
    catch {
        Write-Warning "Pocket TTS setup failed ($($_.Exception.Message)); continuing without it. Piper remains the offline fallback."
        return $null
    }
}
