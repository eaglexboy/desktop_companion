# The end-user installer's counterpart to install.ps1 (docs/ADR_WINDOWS_PORT.md
# section 2.10) -- run once, automatically, as the last step of the Inno Setup
# install (never by a developer by hand; that's install.ps1, against a git
# checkout). This script ships INSIDE the installed tree and runs against
# the fixed, known paths the installer itself just put things at -- it does
# none of install.ps1's "is this on PATH, is it built yet" detection, because
# every one of those pieces is bundled, always present, at a path this script
# already knows.
#
# Usage (run by the installer, not by hand): powershell -File
#   "<InstallRoot>\setup_deskmate.ps1" [-EnablePocket 0|1] [-PocketLanguages "french,german"]
#
# -EnablePocket/-PocketLanguages are deskmate.iss's [Tasks] wizard answers
# (GetSetupArgs in its [Code]) -- only read on a fresh install (section 3
# below); an upgrade never re-asks, because section 1 never re-seeds an
# existing config.toml either. Run by hand with no arguments, EnablePocket
# defaults to "1" (English only), matching every earlier build of this
# script, which always installed Pocket TTS unconditionally.

param(
    [string]$EnablePocket = "1",
    [string]$PocketLanguages = ""
)

$ErrorActionPreference = "Stop"

$InstallRoot = (Resolve-Path $PSScriptRoot).Path
$PythonExe = Join-Path $InstallRoot "python\python.exe"
$OverlayExe = Join-Path $InstallRoot "overlay\deskmate_overlay.exe"
$PocketServer = Join-Path $InstallRoot "tools\pocket_tts\server_pocketTTS.py"
$ConfigDir = Join-Path $env:LOCALAPPDATA "deskmate"
$ConfigFile = Join-Path $ConfigDir "config.toml"

Write-Output "=========================================================="
Write-Output " Deskmate setup_deskmate.ps1"
Write-Output "=========================================================="

foreach ($p in @($PythonExe, $OverlayExe, $PocketServer)) {
    if (-not (Test-Path $p)) { throw "installed tree is missing $p -- this installer build is broken" }
}

# --- Pocket TTS language table --------------------------------------------
#
# Each entry is a *process*: server_pocketTTS.py's own README is explicit
# that "one server instance speaks one language, chosen at startup" -- so
# "French and German too" means two more deskmate-pocket-tts-* scheduled
# tasks, each its own port, not one task with a language list. Community
# checkpoints (Czech, Hindi, ...) need a POCKET_TTS_CONFIG URL instead of
# a plain POCKET_TTS_MODEL name and are not offered here -- only the
# engine's own shipped catalog is.
$PocketLanguageTable = [ordered]@{
    en = @{ Model = "english"; Port = 7500 }
    fr = @{ Model = "french"; Port = 7501 }
    de = @{ Model = "german"; Port = 7502 }
    pt = @{ Model = "portuguese"; Port = 7503 }
    it = @{ Model = "italian"; Port = 7504 }
    es = @{ Model = "spanish"; Port = 7505 }
    nl = @{ Model = "dutch"; Port = 7506 }
}
$PocketNameToCode = @{
    english = "en"; french = "fr"; german = "de"; portuguese = "pt"
    italian = "it"; spanish = "es"; dutch = "nl"
}

function Get-PocketTaskName([string]$Code) {
    if ($Code -eq "en") { "deskmate-pocket-tts" } else { "deskmate-pocket-tts-$Code" }
}

$IsFreshInstall = -not (Test-Path $ConfigFile)

# Which Pocket TTS language instances this run wants: on a fresh install,
# the wizard's own answer (deskmate.iss's [Tasks] questions, read via
# -EnablePocket/-PocketLanguages above); on an upgrade there is no wizard
# answer to read at all (deskmate.iss does not even ask then), so instead
# this discovers whichever deskmate-pocket-tts* tasks already exist and
# re-registers exactly those, by language code. Computed here, before
# section 1 seeds config.toml, so that section and section 4's task
# registration below both stay in lockstep with whether Pocket actually
# gets a working Python this run (Ensure-PocketPython, immediately below).
$PocketCodesWanted = @()
if ($IsFreshInstall) {
    if ($EnablePocket -eq "1") {
        $PocketCodesWanted = @("en")
        foreach ($name in ($PocketLanguages -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ })) {
            $code = $PocketNameToCode[$name]
            if ($code -and ($PocketCodesWanted -notcontains $code)) {
                $PocketCodesWanted += $code
            }
        }
    }
}
else {
    $PocketCodesWanted = @(Get-ScheduledTask -TaskName "deskmate-pocket-tts*" -ErrorAction SilentlyContinue | ForEach-Object {
            if ($_.TaskName -eq "deskmate-pocket-tts") { "en" } else { $_.TaskName -replace "^deskmate-pocket-tts-", "" }
        })
}

# Pocket TTS's own Python environment -- not $PythonExe (the shared
# embeddable runtime every install carries); see setup_pocket_python.ps1's
# header for why Pocket's heavy dependencies (PyTorch et al.) no longer
# live there. Found-or-built once here, before config.toml is seeded or
# any task registered, so a failure (no internet, a failed pip install,
# ...) falls back cleanly to "Pocket TTS not available this run" -- Piper
# the offline fallback -- everywhere else in this script, instead of
# seeding config.toml with remotes that can never come up.
$PocketPythonExe = $null
if ($PocketCodesWanted.Count -gt 0) {
    . (Join-Path $InstallRoot "setup_pocket_python.ps1")
    $PocketPythonExe = Ensure-PocketPython -InstallRoot $InstallRoot
    if (-not $PocketPythonExe) {
        Write-Output "-- Pocket TTS not available this run (see above); Piper remains the offline fallback"
        $PocketCodesWanted = @()
    }
}

# --- 1. Seed config.toml (never overwritten once it exists) ---------------

New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
if (-not $IsFreshInstall) {
    Write-Output "-- config already exists at $ConfigFile, leaving it alone"
}
else {
    $Template = Join-Path $InstallRoot "installer_config_template.toml"
    $LocalAppData = $env:LOCALAPPDATA

    $PocketBlocks = ($PocketCodesWanted | ForEach-Object {
            $lang = $PocketLanguageTable[$_]
            $key = if ($_ -eq "en") { "pocket" } else { "pocket_$_" }
            # The bundled default voice (docs/ADR_WINDOWS_PORT.md section 2.10):
            # Pocket TTS (github.com/kyutai-labs/pocket-tts), served locally
            # over tts-serve's wire contract by this language's own
            # deskmate-pocket-tts* scheduled task (section 3 below). Preset
            # voices need no account; only cloning (not used here) needs a
            # HuggingFace login. Piper is the offline fallback once every one
            # of these is unreachable or was never enabled at all.
            "[voice.tts.remote.$key]`r`n" +
            "provider_type = `"tts_serve`"`r`n" +
            "base_url = `"http://127.0.0.1:$($lang.Port)`"`r`n" +
            "endpoint = `"/synthesize`"`r`n" +
            "capabilities_endpoint = `"/capabilities`"`r`n" +
            "priority = 20`r`n" +
            "enabled = true`r`n" +
            "timeout_s = 15.0`r`n" +
            "params = {}`r`n" +
            "languages = [`"$_`"]`r`n" +
            "selection = `"fixed`""
        }) -join "`r`n`r`n"

    $StatusUnits = (@('"deskmate-brain"', '"deskmate-overlay"') + ($PocketCodesWanted | ForEach-Object {
                '"' + (Get-PocketTaskName $_) + '"'
            })) -join ", "

    # "remote" only when Pocket TTS is actually being set up this run --
    # otherwise there is nothing for TTSPool (brain/voice/tts.py) to route
    # to remotely and "local" is the honest description of what this
    # install can actually speak with. When Pocket IS set up, leaving this
    # "local" (installer_config_template.toml's own unconditional former
    # default) silently never uses it: TTSPool only consults a remote
    # entry at all once active_backend is "remote" -- Piper remains the
    # automatic fallback either way, so this never removes the offline
    # safety net, only stops hiding a working remote behind it.
    $TtsActiveBackend = if ($PocketCodesWanted.Count -gt 0) { "remote" } else { "local" }

    $Rendered = (Get-Content $Template -Raw) `
        -replace [regex]::Escape("{INSTALL_ROOT}"), $InstallRoot `
        -replace [regex]::Escape("{LOCALAPPDATA}"), $LocalAppData `
        -replace [regex]::Escape("{POCKET_REMOTE_BLOCKS}"), $PocketBlocks `
        -replace [regex]::Escape("{STATUS_UNITS}"), $StatusUnits `
        -replace [regex]::Escape("{TTS_ACTIVE_BACKEND}"), $TtsActiveBackend
    # NOT `Set-Content -Encoding utf8`: in Windows PowerShell 5.1 (what
    # powershell.exe is, on every target machine -- there is no pwsh 7
    # utf8NoBOM option here) that always writes a UTF-8 BOM. brain/config.py
    # reads config.toml with tomllib, which treats a leading BOM as invalid
    # syntax and refuses the whole file -- confirmed live: the daemon would
    # fail to start on every fresh install with exactly that error. The
    # .NET UTF8Encoding constructor's $false argument is what actually
    # suppresses the BOM; Set-Content has no equivalent in 5.1.
    [System.IO.File]::WriteAllText($ConfigFile, $Rendered, (New-Object System.Text.UTF8Encoding $false))
    Write-Output "-- seeded $ConfigFile -- set the language model's address on the"
    Write-Output "   Admin app's first-run page before chatting"

    # installer_config_template.toml's [shortcuts] default is already the
    # Windows-safe Ctrl+Alt+* (not config.example.toml's Linux Meta+Alt+*) --
    # but some other app on this specific machine may still have claimed
    # one of these two keys first. Test for real and ask for a replacement
    # rather than seed a shortcut that silently never responds.
    . (Join-Path $InstallRoot "hotkey_probe.ps1")
    $ToggleKey = Read-DeskmateWorkingHotkey -Label "toggle-interaction (opens/dismisses the input bar)" -Default "Ctrl+Alt+D"
    $PushToTalkKey = Read-DeskmateWorkingHotkey -Label "push-to-talk (microphone capture)" -Default "Ctrl+Alt+M"
    if ($ToggleKey -ne "Ctrl+Alt+D" -or $PushToTalkKey -ne "Ctrl+Alt+M") {
        $Rewritten = (Get-Content $ConfigFile -Raw) `
            -replace 'toggle_interaction = "Ctrl\+Alt\+D"', "toggle_interaction = `"$ToggleKey`"" `
            -replace 'push_to_talk = "Ctrl\+Alt\+M"', "push_to_talk = `"$PushToTalkKey`""
        [System.IO.File]::WriteAllText($ConfigFile, $Rewritten, (New-Object System.Text.UTF8Encoding $false))
        Write-Output "-- wrote the chosen shortcuts back to $ConfigFile"
    }

    # Required, not deferred to the Admin app's first-run page: a fresh
    # install that finishes with config.toml still pointed at the
    # installer's own REPLACE-ME placeholder is the same class of silent
    # non-functional-install gap as the storage.workspace_dir/deploy_dir bug
    # above, just for the LLM instead -- see llm_setup_probe.ps1's own header.
    . (Join-Path $InstallRoot "llm_setup_probe.ps1")
    Set-DeskmateLocalLLM -PythonExe $PythonExe -ConfigFile $ConfigFile
    Set-DeskmateClassifierLLM -PythonExe $PythonExe -ConfigFile $ConfigFile
}

# --- 2. Seed Piper's default voice (never overwritten once it exists) -----

$VoicesDir = Join-Path $ConfigDir "deploy\assets\voices"
$DefaultVoice = Join-Path $VoicesDir "default.onnx"
if (Test-Path $DefaultVoice) {
    Write-Output "-- default Piper voice already present at $DefaultVoice, leaving it alone"
}
else {
    $VoiceSeedDir = Join-Path $InstallRoot "voices_seed"
    New-Item -ItemType Directory -Force -Path $VoicesDir | Out-Null
    Copy-Item (Join-Path $VoiceSeedDir "default.onnx") $DefaultVoice -Force
    Copy-Item (Join-Path $VoiceSeedDir "default.onnx.json") (Join-Path $VoicesDir "default.onnx.json") -Force
    Write-Output "-- seeded default Piper voice at $DefaultVoice"
}

# --- 3. Detect Blender (never bundled -- section 2.10) --------------------

$BlenderFound = $false
if (Get-Command blender -ErrorAction SilentlyContinue) {
    Write-Output "-- found blender on PATH"
    $BlenderFound = $true
}
else {
    $blenderGlob = Join-Path $env:ProgramFiles "Blender Foundation\Blender */blender.exe"
    if (Get-Item $blenderGlob -ErrorAction SilentlyContinue) {
        Write-Output "-- found blender under Program Files"
        $BlenderFound = $true
    }
    else {
        Write-Output "-- blender not found. Not bundled: install it from https://www.blender.org/download/ when you want new looks."
    }
}

# --- 3.5. Give a fresh install a first look (random, catalog-valid) -------
#
# Without this, a fresh install has no manifest.json and no built .glb at
# all -- nothing for the overlay to show -- until the user asks for a look
# or the companion's own reflection cycle gets around to it (which needs a
# real LLM answering real JSON, not true from first boot). Needs Blender and
# a working Python env (same precondition section 1's LLM probe already
# checked -- Test-DeskmateBrainImportable is defined there, dot-sourced only
# on a fresh install, same gate used here). Upgrades skip this: an existing
# install already has a look, and brain.appearance_setup_cli's own
# build-default is a no-op if one does. Published directly, not staged --
# staging exists to hide a *replacement* look's swap from someone already
# looking at the old one; there is no old look here for anyone to be looking
# at, and brain/the overlay are not even running yet to reveal a staged one.
if ($IsFreshInstall) {
    if (-not $BlenderFound) {
        Write-Output "-- skipping the first look: blender not found (install it later and the companion's own redesign cycle, or the Admin app's Build page, can still make one)"
    }
    elseif (-not (Test-DeskmateBrainImportable -PythonExe $PythonExe)) {
        Write-Output "-- skipping the first look: '$PythonExe' can't import brain yet"
    }
    else {
        Write-Output "-- building a first look (random choices; takes about 20 seconds) ..."
        $LookResult = (& $PythonExe -m brain.appearance_setup_cli build-default --config $ConfigFile | Select-Object -Last 1 | ConvertFrom-Json)
        if ($LookResult.ok) {
            Write-Output "-- first look built ($($LookResult.base_template))"
        }
        else {
            Write-Warning "Could not build a first look ($($LookResult.error)). The companion's own redesign cycle, or the Admin app's Build page, can still make one later."
        }
    }
}

# --- 4. Register the Scheduled Tasks (disabled; enabling is explicit) -----

function Register-DeskmateTask {
    param(
        [string]$Name,
        [string]$Execute,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [ValidateSet("Logon", "Daily")][string]$TriggerKind,
        # Routes Execute/Arguments through run_hidden.ps1 -- see install.ps1's
        # own comment: a console-subsystem exe run directly by Task Scheduler
        # opens a real, visible console window at logon (confirmed live);
        # New-ScheduledTaskSettingsSet's own -Hidden flag only hides the
        # *task* from the Task Scheduler UI, not this. Never set for
        # deskmate-overlay (a GUI-subsystem exe never gets a console window
        # either way).
        [switch]$HideConsole
    )
    if ($HideConsole) {
        $WrapperScript = Join-Path $InstallRoot "run_hidden.ps1"
        $Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$WrapperScript`" `"$Execute`"" + $(if ($Arguments) { " $Arguments" } else { "" })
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
        # -User scoping: see install.ps1's own comment -- the unscoped form
        # needs administrator rights to register, which this per-user
        # install (section 2.10) cannot assume.
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    }
    else {
        $trigger = New-ScheduledTaskTrigger -Daily -At "3:00AM"
    }
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    # An upgrade re-runs this script over an install that may already have
    # these tasks, some enabled by the user (docs/ADR_WINDOWS_PORT.md section
    # 2.10: "Upgrading keeps the user's data") -- -Force replaces a task's
    # definition (picking up this version's own Execute/Arguments/paths)
    # without asking, but Register-ScheduledTask on its own does not promise
    # to leave an already-enabled task enabled, so its state is captured
    # first and restored after, instead of assuming either way.
    $existing = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    $wasEnabled = $existing -and $existing.State -ne "Disabled"
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    if ($wasEnabled) {
        Enable-ScheduledTask -TaskName $Name | Out-Null
        Write-Output "-- updated task '$Name' (already enabled; left it enabled)"
    }
    else {
        Disable-ScheduledTask -TaskName $Name | Out-Null
        Write-Output "-- registered task '$Name' (disabled; see the enable instructions below)"
    }
}

Register-DeskmateTask -Name "deskmate-brain" -Execute $PythonExe -Arguments "-m brain.main" -WorkingDirectory $InstallRoot -TriggerKind Logon -HideConsole
Register-DeskmateTask -Name "deskmate-status" -Execute $PythonExe -Arguments "-m status_page.app" -WorkingDirectory $InstallRoot -TriggerKind Logon -HideConsole
Register-DeskmateTask -Name "deskmate-overlay" -Execute $OverlayExe -Arguments "" -WorkingDirectory $InstallRoot -TriggerKind Logon
Register-DeskmateTask -Name "deskmate-resources-agent" -Execute $PythonExe -Arguments "-m status_page.resources_agent --config `"$ConfigDir\resources-agent.toml`"" -WorkingDirectory $InstallRoot -TriggerKind Logon -HideConsole

# Which Pocket TTS language instance(s) to register a task for: the same
# $PocketCodesWanted computed near the top of this script (and already
# cleared to empty there if Ensure-PocketPython failed), so this never
# registers a task pointed at a Python environment that doesn't exist.
if ($PocketCodesWanted.Count -eq 0) {
    Write-Output "-- Pocket TTS not enabled; no deskmate-pocket-tts* task registered"
}
else {
    foreach ($code in $PocketCodesWanted) {
        $lang = $PocketLanguageTable[$code]
        if (-not $lang) { continue }  # an unrecognized suffix -- leave whatever created it alone
        # run_hidden.ps1's own "ENV:NAME=VALUE" leading arguments set the
        # env vars the server reads, without cmd.exe's "set X=Y&& ..."
        # chaining -- replaced the earlier cmd.exe wrapper (which worked,
        # but showed its own visible console window; -HideConsole below
        # needs a single exe to wrap, and run_hidden.ps1 already covers
        # env vars, so cmd.exe added nothing once that existed).
        # $PocketPythonExe (not $PythonExe): Pocket's own dedicated venv --
        # see setup_pocket_python.ps1 -- never the shared embeddable runtime.
        # Built directly as a run_hidden.ps1 invocation, not via -HideConsole:
        # that switch wraps a plain Execute/Arguments pair, but this needs
        # the ENV: assignments ahead of the real exe, which only run_hidden.ps1
        # itself (not Register-DeskmateTask's generic wrapping) knows how to do.
        $PocketWrapperScript = Join-Path $InstallRoot "run_hidden.ps1"
        # "LOG:..." (run_hidden.ps1's own convention): points this instance's
        # merged stdout+stderr at exactly the file brain/logsetup.py's
        # log_path(name) computes for its task name minus the "deskmate-"
        # prefix -- the same name $StatusUnits above already put in [status]
        # units, and so the same file the Admin app already tails. Without
        # this, Pocket's own process (third-party code that never calls
        # configure_logging itself) writes no log at all on Windows.
        $PocketTaskName = Get-PocketTaskName $code
        $PocketLogFile = Join-Path $ConfigDir ("logs\" + ($PocketTaskName -replace '^deskmate-', '') + ".log")
        $PocketArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$PocketWrapperScript`" `"LOG:$PocketLogFile`" `"ENV:POCKET_TTS_HOST=127.0.0.1`" `"ENV:POCKET_TTS_MODEL=$($lang.Model)`" `"ENV:POCKET_TTS_PORT=$($lang.Port)`" `"ENV:HF_HUB_DISABLE_SYMLINKS_WARNING=1`" `"$PocketPythonExe`" `"$PocketServer`""
        Register-DeskmateTask -Name $PocketTaskName -Execute "powershell.exe" -Arguments $PocketArgs -WorkingDirectory $InstallRoot -TriggerKind Logon
    }
}

# backup_state.ps1 falls back to bare "python" on PATH (fine for
# install.ps1's dev context); this bundled install has no python on PATH
# at all, so $DESKMATE_PYTHON_EXE tells it which one to use.
$BackupArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"`$env:DESKMATE_PYTHON_EXE = '$PythonExe'; & '$InstallRoot\backup_state.ps1'`""
Register-DeskmateTask -Name "deskmate-backup" -Execute "powershell.exe" -Arguments $BackupArgs -WorkingDirectory $InstallRoot -TriggerKind Daily

$AllTaskNames = @("deskmate-brain", "deskmate-status", "deskmate-overlay") + ($PocketCodesWanted | ForEach-Object { Get-PocketTaskName $_ })

# --- 5. Admin app URL, log tailing, and the auto-start question -----------

# installer_config_template.toml's [status] host/port are fixed, real
# values (unlike llm.local's REPLACE-ME) -- no need to read them back out
# of the config just seeded.
Write-Output "-- Admin app: http://127.0.0.1:8780/"
Write-Output "-- the Admin app asks for an access token once per browser. Show it with:"
Write-Output "     & `"$PythonExe`" -m brain.auth"

$LogDir = Join-Path $ConfigDir "logs"
Write-Output "-- each process logs to its own rotating file under $LogDir\ (brain.log, status.log, ...)."
Write-Output "   Tail one live, the same way journalctl -f would: Get-Content `"$LogDir\brain.log`" -Tail 50 -Wait"

$ResourcesAgentReady = Test-Path (Join-Path $ConfigDir "resources-agent.toml")
$EnableNow = Read-Host "-- Enable auto-start at login now? [y/N]"
if ($EnableNow -match '^[Yy]') {
    $toEnable = $AllTaskNames + @("deskmate-backup")
    if ($ResourcesAgentReady) { $toEnable += "deskmate-resources-agent" }
    foreach ($t in $toEnable) { Enable-ScheduledTask -TaskName $t | Out-Null }
    foreach ($t in ($toEnable | Where-Object { $_ -ne "deskmate-backup" })) { Start-ScheduledTask -TaskName $t }
    Write-Output "-- enabled and started: $($toEnable -join ', ')"
    if (-not $ResourcesAgentReady) { Write-Output "   (deskmate-resources-agent skipped -- no resources-agent.toml yet: docs/SPEC_RESOURCE_SIDECAR.md)" }
}
else {
    Write-Output "-- not enabled. Do it yourself later with:"
    Write-Output ("     Enable-ScheduledTask -TaskName " + (($AllTaskNames + @("deskmate-backup")) -join ", "))
    Write-Output ("     Start-ScheduledTask -TaskName " + ($AllTaskNames -join ", "))
    Write-Output "   (deskmate-resources-agent once you have written resources-agent.toml: docs/SPEC_RESOURCE_SIDECAR.md)"
}

Write-Output "=========================================================="
Write-Output " setup_deskmate.ps1 complete."
Write-Output "=========================================================="
