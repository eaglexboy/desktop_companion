# Asks for the LLM config a fresh install needs to actually work, tests it
# for real against brain/llm_setup.py (the same tested, validated code path
# the Admin app's first-run page already uses -- see that module's own
# docstring), and writes it into config.toml. Dot-sourced by install.ps1 and
# setup_deskmate.ps1, same pattern as hotkey_probe.ps1.
#
# Why this exists alongside the Admin app's own first-run page rather than
# instead of it: that page is still here, still the way to add a cloud
# provider or fix a mistake later, and it is what config.toml's seeded
# REPLACE-ME placeholder was designed for (brain/llm_setup.py's own
# needs_setup() keys off exactly that placeholder pair). But a fresh install
# that finishes leaving the companion unable to answer anything at all,
# discovered only once the user opens the Admin app later, is the same class
# of silent-failure gap docs/ADR_WINDOWS_PORT.md already found and fixed once
# for storage.workspace_dir/deploy_dir -- here, required at install time,
# with the install failing loudly if nothing is given, not deferred.
#
# brain/llm_setup_cli.py is the one place that actually calls test_local/
# save_local -- this script never re-implements "is this config valid" or
# "does this endpoint answer" itself, only the console prompting around it.
# That means $PythonExe must actually have `brain` importable already --
# true unconditionally for setup_deskmate.ps1's bundled python.exe (built by
# build_installer.ps1 with brain pre-installed into it), NOT guaranteed for
# install.ps1's dev-clone path, which can run before deploy\sync_pip.sh ever
# has (its own header says so). Checked once, with a clear message, rather
# than letting that surface later as a ConvertFrom-Json parse error on a
# Python traceback.

function Test-DeskmateBrainImportable {
    param([Parameter(Mandatory = $true)][string]$PythonExe)
    # A nonexistent $PythonExe is a PowerShell-level CommandNotFoundException
    # (a terminating error), not a nonzero exit code on stderr -- confirmed
    # live, that case left $LASTEXITCODE holding a stale value from whatever
    # ran before this and reported "importable" regardless. Caught explicitly
    # so a bad path reads as "not importable", not stale-True.
    try {
        # `import brain` alone is not enough: run from the repo folder it
        # succeeds on any Python (the package is just a directory there), so
        # a system Python with none of the dependencies passed this check and
        # only failed later, inside the LLM setup, on `import pydantic`.
        # brain.llm_setup is what that setup actually runs, and imports the
        # real dependencies.
        & $PythonExe -c "import brain.llm_setup" 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    }
    catch {
        return $false
    }
}

function Set-DeskmateLocalLLM {
    param(
        [Parameter(Mandatory = $true)][string]$PythonExe,
        [Parameter(Mandatory = $true)][string]$ConfigFile
    )
    if (-not (Test-DeskmateBrainImportable -PythonExe $PythonExe)) {
        Write-Error "'$PythonExe' can't import brain yet -- run deploy\sync_pip.sh (or deploy\windows\build equivalent) first, then re-run this installer. The local LLM is required; it cannot be set up without a working Python environment."
        exit 1
    }
    Write-Output ""
    Write-Output "-- Local LLM (required): deskmate needs a running OpenAI-compatible server"
    Write-Output "   (vLLM, Ollama, LM Studio, ...) to answer anything at all."
    $BaseUrl = Read-Host "   Base URL (e.g. http://127.0.0.1:8000/v1)"
    if (-not $BaseUrl) {
        Write-Error "No LLM base URL given -- deskmate cannot function without one. Installation aborted; re-run once you have a server (or its address) ready."
        exit 1
    }
    $Model = Read-Host "   Model name (exactly as the server reports it)"
    if (-not $Model) {
        Write-Error "No LLM model name given -- deskmate cannot function without one. Installation aborted; re-run once you have this ready."
        exit 1
    }
    $ApiKey = Read-Host "   API key (optional -- blank if the server needs none)"

    Write-Output "-- testing $BaseUrl ..."
    $TestArgs = @("-m", "brain.llm_setup_cli", "test-local", "--base-url", $BaseUrl, "--model", $Model)
    if ($ApiKey) { $TestArgs += @("--api-key", $ApiKey) }
    $TestVerdict = (& $PythonExe @TestArgs | Select-Object -Last 1 | ConvertFrom-Json)
    if ($TestVerdict.ok) {
        Write-Output "-- the server answered; looks good"
    }
    else {
        Write-Warning "Could not reach/validate $BaseUrl ($($TestVerdict.error)). Saving it anyway -- the server may just not be running yet; fix it in the Admin app's first-run page once it is, or re-run this installer."
    }

    $SaveArgs = @("-m", "brain.llm_setup_cli", "save-local", "--config", $ConfigFile, "--base-url", $BaseUrl, "--model", $Model)
    if ($ApiKey) { $SaveArgs += @("--api-key", $ApiKey) }
    $SaveResult = (& $PythonExe @SaveArgs | Select-Object -Last 1 | ConvertFrom-Json)
    if (-not $SaveResult.ok) {
        Write-Error "Could not save the local LLM config ($($SaveResult.error)). Installation aborted."
        exit 1
    }
    Write-Output "-- saved local LLM config to $ConfigFile"
}

function Set-DeskmateClassifierLLM {
    param(
        [Parameter(Mandatory = $true)][string]$PythonExe,
        [Parameter(Mandatory = $true)][string]$ConfigFile
    )
    Write-Output ""
    Write-Output "-- Router LLM (optional): a small/fast model used only to decide whether a"
    Write-Output "   message needs a stronger cloud model. Blank reuses the local LLM above"
    Write-Output "   (config.toml's own default -- see [llm.routing.classifier])."
    $RouterBaseUrl = Read-Host "   Base URL (optional)"
    $RouterModel = Read-Host "   Model name (optional)"
    if (-not $RouterBaseUrl -and -not $RouterModel) {
        return
    }
    $SaveArgs = @("-m", "brain.llm_setup_cli", "save-classifier", "--config", $ConfigFile, "--base-url", $RouterBaseUrl, "--model", $RouterModel)
    $SaveResult = (& $PythonExe @SaveArgs | Select-Object -Last 1 | ConvertFrom-Json)
    if (-not $SaveResult.ok) {
        Write-Warning "Could not save the router LLM config ($($SaveResult.error)); leaving it at its default (reuses the local LLM)."
        return
    }
    Write-Output "-- saved router LLM config to $ConfigFile"
}
