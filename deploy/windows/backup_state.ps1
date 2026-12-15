# Periodic cold backup of deploy_dir (state.db, manifests, generated assets)
# to the backup target -- the Windows counterpart of deploy/backup_state.sh;
# read that file's own header first, since the policy here is identical,
# only the tools differ (robocopy instead of rsync, Task Scheduler's daily
# trigger instead of a systemd timer). deploy_dir itself must stay on fast
# local storage, for the same reasons given there.
#
# Where it goes (first match wins):
#   1. $env:DESKMATE_BACKUP_DIR
#   2. [storage] backup_dir in config.toml        <- the normal way
#   3. %LOCALAPPDATA%\deskmate\state_backup        (same machine, probably the
#      same disk: protects against a bad delete, NOT against losing the
#      drive; a warning is printed)
#
# What matters is that the target is on a *different disk* from deploy_dir:
# another drive letter, or a mapped network share. The script warns when
# both resolve to the same drive letter (a heuristic, like the bash
# version's own physical-disk check: a different drive letter is not
# proof of a different physical disk, e.g. two partitions of the same SSD,
# but it catches the common "same C: drive" mistake).
#
# state.db is not copied as a plain file: it is live, and a file copy taken
# mid-write can be torn. It is snapshotted with SQLite's online backup API
# (the exact same Python inline script deploy/backup_state.sh uses),
# integrity-checked, and moved into place atomically; everything else is
# mirrored with robocopy. The target's parent directory must already exist,
# so an unmounted drive or disconnected share can never turn into a silent
# backup onto the local disk under the mount point.
#
# Usage: powershell -File deploy\windows\backup_state.ps1

$ErrorActionPreference = "Stop"

# A dev machine has `python` on PATH (a venv activated, or a system install).
# The end-user installer's bundled runtime has neither (docs/ADR_WINDOWS_PORT.md
# section 2.10: nothing assumes Python on the machine) -- setup_deskmate.ps1's
# scheduled task sets this to its own bundled python.exe's full path.
$PythonExe = $env:DESKMATE_PYTHON_EXE
if (-not $PythonExe) { $PythonExe = "python" }

$ConfigFile = $env:DESKMATE_CONFIG_FILE
if (-not $ConfigFile) {
    $ConfigFile = Join-Path $env:LOCALAPPDATA "deskmate\config.toml"
}
if (-not (Test-Path $ConfigFile)) {
    Write-Error "No config at $ConfigFile -- copy config.example.toml there and fill it in first."
    exit 1
}

function Get-StorageValue([string]$Key) {
    & $PythonExe -c "import tomllib,sys; print(tomllib.load(open(sys.argv[1],'rb'))['storage'].get(sys.argv[2],''))" $ConfigFile $Key
}

$Source = Get-StorageValue "deploy_dir"
$ConfiguredTarget = Get-StorageValue "backup_dir"
$DefaultTarget = Join-Path $env:LOCALAPPDATA "deskmate\state_backup"
$BackupTarget = $env:DESKMATE_BACKUP_DIR
if (-not $BackupTarget) { $BackupTarget = $ConfiguredTarget }
if (-not $BackupTarget) { $BackupTarget = $DefaultTarget }

if (-not (Test-Path $Source -PathType Container)) {
    Write-Warning "deploy_dir ($Source) doesn't exist yet -- nothing to back up."
    exit 0
}
if ($BackupTarget -eq $DefaultTarget -and -not $env:DESKMATE_BACKUP_DIR -and -not $ConfiguredTarget) {
    Write-Warning "no backup_dir configured: using $DefaultTarget on this machine. Set [storage] backup_dir in config.toml to a path on a different disk."
}
$TargetParent = Split-Path $BackupTarget -Parent
if (-not (Test-Path $TargetParent -PathType Container)) {
    Write-Error "$TargetParent does not exist (drive or share not connected?) -- refusing to create it. Nothing backed up."
    exit 1
}

$SourceDrive = (Resolve-Path $Source).Drive.Name
$TargetDrive = (Resolve-Path $TargetParent).Drive.Name
if ($SourceDrive -and $SourceDrive -eq $TargetDrive) {
    Write-Warning "$BackupTarget is on the same drive ($SourceDrive`:) as deploy_dir: it will not survive that drive failing."
}

New-Item -ItemType Directory -Force -Path $BackupTarget | Out-Null

Write-Output "--> Backing up $Source -> $BackupTarget"
# /MIR keeps this a clean mirror of current state (a durability backstop, not
# a version-history mechanism, matching backup_state.sh's own --delete). The
# four state.db sidecar files are excluded here and snapshotted below.
robocopy $Source $BackupTarget /MIR /XF "state.db" "state.db-journal" "state.db-wal" "state.db-shm" "state.db.partial" /NFL /NDL /NJH /NJS
# robocopy's exit codes 0-7 are all success (bit flags for "files copied",
# "extra files removed", etc.); only 8+ is a real failure.
if ($LASTEXITCODE -ge 8) {
    Write-Error "robocopy failed with exit code $LASTEXITCODE"
    exit 1
}

$SourceDb = Join-Path $Source "state.db"
if (Test-Path $SourceDb) {
    $TargetDb = Join-Path $BackupTarget "state.db"
    # A script file, not a -c string: PowerShell's own re-quoting of a
    # native command's arguments mangles embedded double quotes once the
    # argument also contains newlines (confirmed live -- `+ ".partial"`
    # arrived at python as `+ .partial`, a silent syntax error).
    $SnapshotScript = Join-Path $env:TEMP "deskmate_backup_snapshot.py"
    @'
import os, sqlite3, sys

src_path, dest_path = sys.argv[1], sys.argv[2]
partial = dest_path + ".partial"
if os.path.exists(partial):
    os.remove(partial)
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(partial)
try:
    src.backup(dst)                       # consistent snapshot even while the brain is writing
    verdict = dst.execute("PRAGMA integrity_check").fetchone()[0]
    rows = dst.execute("SELECT COUNT(*) FROM interactions").fetchone()[0]
finally:
    dst.close()
    src.close()
if verdict != "ok":
    os.remove(partial)
    sys.exit(f"snapshot failed integrity_check: {verdict}")
os.replace(partial, dest_path)            # atomic: the target never holds a half-written state.db
print(f"--> state.db snapshot ok ({rows} chat rows)")
'@ | Set-Content -Path $SnapshotScript -Encoding utf8
    & $PythonExe $SnapshotScript $SourceDb $TargetDb
    $SnapshotExitCode = $LASTEXITCODE
    Remove-Item -Path $SnapshotScript -ErrorAction SilentlyContinue
    if ($SnapshotExitCode -ne 0) {
        exit 1
    }
}

Write-Output "--> Backup complete."
