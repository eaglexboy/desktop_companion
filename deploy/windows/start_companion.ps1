# Starts every Deskmate Scheduled Task that install.ps1 has already
# registered and that's actually ready to run (docs/ADR_WINDOWS_PORT.md
# section 2.8) -- the same thing install.ps1's own "Start Companion now?"
# prompt does, pulled out into its own script so declining that prompt still
# leaves an easy way to start it later, without re-running the rest of
# install.ps1. Starts only -- never changes whether a task auto-starts at
# the next login (install.ps1's own separate "Enable auto-start at login
# now?" prompt, or Enable-ScheduledTask by hand, does that): a task that
# Start-ScheduledTask finds Disabled is enabled just long enough to run it
# (confirmed live -- Start-ScheduledTask on a Disabled task fails outright
# with "The task is disabled"), then put straight back to Disabled, so
# testing a change right now never silently turns login auto-start on for a
# task the user left off. Safely re-runnable.
#
# Usage: powershell -File deploy\windows\start_companion.ps1

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ConfigDir = Join-Path $env:LOCALAPPDATA "deskmate"
$OverlayExe = Join-Path $RepoRoot "overlay\build_win\deskmate_overlay.exe"

if (-not (Get-ScheduledTask -TaskName "deskmate-brain" -ErrorAction SilentlyContinue)) {
    Write-Warning "deskmate-brain isn't registered yet -- run install.ps1 first."
    exit 1
}

$OverlayBuilt = Test-Path $OverlayExe
$ResourcesAgentReady = Test-Path (Join-Path $ConfigDir "resources-agent.toml")
$PocketTtsRegistered = [bool](Get-ScheduledTask -TaskName "deskmate-pocket-tts" -ErrorAction SilentlyContinue)

# deskmate-backup is excluded here, unlike install.ps1's own "Enable
# auto-start" list -- it's a Daily trigger (3AM backup), not something a
# "start it now" action makes sense for.
$toStart = @("deskmate-brain", "deskmate-status")
if ($OverlayBuilt) { $toStart += "deskmate-overlay" }
if ($ResourcesAgentReady) { $toStart += "deskmate-resources-agent" }
if ($PocketTtsRegistered) { $toStart += "deskmate-pocket-tts" }

$failed = @()
foreach ($t in $toStart) {
    $stateBefore = (Get-ScheduledTask -TaskName $t).State
    $wasEnabled = $stateBefore -ne "Disabled"
    try {
        if (-not $wasEnabled) { Enable-ScheduledTask -TaskName $t | Out-Null }
        Start-ScheduledTask -TaskName $t
    }
    catch {
        # Name the task: the bare CIM error does not say which one it was.
        $failed += $t
        Write-Warning "$t (state before: $stateBefore, after: $((Get-ScheduledTask -TaskName $t).State)): $($_.Exception.Message)"
    }
    finally {
        if (-not $wasEnabled) { Disable-ScheduledTask -TaskName $t | Out-Null }
    }
}
$toStart = @($toStart | Where-Object { $failed -notcontains $_ })
Write-Output "-- started: $($toStart -join ', ')"
if (-not $OverlayBuilt) { Write-Output "   (deskmate-overlay skipped -- $OverlayExe not built yet; re-run install.ps1 once it is)" }
if (-not $ResourcesAgentReady) { Write-Output "   (deskmate-resources-agent skipped -- no resources-agent.toml yet: docs/SPEC_RESOURCE_SIDECAR.md)" }
if (-not $PocketTtsRegistered) { Write-Output "   (deskmate-pocket-tts skipped -- not set up; re-run install.ps1 to set it up)" }
