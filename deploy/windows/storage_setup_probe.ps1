# Asks for storage.workspace_dir/deploy_dir/backup_dir (config.example.toml's
# own "/path/to/..." placeholders -- brain/config.py's check_storage_dirs_are_real()
# refuses to start against those unedited) and writes real answers into
# config.toml, then builds the project's own venv there by running
# deploy/sync_pip.sh. Dot-sourced by install.ps1, same pattern as
# hotkey_probe.ps1 and llm_setup_probe.ps1 -- functions only, no side
# effects until called.
#
# Why this exists: install.ps1 used to just copy config.example.toml
# verbatim and print "edit storage.workspace_dir/deploy_dir before running
# the daemon" (brain/config.py's own check_storage_dirs_are_real()
# docstring used to describe exactly that). That leaves a from-scratch
# install non-functional until someone edits a config file and separately
# remembers to run deploy/sync_pip.sh by hand -- not "clone the repo, run
# install.ps1, it works" for someone who isn't a developer. This asks once,
# like install.ps1 already does for hotkeys and the LLM endpoint.
#
# Status lines inside Set-DeskmateStoragePaths/Install-DeskmateVenv (both
# `return` a real value install.ps1 assigns, e.g. `$QtKit = ...`) use
# Write-Host, not this project's usual Write-Output: every uncaptured
# Write-Output inside a function becomes part of *its* return value too,
# confirmed live elsewhere in this project (overlay_toolchain_probe.ps1's
# own header tells that story) -- Write-Host goes straight to the console
# and is never captured this way.
#
# The same pollution happens with Install-DeskmateVenv's own `&
# $bashExe deploy/sync_pip.sh ...` call if it's left unredirected: bash's
# stdout flows into the function's return stream the same way an
# uncaptured Write-Output would, and a non-empty collection is always
# truthy in `if (...)` no matter what it contains -- confirmed live, this
# hid a real sync_pip.sh failure behind what looked like success, and hid
# its own progress output at the same time, since it was being consumed by
# the `if (Install-DeskmateVenv ...)` condition instead of reaching the
# console. Piped through `Out-Host` instead: shows the build's progress
# live and stops it from leaking into the return value.

function Select-DeskmateFolderGui {
    # Opens a native folder-browser dialog. Returns $null, not a throw, if
    # Windows Forms can't be loaded, the dialog can't be shown (e.g. a
    # non-interactive/remote session with no desktop), or the user
    # cancels -- callers fall back to a typed path on $null. Needs the STA
    # apartment powershell.exe (Windows PowerShell) runs by default.
    param([string]$Description = "Choose a folder")
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = $Description
        $dialog.ShowNewFolderButton = $true
        if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
            return $dialog.SelectedPath
        }
        return $null
    }
    catch {
        return $null
    }
}

function Read-DeskmateStoragePath {
    # Enter accepts $Default (or, with -Optional, leaves it blank); typing
    # 'b' opens the folder browser above; anything else is taken as a path
    # literally. Loops only on an empty/cancelled browse pick, never on an
    # unusual-looking typed path -- this never second-guesses a path
    # someone typed on purpose.
    #
    # $Default is deliberately not [Parameter(Mandatory)]: PowerShell
    # rejects an explicitly-passed empty string for a Mandatory string
    # parameter, not just a missing one (confirmed live) -- and the
    # backup-dir call below passes -Default "" on purpose, to mean "no
    # default, blank is fine".
    param(
        [Parameter(Mandatory)][string]$Label,
        [string]$Default = "",
        [switch]$Optional
    )
    $hint = if ($Optional) { "blank to skip, 'b' to browse" } else { "Enter for $Default, 'b' to browse" }
    while ($true) {
        $answer = Read-Host "   $Label ($hint)"
        if ($answer -match '^[Bb]$') {
            $picked = Select-DeskmateFolderGui -Description "Choose a folder for $Label"
            if ($picked) { return $picked }
            Write-Warning "no folder browser available (or nothing picked) -- type a path instead, or press Enter for the default."
            continue
        }
        if (-not $answer) { return $(if ($Optional) { "" } else { $Default }) }
        return $answer
    }
}

function Set-DeskmateStoragePaths {
    # Only called against a freshly-seeded config.toml (install.ps1's own
    # "config already exists, leaving it alone" rule still applies to
    # everything else) -- replaces config.example.toml's own three
    # "/path/to/..." placeholder lines verbatim, so this breaks loudly
    # (the -replace finds nothing, nothing changes) if that file's wording
    # ever changes, rather than silently writing a second, conflicting
    # [storage] table.
    param([Parameter(Mandatory)][string]$ConfigFile)

    $DefaultWorkspace = Join-Path $env:LOCALAPPDATA "deskmate\workspace"
    $DefaultDeploy = Join-Path $env:LOCALAPPDATA "deskmate\deploy"

    Write-Host ""
    Write-Host "-- Storage (required): where the brain's own venv and build scratch go"
    Write-Host "   (workspace_dir), and where your personalities/memories/assets live (deploy_dir)."
    Write-Host "   These should be two different, real folders -- not the placeholders in"
    Write-Host "   config.example.toml, which the daemon refuses to start against."
    $WorkspaceDir = Read-DeskmateStoragePath -Label "Workspace dir (venv, build scratch)" -Default $DefaultWorkspace
    $DeployDir = Read-DeskmateStoragePath -Label "Deploy dir (personalities, memories, assets)" -Default $DefaultDeploy

    Write-Host ""
    Write-Host "-- Backup dir (optional): a DIFFERENT disk or network share to mirror deploy_dir"
    Write-Host "   onto daily. Blank falls back to a same-disk default and a warning on every"
    Write-Host "   backup run (docs/SPEC_RESOURCE_SIDECAR.md's sibling, deploy/backup_state.ps1)."
    $BackupDir = Read-DeskmateStoragePath -Label "Backup dir" -Default "" -Optional

    foreach ($d in @($WorkspaceDir, $DeployDir)) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
    if ($BackupDir) { New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null }

    $content = Get-Content $ConfigFile -Raw
    $content = $content -replace [regex]::Escape('workspace_dir = "/path/to/fast/local/scratch/agent"'), "workspace_dir = `"$($WorkspaceDir -replace '\\', '/')`""
    $content = $content -replace [regex]::Escape('deploy_dir = "/path/to/deploy/storage/agent"'), "deploy_dir = `"$($DeployDir -replace '\\', '/')`""
    if ($BackupDir) {
        $content = $content -replace [regex]::Escape('backup_dir = "/path/to/another/disk/agent_state_backup"'), "backup_dir = `"$($BackupDir -replace '\\', '/')`""
    }
    # BOM-less UTF8Encoding, not Set-Content: confirmed live, Windows
    # PowerShell 5.1's Set-Content defaults to the system ANSI codepage,
    # which silently mangled config.example.toml's own real em-dash into
    # one invalid byte, and brain/config.py's UTF-8 reader then refused
    # the file outright. Plain `-Encoding utf8` isn't the fix either: on
    # this PowerShell version it prepends a UTF-8 BOM, which Python's
    # tomllib also rejects (confirmed live too) -- TOML files must have
    # neither a wrong encoding nor a BOM.
    [System.IO.File]::WriteAllText($ConfigFile, $content, [System.Text.UTF8Encoding]::new($false))
    $writtenKeys = if ($BackupDir) { "workspace_dir/deploy_dir/backup_dir" } else { "workspace_dir/deploy_dir" }
    Write-Host "-- wrote storage.$writtenKeys to $ConfigFile"

    return @{ WorkspaceDir = $WorkspaceDir; DeployDir = $DeployDir }
}

function Find-DeskmateGitBash {
    # Never trusts a bare `Get-Command bash` -- confirmed live on a real
    # machine that it resolves to WSL's own shim at
    # C:\WINDOWS\system32\bash.exe (System32 wins the PATH race ahead of
    # Git's own bin dir whenever WSL is installed too, which is common).
    # That runs sync_pip.sh inside WSL's entirely different filesystem and
    # Python, not this one -- silently wrong, not just "not found". Looks
    # for Git for Windows' own bash.exe specifically: its installer's own
    # registry key first, then wherever git.exe itself resolves to, then
    # the common fixed install locations.
    $roots = @()
    foreach ($key in @("HKLM:\SOFTWARE\GitForWindows", "HKCU:\SOFTWARE\GitForWindows")) {
        if (Test-Path $key) {
            $installPath = (Get-ItemProperty $key -ErrorAction SilentlyContinue).InstallPath
            if ($installPath) { $roots += $installPath }
        }
    }
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd) {
        # git.exe sits at <GitRoot>\cmd\git.exe or <GitRoot>\bin\git.exe either way.
        $roots += (Split-Path (Split-Path $gitCmd.Source -Parent) -Parent)
    }
    $roots += @("C:\Program Files\Git", "C:\Program Files (x86)\Git", (Join-Path $env:LOCALAPPDATA "Programs\Git"))
    foreach ($root in ($roots | Select-Object -Unique)) {
        $candidate = Join-Path $root "bin\bash.exe"
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

function Find-DeskmateCandidatePythons {
    # Pythons to try building the venv with, newest first -- via the `py`
    # launcher's own -0p listing, not a guessed install location. On a
    # machine with several Python versions side by side (common on
    # Windows: a python.org install, the Microsoft Store alias, this
    # project's own pinned Pocket Python), bare "python3"/"python", and
    # even `py` itself with no version given, all resolve to whichever is
    # newest -- confirmed live to be a real problem: the newest installed
    # version here had no onnxruntime wheel built for it at all yet,
    # failing deskmate-brain's whole dependency resolution. Rather than
    # this function (or sync_pip.sh) hardcoding which version is "too
    # new" -- that changes every time a new Python ships and would need
    # updating forever -- Install-DeskmateVenv just tries each candidate
    # in turn and keeps the first one that actually gets through pip.
    #
    # The `py` launcher is optional (a python.org install can leave it out,
    # and the one this project provisions for Pocket TTS does), so installs are
    # also read straight from the registry where python.org-style installs
    # register themselves (PEP 514). Without that, a machine whose only
    # `python` is too new, with an older one installed beside it and no
    # launcher, had no fallback at all: the brain's dependencies have no
    # wheels for the newest Python for a while after it ships (onnxruntime,
    # for one), and the venv build failed with nothing else to try.
    $candidates = @()
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $lines = & $pyLauncher.Source -0p 2>$null
        $candidates += foreach ($line in $lines) {
            if ($line -match '^\s*-V:(\d+)\.(\d+)(?:\[-?\d*\])?\s+(.+?)\s*$') {
                $path = $Matches[3].Trim()
                if (Test-Path $path) {
                    [PSCustomObject]@{ Version = [version]"$($Matches[1]).$($Matches[2])"; Path = $path }
                }
            }
        }
    }
    foreach ($root in @(
            "HKCU:\Software\Python\PythonCore",
            "HKLM:\Software\Python\PythonCore",
            "HKLM:\Software\WOW6432Node\Python\PythonCore"
        )) {
        if (-not (Test-Path $root)) { continue }
        foreach ($key in Get-ChildItem $root -ErrorAction SilentlyContinue) {
            # "3.14", or "3.14-32" for a 32-bit install, which is skipped.
            $verMatch = [regex]::Match($key.PSChildName, '^(\d+)\.(\d+)$')
            if (-not $verMatch.Success) { continue }
            $ipKey = Join-Path $key.PSPath "InstallPath"
            if (-not (Test-Path $ipKey)) { continue }
            $dir = (Get-Item $ipKey).GetValue("")
            if (-not $dir) { continue }
            $exe = Join-Path $dir "python.exe"
            if (Test-Path $exe) {
                $candidates += [PSCustomObject]@{ Version = [version]"$($verMatch.Groups[1].Value).$($verMatch.Groups[2].Value)"; Path = $exe }
            }
        }
    }
    # pyproject.toml's requires-python is >=3.11; one path once, whichever
    # source listed it first.
    $seen = @{}
    $unique = foreach ($c in ($candidates | Where-Object { $_ } | Sort-Object Version -Descending)) {
        if ($c.Version -lt [version]"3.11") { continue }
        $k = $c.Path.ToLowerInvariant()
        if ($seen.ContainsKey($k)) { continue }
        $seen[$k] = $true
        $c
    }
    return @($unique)
}

function Install-DeskmateVenv {
    # Builds the real venv at storage.workspace_dir by running
    # deploy/sync_pip.sh -- a bash script -- rather than reimplementing its
    # venv-creation/pip-install logic a second time here in PowerShell;
    # README.md already documents "run from Git Bash on Windows too" as
    # the supported way to run it. $env:DESKMATE_CONFIG_FILE is set first
    # so bash resolves the exact same config.toml this PowerShell session
    # is using -- sync_pip.sh's own bash-side default
    # ($HOME/.config/deskmate/config.toml) does not match this project's
    # Windows config location otherwise.
    #
    # Tries each of Find-DeskmateCandidatePythons' versions in turn, via
    # sync_pip.sh's own DESKMATE_VENV_PYTHON override, newest first,
    # wiping any half-built venv from a failed attempt before the next --
    # a resolution-impossible pip error on the newest version doesn't mean
    # the project is broken, just that this one machine's newest Python
    # isn't supported by every dependency's binary wheels yet. Falls back
    # to letting sync_pip.sh pick its own bare "python3" if the `py`
    # launcher isn't installed at all.
    #
    # Returns $true/$false, never throws: a missing Git Bash or a failed
    # install on every candidate is reported and left for
    # Set-DeskmateLocalLLM's own Test-DeskmateBrainImportable check to
    # catch (with a clear, actionable error) rather than duplicated here.
    param(
        [Parameter(Mandatory)][string]$RepoRoot,
        [Parameter(Mandatory)][string]$ConfigFile,
        [Parameter(Mandatory)][string]$WorkspaceDir
    )
    $bashExe = Find-DeskmateGitBash
    if (-not $bashExe) {
        Write-Warning "Git Bash not found (installed alongside Git for Windows) -- can't build the venv automatically. Run it yourself: bash deploy/sync_pip.sh -e '.[dev,voice]'"
        return $false
    }
    $venvDir = Join-Path $WorkspaceDir ".venv"
    $candidates = Find-DeskmateCandidatePythons
    if ($candidates.Count -eq 0) {
        Write-Host "-- no 'py' launcher found; letting sync_pip.sh pick its own python3"
        $candidates = @($null)
    }
    $PriorConfigFileEnv = $env:DESKMATE_CONFIG_FILE
    $PriorVenvPythonEnv = $env:DESKMATE_VENV_PYTHON
    $env:DESKMATE_CONFIG_FILE = $ConfigFile
    Push-Location $RepoRoot
    try {
        foreach ($candidate in $candidates) {
            if (Test-Path $venvDir) { Remove-Item -Recurse -Force $venvDir -ErrorAction SilentlyContinue }
            if ($candidate) {
                Write-Host "-- building the project venv with Python $($candidate.Version) ($($candidate.Path)): $bashExe deploy/sync_pip.sh -e '.[dev,voice]' (several minutes the first time)"
                $env:DESKMATE_VENV_PYTHON = $candidate.Path -replace '\\', '/'
            }
            else {
                Write-Host "-- building the project venv: $bashExe deploy/sync_pip.sh -e '.[dev,voice]' (several minutes the first time)"
                $env:DESKMATE_VENV_PYTHON = $null
            }
            & $bashExe "deploy/sync_pip.sh" "-e" ".[dev,voice]" | Out-Host
            if ($LASTEXITCODE -eq 0) { return $true }
            Write-Warning "sync_pip.sh failed with this Python -- trying the next installed version, if any."
        }
        return $false
    }
    finally {
        Pop-Location
        $env:DESKMATE_CONFIG_FILE = $PriorConfigFileEnv
        $env:DESKMATE_VENV_PYTHON = $PriorVenvPythonEnv
    }
}
