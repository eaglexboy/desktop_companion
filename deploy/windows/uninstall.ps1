# Undoes install.ps1: unregisters the Scheduled Tasks it registers,
# removes %LOCALAPPDATA%\deskmate (config.toml, auth_token, the seeded
# venv, logs, this project's own managed Qt/MinGW/Ninja toolchain,
# Rhubarb download, Pocket TTS's own venv + staged tts-serve source, and
# the local resource sidecar's own config + persisted client token --
# see overlay_toolchain_probe.ps1/pocket_tts_probe.ps1/
# resources_sidecar_probe.ps1), the configured
# storage.workspace_dir/deploy_dir wherever they actually point (read from
# config.toml before anything is deleted, since they don't have to be
# under %LOCALAPPDATA%\deskmate), and the dev overlay build
# (overlay\build_win) inside this repo, since install.ps1 now builds that
# too.
#
# backup_state.ps1's own backup target (storage.backup_dir, same
# resolution order as that script) often ends up nested inside one of the
# directories above -- the whole point of a backup is to survive a bad
# delete, so this script detects that case specifically and asks first,
# rather than silently taking the backup down with everything else.
#
# Pocket TTS's own per-user Python (%LOCALAPPDATA%\Programs\deskmate-python314,
# installed by setup_pocket_python.ps1 only when no suitable Python was
# found) is removed through the Python installer's own uninstall entry, not
# by deleting the folder, so Windows' installed-apps list is left clean.
#
# Does NOT touch anything install.ps1 itself did not create: a manually
# installed Qt kit at C:\Qt is left alone (Find-DeskmateQtKit in
# overlay_toolchain_probe.ps1 checks there first, which is why re-running
# install.ps1 after this will still find it and skip the aqtinstall
# download path, unless you move C:\Qt aside yourself too). Also leaves
# Blender, any system-wide Piper, git, and this checkout itself alone.
#
# Safely re-runnable: every removal checks before acting, same rule as
# install.ps1's own "safe to re-run".
#
# Needs the STA apartment powershell.exe (Windows PowerShell) runs by
# default, for the backup folder-browser dialog below -- `pwsh` (PowerShell
# 7+) would need an explicit `-sta` flag, same as every other script in
# this project that assumes powershell.exe.
#
# Usage: powershell -File deploy\windows\uninstall.ps1 [-Force]
#   -Force skips every prompt (for scripted/repeated testing): a detected
#   backup is left in place (temporarily relocated during the wipe, then
#   moved back) rather than asking what to do with it.

param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ConfigDir = Join-Path $env:LOCALAPPDATA "deskmate"
$ConfigFile = $env:DESKMATE_CONFIG_FILE
if (-not $ConfigFile) { $ConfigFile = Join-Path $ConfigDir "config.toml" }
$OverlayBuildDir = Join-Path $RepoRoot "overlay\build_win"

$TaskNames = @("deskmate-brain", "deskmate-status", "deskmate-overlay", "deskmate-resources-agent", "deskmate-backup", "deskmate-pocket-tts")

# Reads storage.workspace_dir/deploy_dir/backup_dir the same way
# install.ps1's own Get-ConfigValue does (a temp .py file, not a -c string
# -- see that script's own header for why), so each one still gets found
# and handled correctly wherever it actually points, not just assumed to
# be under %LOCALAPPDATA%\deskmate.
$ConfigValueScript = Join-Path $env:TEMP "deskmate_uninstall_config_value.py"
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
    # Returns "" (not an error) if the file or key doesn't exist, or
    # config.toml can't be parsed at all (e.g. corrupted/non-UTF-8) -- a
    # half-finished install.ps1 run is exactly when this script gets run.
    if (-not (Test-Path $ConfigFile)) { return "" }
    # `2>$null` alone does NOT suppress a native command's stderr while
    # $ErrorActionPreference = "Stop" (set at this script's top) --
    # confirmed live: a real python traceback (e.g. from a config.toml it
    # can't decode) still becomes a terminating NativeCommandError before
    # the redirection discards it. Swapping to "Continue" just for this
    # call is what actually makes `2>$null` work as it looks like it should.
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

function Remove-DeskmateItemWithRetry {
    # Stop-ScheduledTask (used below) only signals the stop and returns
    # immediately; Task Scheduler itself needs a moment to actually report
    # the task as no longer running (the Scheduled Tasks loop below already
    # waits for that). Even once it does, Windows can keep a brief extra
    # hold on a file -- confirmed live (run_hidden.ps1's own comment tells
    # the story for deskmate_overlay.exe specifically): an EXE's own image
    # stays locked for as long as any process still has it mapped, and a
    # log file a process just closed can lag its process's own exit by a
    # beat too. Retries the removal a few times with a short, growing wait
    # instead of failing on the very first try; ~10s of total retrying has
    # been enough on every machine this was tested on.
    param(
        [Parameter(Mandatory)][string]$Path,
        [int[]]$DelaysMs = @(300, 600, 1000, 2000, 3000, 3000)
    )
    $attempt = 0
    while ($true) {
        try {
            Remove-Item -Recurse -Force $Path
            return
        }
        catch {
            if ($attempt -ge $DelaysMs.Count) { throw }
            Start-Sleep -Milliseconds $DelaysMs[$attempt]
            $attempt++
        }
    }
}

function Select-DeskmateFolderGui {
    # Opens a native folder-browser dialog. Returns $null, not a throw, if
    # Windows Forms can't be loaded, the dialog can't be shown (e.g. a
    # non-interactive/remote session with no desktop), or the user
    # cancels -- callers fall back to Read-Host on $null.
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

$WorkspaceDir = Get-ConfigValue "storage.workspace_dir"
$DeployDir = Get-ConfigValue "storage.deploy_dir"

# Mirrors backup_state.ps1's own resolution order exactly (DESKMATE_BACKUP_DIR,
# then [storage] backup_dir, then this same %LOCALAPPDATA%\deskmate\state_backup
# default), so this finds the same directory that script actually writes to.
$BackupTarget = $env:DESKMATE_BACKUP_DIR
if (-not $BackupTarget) { $BackupTarget = Get-ConfigValue "storage.backup_dir" }
if (-not $BackupTarget) { $BackupTarget = Join-Path $ConfigDir "state_backup" }

Remove-Item -Path $ConfigValueScript -ErrorAction SilentlyContinue

# Only remove workspace_dir/deploy_dir separately if they resolve to
# somewhere outside $ConfigDir -- otherwise removing $ConfigDir below
# already covers them, and removing a directory then trying to remove it
# again isn't an error but is pointless noise in the plan printed below.
$ExtraDirs = @()
foreach ($d in @($WorkspaceDir, $DeployDir)) {
    if ($d -and (Test-Path $d)) {
        $resolved = (Resolve-Path $d).Path
        if (-not $resolved.StartsWith($ConfigDir, [StringComparison]::OrdinalIgnoreCase)) {
            $ExtraDirs += $resolved
        }
    }
}

# --- Decide what to do with an at-risk backup, before printing the plan ----
#
# "At risk" means: it exists, and it sits inside $ConfigDir or one of
# $ExtraDirs -- i.e. inside something this script is about to wipe. A
# backup configured onto a genuinely separate disk (the whole point of
# [storage] backup_dir, per backup_state.ps1's own header) is never
# touched and never prompts.

$BackupAction = "none"     # none | move | delete | leave
$BackupMoveDest = $null
$BackupResolved = $null
$BackupHoldDir = $null

if (Test-Path $BackupTarget) {
    $resolvedBackup = (Resolve-Path $BackupTarget).Path
    $atRisk = $resolvedBackup.StartsWith($ConfigDir, [StringComparison]::OrdinalIgnoreCase)
    foreach ($d in $ExtraDirs) {
        if ($resolvedBackup.StartsWith($d, [StringComparison]::OrdinalIgnoreCase)) { $atRisk = $true }
    }
    if ($atRisk) {
        $BackupResolved = $resolvedBackup
        if ($Force) {
            Write-Output "-- a backup exists at $BackupResolved, inside what -Force is about to remove -- leaving it in place (relocated during the wipe, moved back afterward)."
            $BackupAction = "leave"
        }
        else {
            Write-Output ""
            Write-Warning "a backup exists at $BackupResolved, inside what this script is about to remove -- it would be lost too unless you say otherwise."
            Write-Output "   1) Move it somewhere else first (you'll be asked where)"
            Write-Output "   2) Delete it along with everything else"
            Write-Output "   3) Leave it where it is (default -- relocated during the wipe, moved back afterward)"
            $BackupChoice = Read-Host "   Choice [1/2/3, default 3]"
            switch ($BackupChoice) {
                "1" {
                    $BackupAction = "move"
                    $picked = Select-DeskmateFolderGui -Description "Choose where to move the deskmate backup ($BackupResolved)"
                    if ($picked) {
                        $BackupMoveDest = $picked
                        Write-Output "   -- picked $BackupMoveDest"
                    }
                    else {
                        $BackupMoveDest = Read-Host "   No folder browser available (or cancelled) -- type a destination folder"
                    }
                    if (-not $BackupMoveDest) {
                        Write-Warning "no destination given -- leaving the backup where it is instead."
                        $BackupAction = "leave"
                    }
                }
                "2" { $BackupAction = "delete" }
                default { $BackupAction = "leave" }
            }
        }
    }
}

Write-Output "=========================================================="
Write-Output " Deskmate uninstall.ps1"
Write-Output "=========================================================="
Write-Output "This will remove:"
Write-Output "  - Scheduled Tasks: $($TaskNames -join ', ')"
Write-Output "  - $ConfigDir"
Write-Output "    (config.toml, auth_token, the seeded venv, logs,"
Write-Output "     and this project's own managed Qt/MinGW/Ninja toolchain and Rhubarb)"
foreach ($d in $ExtraDirs) { Write-Output "  - $d (storage.workspace_dir/deploy_dir, configured outside $ConfigDir)" }
Write-Output "  - $OverlayBuildDir (the dev overlay build)"
$PocketPythonDir = Join-Path $env:LOCALAPPDATA "Programs\deskmate-python314"
if (Test-Path $PocketPythonDir) { Write-Output "  - $PocketPythonDir (the Python install.ps1 added for Pocket TTS)" }
switch ($BackupAction) {
    "move" { Write-Output "  - backup at ${BackupResolved}: will be MOVED to $BackupMoveDest first, not deleted" }
    "delete" { Write-Output "  - backup at ${BackupResolved}: will be deleted along with everything else" }
    "leave" { Write-Output "  - backup at ${BackupResolved}: will be preserved (relocated during the wipe, moved back to the same path afterward)" }
}
Write-Output ""
Write-Output "Leaves alone: a manually installed Qt kit at C:\Qt, Blender,"
Write-Output "any system-wide Piper, git, and this checkout itself."
Write-Output "=========================================================="

if (-not $Force) {
    $Confirm = Read-Host "Proceed? [y/N]"
    if ($Confirm -notmatch '^[Yy]') {
        Write-Output "-- aborted, nothing removed"
        exit 0
    }
}

# --- 0. Move the backup out of harm's way first, if asked to keep it -------

if ($BackupAction -eq "move") {
    try {
        New-Item -ItemType Directory -Force -Path $BackupMoveDest | Out-Null
        $dest = Join-Path $BackupMoveDest (Split-Path $BackupResolved -Leaf)
        Move-Item -Path $BackupResolved -Destination $dest -Force
        Write-Output "-- moved backup to $dest"
    }
    catch {
        Write-Warning "could not move the backup ($($_.Exception.Message)) -- leaving it where it is instead; it will be removed with the rest below."
        $BackupAction = "delete"
    }
}
elseif ($BackupAction -eq "leave") {
    try {
        $BackupHoldDir = Join-Path $env:TEMP "deskmate_backup_hold_$([guid]::NewGuid().ToString('N'))"
        Move-Item -Path $BackupResolved -Destination $BackupHoldDir -Force
        Write-Output "-- temporarily relocated the backup to $BackupHoldDir"
    }
    catch {
        Write-Warning "could not relocate the backup to preserve it ($($_.Exception.Message)) -- it will be removed with the rest below instead."
        $BackupHoldDir = $null
    }
}

# --- 1. Scheduled Tasks ------------------------------------------------------

foreach ($name in $TaskNames) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) {
        Write-Output "-- task '$name' not registered, skipping"
        continue
    }
    try {
        if ($task.State -eq "Running") {
            Write-Output "-- stopping running task '$name'"
            Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
            # Stop-ScheduledTask only signals the stop and returns right
            # away -- it does not wait for the task's own process (or, for
            # deskmate-overlay, the real GUI exe run_hidden.ps1 waits on)
            # to actually finish exiting. Polls Task Scheduler's own State
            # instead of a blind sleep, so this moves on the instant it
            # actually says so, or after 10s regardless.
            $deadline = (Get-Date).AddSeconds(10)
            while ((Get-Date) -lt $deadline) {
                $state = (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue).State
                if ($state -ne "Running") { break }
                Start-Sleep -Milliseconds 300
            }
        }
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Output "-- removed task '$name'"
    }
    catch {
        Write-Warning "could not remove task '$name' ($($_.Exception.Message)) -- remove it by hand with Task Scheduler if this keeps happening."
    }
}

# --- 1.5. Kill deskmate_overlay.exe directly ---------------------------------
#
# Stop-ScheduledTask above (plus the State poll just added) still was not
# enough, confirmed live: deskmate_overlay.exe is started by run_hidden.ps1
# as a separate child process it only *waits on* (via .WaitForExit(), see
# that script's own comment) rather than one Task Scheduler necessarily
# tracks and tears down the same way it does the simple, synchronously-
# blocking console-exe tasks (brain/status/resources-agent) -- and it may
# also just still be running from outside Task Scheduler entirely (started
# by hand while testing, or left over from an earlier "Start Companion
# now?" run). Killing it directly by process name, regardless of how it
# was started or whether Task Scheduler still thinks it owns it, is the
# only way to be sure of this before the removals below ever run.
$overlay = Get-Process -Name "deskmate_overlay" -ErrorAction SilentlyContinue
if ($overlay) {
    Write-Output "-- deskmate_overlay.exe is still running (PID $($overlay.Id -join ', ')); stopping it directly"
    $overlay | Stop-Process -Force -ErrorAction SilentlyContinue
    $deadline = (Get-Date).AddSeconds(10)
    while ((Get-Date) -lt $deadline -and (Get-Process -Name "deskmate_overlay" -ErrorAction SilentlyContinue)) {
        Start-Sleep -Milliseconds 300
    }
    if (Get-Process -Name "deskmate_overlay" -ErrorAction SilentlyContinue) {
        Write-Warning "deskmate_overlay.exe is still running after being asked to stop -- close it by hand, then re-run this script."
    }
}

# --- 2. Configured workspace_dir/deploy_dir, if outside $ConfigDir ----------

foreach ($d in $ExtraDirs) {
    try {
        Remove-DeskmateItemWithRetry -Path $d
        Write-Output "-- removed $d"
    }
    catch {
        Write-Warning "could not remove $d ($($_.Exception.Message)) -- a file may still be in use; close anything using it and try again."
    }
}

# --- 2.5. Pocket TTS's own Python ---------------------------------------------

function Uninstall-DeskmatePocketPython {
    # Never throws; only ever touches the dedicated $PocketPythonDir.
    param([Parameter(Mandatory)][string]$Dir)
    $exe = Join-Path $Dir "python.exe"
    $version = $null
    if (Test-Path $exe) {
        try {
            $out = & $exe --version 2>&1
            if ("$out" -match 'Python (\d+\.\d+\.\d+)') { $version = $Matches[1] }
        }
        catch { $version = $null }
    }
    $uninstallRoot = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall"
    $entries = @()
    if ($version) {
        # The Python installer registers a bundle named "Python <version> (64-bit)"
        # with a ready-made quiet uninstall command. Only an entry that is
        # exactly this version, and unambiguous, is acted on: a per-user
        # Python of your own with the same version would match too, and
        # guessing wrong would remove it.
        $entries = @(Get-ChildItem $uninstallRoot -ErrorAction SilentlyContinue |
            ForEach-Object { Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue } |
            Where-Object { $_.DisplayName -like "Python $version*" -and $_.QuietUninstallString })
    }
    if ($entries.Count -eq 1) {
        $cmd = $entries[0].QuietUninstallString
        if ($cmd -match '^"([^"]+)"\s*(.*)$') {
            Write-Output "-- uninstalling $($entries[0].DisplayName) (the Python added for Pocket TTS)"
            try {
                $uninstallExe = $Matches[1]
                $uninstallArgs = @($Matches[2] -split '\s+' | Where-Object { $_ })
                if ($uninstallArgs.Count -eq 0) { $uninstallArgs = @("/uninstall", "/quiet") }
                $proc = Start-Process -FilePath $uninstallExe -ArgumentList $uninstallArgs -Wait -PassThru
                if ($proc.ExitCode -ne 0) { Write-Warning "the Python uninstaller exited with code $($proc.ExitCode)" }
            }
            catch { Write-Warning "could not run the Python uninstaller: $($_.Exception.Message)" }
        }
    }
    elseif ($entries.Count -gt 1) {
        Write-Warning "more than one installed-apps entry matches Python $version, so none was removed. Uninstall the one for $Dir yourself in Settings > Apps."
    }
    elseif (Test-Path $exe) {
        Write-Warning "no installed-apps entry found for the Python at $Dir; removing the folder only. A leftover entry may remain in Settings > Apps."
    }
    # The folder is dedicated to this project: whatever the uninstaller left is ours.
    if (Test-Path $Dir) {
        try { Remove-DeskmateItemWithRetry -Path $Dir; Write-Output "-- removed $Dir" }
        catch { Write-Warning "could not fully remove $Dir ($($_.Exception.Message)) -- close anything using it and try again." }
    }
}

if (Test-Path $PocketPythonDir) {
    Uninstall-DeskmatePocketPython -Dir $PocketPythonDir
}
else {
    Write-Output "-- $PocketPythonDir does not exist, skipping"
}

# --- 3. %LOCALAPPDATA%\deskmate ----------------------------------------------

if (Test-Path $ConfigDir) {
    try {
        Remove-DeskmateItemWithRetry -Path $ConfigDir
        Write-Output "-- removed $ConfigDir"
    }
    catch {
        Write-Warning "could not fully remove $ConfigDir ($($_.Exception.Message)) -- a file may still be in use (a just-stopped task can take a moment to actually exit); close anything using it and re-run this script."
    }
}
else {
    Write-Output "-- $ConfigDir does not exist, skipping"
}

# --- 4. Dev overlay build ----------------------------------------------------

if (Test-Path $OverlayBuildDir) {
    try {
        Remove-DeskmateItemWithRetry -Path $OverlayBuildDir
        Write-Output "-- removed $OverlayBuildDir"
    }
    catch {
        Write-Warning "could not fully remove $OverlayBuildDir ($($_.Exception.Message)) -- deskmate_overlay.exe may still be finishing its exit (a just-stopped task can take a moment); close it and re-run this script."
    }
}
else {
    Write-Output "-- $OverlayBuildDir does not exist, skipping"
}

# --- 5. Move the preserved backup back to its original path ----------------

if ($BackupHoldDir -and (Test-Path $BackupHoldDir)) {
    try {
        $parent = Split-Path $BackupResolved -Parent
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
        Move-Item -Path $BackupHoldDir -Destination $BackupResolved -Force
        Write-Output "-- moved the preserved backup back to $BackupResolved"
    }
    catch {
        Write-Warning "could not move the backup back to $BackupResolved ($($_.Exception.Message)) -- it is still safe at $BackupHoldDir, move it yourself."
    }
}

Write-Output "=========================================================="
Write-Output " uninstall.ps1 complete. C:\Qt (if any) and Blender were left alone."
Write-Output " Run install.ps1 again for a clean install."
Write-Output "=========================================================="
