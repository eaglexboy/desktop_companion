# Detects or sets up this machine's own resource sidecar (status_page/
# resources_agent.py, docs/SPEC_RESOURCE_SIDECAR.md) for install.ps1 --
# optional, like Rhubarb/Pocket TTS: nothing here is required for the
# companion to run, only for the Admin app's Resources page/Overview to
# chart this machine's CPU/RAM/GPU use over time. Dot-sourced by
# install.ps1; defines functions only, no side effects of its own.
#
# What gets followed is decided from this same install.ps1 run's own
# earlier choices (install.ps1 passes them in) -- deskmate-brain and
# deskmate-status always, deskmate-overlay only if the overlay was
# actually built this run, deskmate-pocket-tts only if Pocket TTS was
# actually set up this run -- never a fixed list, since neither of the
# last two is guaranteed to exist.
#
# The sidecar's own client token is generated once and has to survive
# every later install.ps1 run unchanged: config.toml's
# [status.resources.sources.workstation] keeps referencing it as
# "env:STATUS_RESOURCES_TOKEN", which brain.main and status_page.app BOTH
# resolve at startup (pydantic validates the whole Settings tree on load,
# not just the pieces a given process actually uses -- confirmed by
# reading brain/config.py's ResourcesConfig/_resolve_secret) -- an unset
# reference fails that validation outright, which would otherwise take
# down deskmate-brain too, not just deskmate-status, the next time
# install.ps1 re-registers its tasks without re-supplying it (every run
# does, unconditionally). Persisted in plain text at
# $ConfigDir\resources_token.secret so it can keep being re-supplied --
# the sidecar's own resources-agent.toml only ever stores its SHA256
# hash, which cannot be reversed back into the token -- same protection
# level as everything else under %LOCALAPPDATA%\deskmate (auth_token
# included), not independently ACL-hardened.

function Find-DeskmateResourcesSidecar {
    # Silent on a hit: the sidecar's own config and its persisted raw
    # token must both already exist. Returns the raw token (so
    # install.ps1 can keep re-supplying ENV:STATUS_RESOURCES_TOKEN to
    # deskmate-brain/-status on every later run) or $null.
    $configDir = Join-Path $env:LOCALAPPDATA "deskmate"
    $agentConfig = Join-Path $configDir "resources-agent.toml"
    $tokenFile = Join-Path $configDir "resources_token.secret"
    if (-not (Test-Path $agentConfig)) { return $null }
    if (-not (Test-Path $tokenFile)) { return $null }
    $token = (Get-Content $tokenFile -Raw -ErrorAction SilentlyContinue)
    if (-not $token) { return $null }
    return $token.Trim()
}

function Install-DeskmateResourcesSidecar {
    # Only called once Find-DeskmateResourcesSidecar has already returned
    # $null and the person has approved the prompt. Never throws; returns
    # the raw token on success or $null on any failure -- the caller
    # falls back to "no resource sidecar this run", same contract as
    # every other function in deploy\windows.
    param(
        [Parameter(Mandatory)][string]$PythonExe,
        [Parameter(Mandatory)][string]$RepoRoot,
        [bool]$FollowOverlay = $false,
        [bool]$FollowPocketTts = $false
    )
    try {
        $configDir = Join-Path $env:LOCALAPPDATA "deskmate"
        New-Item -ItemType Directory -Force -Path $configDir | Out-Null

        # Reuses status_page/resources_agent.py's own new_token() (secrets.
        # token_urlsafe plus its own SHA256 hash) rather than generating or
        # hashing a token ourselves -- the one place that logic should
        # live. status_page is NOT part of this project's own editable
        # install (pyproject.toml's [tool.setuptools.packages.find] lists
        # only "brain*") -- confirmed live, a plain script file fails to
        # import it with ModuleNotFoundError, because Python puts a
        # script's own directory on sys.path[0], never the current
        # directory. `-c` behaves differently (sys.path[0] is the current
        # directory), which is why every other invocation of status_page
        # in this project is always `python -m status_page....` run with
        # $RepoRoot as the working directory -- Push-Location there
        # reproduces that same resolution for this one-off `-c` command. A
        # single line with no embedded double quotes (Python strings use
        # single quotes throughout) sidesteps the quoting trap
        # install.ps1's own Get-ConfigValue hit (PowerShell mangles a
        # native command's embedded double quotes once newlines are mixed
        # in too -- there are none here to begin with).
        $tokenCommand = "import json; from status_page.resources_agent import new_token; token, table = new_token('workstation'); print(json.dumps({'token': token, 'table': table}))"
        Push-Location $RepoRoot
        try {
            $tokenJson = & $PythonExe -c $tokenCommand 2>$null
        }
        finally {
            Pop-Location
        }
        if ($LASTEXITCODE -ne 0 -or -not $tokenJson) {
            Write-Warning "could not generate a resource-sidecar token (is '$PythonExe' able to import status_page?) -- no resource sidecar this run."
            return $null
        }
        $parsed = $tokenJson | ConvertFrom-Json
        $token = $parsed.token
        # new_token()'s own table string uses bare \n (it's plain Python
        # text, not written through anything CRLF-aware) -- normalized
        # here so the file this function writes doesn't mix line endings.
        $clientTable = ($parsed.table -replace "`r?`n", "`r`n").TrimEnd()

        $followLines = @("[process.brain]", 'match = "brain\\.main"', "", "[process.status]", 'match = "status_page\\.app"')
        if ($FollowOverlay) { $followLines += @("", "[process.overlay]", 'match = "deskmate_overlay\\.exe"') }
        if ($FollowPocketTts) { $followLines += @("", "[process.pocket_tts]", 'match = "server_pocketTTS\\.py"') }

        $agentConfigLines = @(
            'host = "127.0.0.1"',
            "port = 8781",
            'backend = "auto"',
            'gpu = "auto"',
            "",
            $clientTable,
            ""
        ) + $followLines
        $agentConfigText = ($agentConfigLines -join "`r`n") + "`r`n"

        $agentConfigPath = Join-Path $configDir "resources-agent.toml"
        [System.IO.File]::WriteAllText($agentConfigPath, $agentConfigText, [System.Text.UTF8Encoding]::new($false))

        $tokenFile = Join-Path $configDir "resources_token.secret"
        [System.IO.File]::WriteAllText($tokenFile, $token, [System.Text.UTF8Encoding]::new($false))

        $followed = @("brain", "status") + @(if ($FollowOverlay) { "overlay" }) + @(if ($FollowPocketTts) { "pocket-tts" })
        Write-Host "-- wrote $agentConfigPath (following $($followed -join ', '))"
        return $token
    }
    catch {
        Write-Warning "setting up the resource sidecar failed ($($_.Exception.Message)) -- no resource sidecar this run."
        return $null
    }
}
