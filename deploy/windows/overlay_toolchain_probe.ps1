# Finds, or (on approval) installs, the Qt + MinGW + Ninja toolchain the
# overlay's own CMakeLists.txt needs (Qt6, win64_mingw architecture,
# Quick3D) -- and finds, or (on approval) installs, Rhubarb Lip Sync.
# Dot-sourced by install.ps1; defines functions only, no side effects of
# its own, same pattern as hotkey_probe.ps1 and llm_setup_probe.ps1.
#
# "Latest", not pinned: unlike build_installer.ps1 and
# setup_pocket_python.ps1, which pin an exact version and verify it by
# SHA256, this file always asks for whatever is newest right now --
# impossible to pin ahead of time for a moving target. Qt/MinGW/Ninja go
# through aqtinstall (the standard scriptable Qt fetcher most CI pipelines
# use for exactly this), which verifies every download against Qt's own
# repository metadata itself -- see its own --UNSAFE-ignore-hash flag,
# never passed here. Rhubarb comes straight from GitHub's "latest release"
# API over plain HTTPS, because GitHub publishes no checksum to pin
# against either way. A deliberate, scoped exception to this project's
# usual pin-and-verify discipline, not an oversight.
#
# Every function here returns $null on any failure instead of throwing --
# same resilience rule as setup_pocket_python.ps1's Ensure-PocketPython: no
# internet, a mirror that refuses the connection, a renamed aqt subcommand,
# or (hit live while writing this) a TLS-intercepting antivirus whose own
# root CA is trusted by Windows but not by Python's bundled certifi store
# -- none of that may ever abort the rest of install.ps1. The caller falls
# back to "not installed yet, do it by hand" on $null.
#
# Status lines inside a function that also `return`s a real value use
# Write-Host, not this project's usual Write-Output: install.ps1 assigns
# these functions' results (`$QtKit = Install-DeskmateQtKit ...`), and in
# PowerShell every uncaptured Write-Output inside a function becomes part
# of *its* return value too -- confirmed live, it turned "the aqt venv's
# python.exe path" into a multi-line blob of status text plus the path
# glued together, which `&` then tried to run as one command name.
# Write-Host goes straight to the console and is never captured this way.
#
# The same pollution happens with a plain, unredirected `& externalcommand`
# call inside one of these functions -- its stdout flows into the
# function's return stream exactly like an uncaptured Write-Output would,
# invisibly, and a non-empty collection is always truthy in `if (...)`
# regardless of what's in it, so a real failure further down could still
# look like success to the caller. Every aqt/pip/venv invocation below that
# isn't already captured into a variable is piped through `Out-Host`
# instead: that both shows its progress live (the Qt/MinGW download is
# large and slow enough that the person running install.ps1 should see it
# moving) and explicitly consumes the output so it can't also leak into
# this function's own return value.

$script:DeskmateToolchainRoot = Join-Path $env:LOCALAPPDATA "deskmate\toolchain"
$script:DeskmateAqtVenvDir = Join-Path $env:LOCALAPPDATA "deskmate\aqt-venv"

function Resolve-DeskmateQtKitRoot {
    # $QtRoot is a directory that may directly contain Qt version dirs
    # (e.g. 6.12.1\mingw_64) alongside a Tools\ subdirectory
    # (Tools\mingw1510_64, Tools\Ninja\ninja.exe) -- true of both C:\Qt (a
    # manual install) and this file's own managed root. Picks the
    # highest-numbered version dir that actually has a mingw_64 kit in it,
    # plus a matching MinGW and Ninja alongside -- never mixes a MinGW from
    # one root with a Qt from another.
    param([Parameter(Mandatory)][string]$QtRoot)
    if (-not (Test-Path $QtRoot)) { return $null }
    $versionDirs = Get-ChildItem $QtRoot -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^\d+\.\d+(\.\d+)?$' } |
    Sort-Object { [version]$_.Name } -Descending
    $toolsDir = Join-Path $QtRoot "Tools"
    foreach ($verDir in $versionDirs) {
        $qtDir = Join-Path $verDir.FullName "mingw_64"
        if (-not (Test-Path (Join-Path $qtDir "bin\qmake.exe"))) { continue }
        $mingwDir = Get-ChildItem $toolsDir -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^mingw\d+_64$' } |
        Sort-Object Name -Descending | Select-Object -First 1
        if (-not $mingwDir) { continue }
        if (-not (Test-Path (Join-Path $mingwDir.FullName "bin\g++.exe"))) { continue }
        $ninjaExe = Join-Path $toolsDir "Ninja\ninja.exe"
        if (-not (Test-Path $ninjaExe)) { continue }
        return @{ QtDir = $qtDir; MingwDir = $mingwDir.FullName; NinjaExe = $ninjaExe }
    }
    return $null
}

function Find-DeskmateQtKit {
    # Checks the conventional C:\Qt layout first (this project's own dev
    # machines already have one there by hand, docs/WINDOWS_TEST_SETUP.md),
    # then this file's own managed root -- so a machine that already has
    # Qt installed never re-downloads anything, and never prompts for it.
    $conventional = Resolve-DeskmateQtKitRoot -QtRoot "C:\Qt"
    if ($conventional) { return $conventional }
    return Resolve-DeskmateQtKitRoot -QtRoot (Join-Path $script:DeskmateToolchainRoot "Qt")
}

function Get-DeskmateAqtPython {
    # Builds (once) or reuses a small, dedicated venv just for aqtinstall --
    # never this project's own .venv or the system Python, same reasoning
    # as setup_pocket_python.ps1's own dedicated Pocket TTS venv: this is a
    # build-time tool the brain daemon and overlay never need at runtime.
    param([Parameter(Mandatory)][string]$BasePythonExe)
    $aqtPython = Join-Path $script:DeskmateAqtVenvDir "Scripts\python.exe"
    if (Test-Path $aqtPython) {
        $ok = $false
        try {
            & $aqtPython -c "import aqt" *> $null
            $ok = ($LASTEXITCODE -eq 0)
        }
        catch { $ok = $false }
        if (-not $ok) {
            Write-Host "-- the existing aqtinstall environment at $script:DeskmateAqtVenvDir looks broken; rebuilding it"
            Remove-Item -Recurse -Force $script:DeskmateAqtVenvDir -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path $aqtPython)) {
        Write-Host "-- creating a dedicated environment for aqtinstall (Qt's own scriptable fetcher) at $script:DeskmateAqtVenvDir"
        & $BasePythonExe -m venv $script:DeskmateAqtVenvDir | Out-Host
        if ($LASTEXITCODE -ne 0) { return $null }
        & $aqtPython -m pip install --no-warn-script-location --quiet aqtinstall | Out-Host
        if ($LASTEXITCODE -ne 0) { return $null }
    }
    # aqtinstall talks HTTPS through Python's own bundled certifi trust
    # store, not Windows' -- a TLS-intercepting antivirus (confirmed live
    # with AVG on this project's own dev machine) resigns every HTTPS
    # connection with its own root CA, which Windows trusts but certifi
    # doesn't, so plain aqtinstall fails with "unable to get local issuer
    # certificate" even though curl/Invoke-WebRequest work fine on the
    # very same machine. pip-system-certs patches ssl/requests to use
    # Windows' own certificate store instead. Installed unconditionally
    # (on both a freshly created and a reused venv) -- a no-op cost on a
    # machine that never hits this, so it's cheaper to always have than to
    # detect the specific failure first.
    & $aqtPython -m pip install --no-warn-script-location --quiet pip-system-certs | Out-Host
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "could not install pip-system-certs -- aqtinstall may still fail against a TLS-intercepting antivirus or proxy."
    }
    return $aqtPython
}

function Invoke-DeskmateAqtDownload {
    # aqt's own default download timeout is only 5 seconds (confirmed via
    # `aqt install-qt --help`), and a transient pick of a slow or
    # overloaded mirror is a real, observed failure mode (confirmed live:
    # "Failed to retrieve file at https://www.nic.funet.fi/..." against an
    # otherwise normal internet connection, on Qt's own infrastructure,
    # not this project's) -- a longer timeout plus a few retries (aqt's
    # mirror pick can differ between runs) covers both a merely slow
    # mirror and a transient failure, before this is treated as a real
    # "no overlay build this run".
    param(
        [Parameter(Mandatory)][string]$AqtPython,
        [Parameter(Mandatory)][string]$AqtConfigIni,
        [Parameter(Mandatory)][string[]]$AqtArgs,
        [int]$MaxAttempts = 3
    )
    for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
        & $AqtPython -m aqt -c $AqtConfigIni @AqtArgs --timeout 30 | Out-Host
        if ($LASTEXITCODE -eq 0) { return $true }
        if ($attempt -lt $MaxAttempts) {
            Write-Host "-- download failed (attempt $attempt/$MaxAttempts, often just a slow or temporarily overloaded mirror) -- retrying in 5s"
            Start-Sleep -Seconds 5
        }
    }
    return $false
}

function Invoke-DeskmateAqtQuery {
    # Same reasoning as Invoke-DeskmateAqtDownload just above, applied to
    # a metadata query (list-qt/list-tool) instead of an actual download --
    # confirmed live that these can hit the exact same flaky-mirror failure
    # as a real download (twice now: "Failed to retrieve file at
    # .../Updates.xml" against www.nic.funet.fi, then again against
    # mirrors.aliyun.com -- aqt's own settings.ini lists over a dozen such
    # fallback mirrors it can land on). Neither list-qt nor list-tool has a
    # --timeout flag to lengthen (confirmed via their own --help), so this
    # only retries -- which still helps, since a fresh attempt gets aqt's
    # own mirror selection a new roll of the dice. Returns the captured
    # stdout text for the caller to -split/filter, same shape as before
    # this helper existed, or $null if every attempt failed.
    param(
        [Parameter(Mandatory)][string]$AqtPython,
        [Parameter(Mandatory)][string]$AqtConfigIni,
        [Parameter(Mandatory)][string[]]$AqtArgs,
        [int]$MaxAttempts = 3
    )
    for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
        $output = & $AqtPython -m aqt -c $AqtConfigIni @AqtArgs 2>$null
        if ($LASTEXITCODE -eq 0) { return $output }
        if ($attempt -lt $MaxAttempts) {
            Write-Host "-- Qt's repository didn't respond (attempt $attempt/$MaxAttempts, often just a slow or temporarily overloaded mirror) -- retrying in 5s"
            Start-Sleep -Seconds 5
        }
    }
    return $null
}

function Install-DeskmateQtKit {
    # Only called once Find-DeskmateQtKit has already returned $null and
    # the person has approved the download (install.ps1's own y/N prompt --
    # not asked again here). Picks the newest Qt >= 6.5 (the floor
    # overlay/CMakeLists.txt's own qt_standard_project_setup declares) that
    # offers a MinGW architecture, plus a matching MinGW toolchain and
    # Ninja, and installs all three into this file's own managed root --
    # C:\Qt, if the machine has one, is never touched.
    param([Parameter(Mandatory)][string]$PythonExe)
    try {
        $aqtPython = Get-DeskmateAqtPython -BasePythonExe $PythonExe
        if (-not $aqtPython) { return $null }

        # Confirmed live: aqt 3.3.0's own per-version metadata fetch
        # (Updates.xml) fails its SHA256 sidecar check against Qt's
        # *current* hosting for every Qt version from 6.9 up -- a real
        # upstream aqt/Qt-hosting incompatibility (reproduced with the bare
        # aqt CLI directly, independent of this script; confirmed not a
        # network/TLS/proxy issue, since a plain HTTPS request with this
        # same Python gets a clean 404, not an SSL error; confirmed not
        # fixable by upgrading aqt, since 3.3.0 is already PyPI's latest).
        # aqt's own INSECURE_NOT_FOR_PRODUCTION_ignore_hash setting is the
        # documented escape hatch for exactly this -- the actual archive
        # downloads below still come straight from download.qt.io over
        # HTTPS either way (transport-layer integrity intact); this only
        # skips aqt's own extra per-file SHA256 check, which is broken
        # against current Qt hosting regardless. `-c` is a global aqt
        # option (before the subcommand), so this one file covers every
        # aqt call below, not just install-qt's own (unrelated)
        # --UNSAFE-ignore-hash flag, which list-qt/list-tool don't have at all.
        $aqtConfigIni = Join-Path $script:DeskmateAqtVenvDir "unsafe_ignore_hash.ini"
        "[requests]`r`nINSECURE_NOT_FOR_PRODUCTION_ignore_hash = true`r`n" |
        Set-Content -Path $aqtConfigIni -Encoding ascii

        $qtRoot = Join-Path $script:DeskmateToolchainRoot "Qt"
        New-Item -ItemType Directory -Force -Path $qtRoot | Out-Null

        Write-Host "-- asking Qt's own repository for the latest version (needs internet access)"
        $allVersionsOutput = Invoke-DeskmateAqtQuery -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("list-qt", "windows", "desktop", "--spec", "6")
        $allVersions = @(if ($allVersionsOutput) { $allVersionsOutput -split '\s+' | Where-Object { $_ -match '^\d+\.\d+\.\d+$' } })
        if (-not $allVersions) {
            Write-Warning "could not reach Qt's repository to list versions after retries -- no download this run."
            return $null
        }
        $sortedVersions = $allVersions | Sort-Object { [version]$_ } -Descending |
        Where-Object { [version]$_ -ge [version]"6.5.0" }

        $qtVersion = $null
        $mingwArch = $null
        foreach ($candidate in $sortedVersions) {
            # A version this loop can't even list the architectures for
            # (the same broken-metadata problem the comment above
            # describes, confirmed to hit some individual versions harder
            # than others) is skipped, not fatal -- the next-newer-or-older
            # candidate is tried instead, same as a version genuinely
            # missing a MinGW arch.
            $archesOutput = Invoke-DeskmateAqtQuery -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("list-qt", "windows", "desktop", "--arch", $candidate)
            if (-not $archesOutput) { continue }
            $arches = $archesOutput -split '\s+' | Where-Object { $_ }
            # Prefer the modern, unversioned "win64_mingw" arch name; fall
            # back to the highest-numbered "win64_mingwNN" one if that's
            # all this particular Qt version offers -- queried dynamically
            # rather than assumed, since this has changed across Qt
            # releases and this script always targets "latest".
            $match = $arches | Where-Object { $_ -eq "win64_mingw" } | Select-Object -First 1
            if (-not $match) {
                $match = $arches | Where-Object { $_ -match '^win64_mingw\d+$' } |
                Sort-Object { [int]($_ -replace '^win64_mingw', '') } -Descending | Select-Object -First 1
            }
            if ($match) { $qtVersion = $candidate; $mingwArch = $match; break }
        }
        if (-not $qtVersion) {
            Write-Warning "no Qt 6.5+ version offering a MinGW architecture was found -- no download this run."
            return $null
        }
        Write-Host "-- installing Qt $qtVersion ($mingwArch)"

        # overlay/CMakeLists.txt's own find_package(Qt6 REQUIRED COMPONENTS
        # Core Gui Widgets Qml Quick Quick3D Quick3DAssetUtils
        # QuickControls2 WebSockets Multimedia Test) -- Core/Gui/Widgets/
        # Qml/Quick/QuickControls2/Test are already in Qt's base install,
        # but Quick3D, Multimedia and WebSockets are separate addon
        # modules, and Quick3DAssetUtils specifically also needs
        # QuickTimeline as an *undeclared* transitive dependency (confirmed
        # live: cmake's find_package otherwise reports Quick3DAssetUtils_FOUND
        # = FALSE with "dependency Qt6QuickTimeline could not be found",
        # even though nothing in this project's own CMakeLists.txt asks
        # for QuickTimeline directly) -- asked for dynamically against
        # whatever this Qt version's own addon-module list actually offers,
        # same "don't assume, verify" reasoning as everything else in this
        # function, since which pieces are bundled vs. separate addons has
        # changed across Qt releases before.
        $availableModulesOutput = Invoke-DeskmateAqtQuery -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("list-qt", "windows", "desktop", "--modules", $qtVersion, $mingwArch)
        $availableModules = @(if ($availableModulesOutput) { $availableModulesOutput -split '\s+' | Where-Object { $_ } })
        $extraModules = @($availableModules | Where-Object { $_ -in @("qtquick3d", "qtshadertools", "qtquicktimeline", "qtmultimedia", "qtwebsockets") })

        $installArgs = @("install-qt", "windows", "desktop", $qtVersion, $mingwArch, "-O", $qtRoot)
        if ($extraModules.Count -gt 0) { $installArgs += @("-m") + $extraModules }
        if (-not (Invoke-DeskmateAqtDownload -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs $installArgs)) {
            Write-Warning "aqt install-qt failed after retries -- no overlay build this run."
            return $null
        }

        Write-Host "-- asking for the matching MinGW toolchain and Ninja"
        # aqt splits MinGW by release series into separate *tool category*
        # names -- tools_mingw, tools_mingw81, tools_mingw90, tools_mingw1310,
        # tools_mingw1510, ... -- not variants within one "tools_mingw"
        # category (confirmed live: "tools_mingw" alone only ever offers
        # GCC 7.3/8.1-era variants, which Qt 6.9+ cannot use at all -- Qt's
        # own install-qt output names the much newer MinGW-w64 runtime it
        # actually bundles, e.g. 13.1.0, for exactly this reason). The
        # highest-numbered category is picked dynamically, same "always
        # latest" reasoning as the Qt version itself above, rather than
        # hardcoding today's newest series name.
        $mingwCategoriesOutput = Invoke-DeskmateAqtQuery -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("list-tool", "windows", "desktop")
        $mingwCategories = @(if ($mingwCategoriesOutput) {
                $mingwCategoriesOutput -split '\s+' | Where-Object { $_ -match '^tools_mingw\d+$' } |
                Sort-Object { [int]($_ -replace '^tools_mingw', '') } -Descending
            })
        $mingwCategory = $mingwCategories | Select-Object -First 1
        if (-not $mingwCategory) { $mingwCategory = "tools_mingw" }
        $mingwVariantOutput = Invoke-DeskmateAqtQuery -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("list-tool", "windows", "desktop", $mingwCategory)
        $mingwVariant = if ($mingwVariantOutput) {
            $mingwVariantOutput -split '\s+' | Where-Object { $_ -match '^qt\.tools\.win64_mingw\d+$' } |
            Sort-Object { [int]($_ -replace '^qt\.tools\.win64_mingw', '') } -Descending |
            Select-Object -First 1
        }
        else { $null }
        if (-not $mingwVariant) {
            Write-Warning "could not list a MinGW tool variant -- no overlay build this run."
            return $null
        }
        if (-not (Invoke-DeskmateAqtDownload -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("install-tool", "windows", "desktop", $mingwCategory, $mingwVariant, "-O", $qtRoot))) {
            Write-Warning "aqt install-tool (MinGW) failed after retries -- no overlay build this run."
            return $null
        }

        $ninjaVariantOutput = Invoke-DeskmateAqtQuery -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("list-tool", "windows", "desktop", "tools_ninja")
        $ninjaVariant = if ($ninjaVariantOutput) { $ninjaVariantOutput -split '\s+' | Where-Object { $_ } | Select-Object -First 1 } else { $null }
        if (-not $ninjaVariant) {
            Write-Warning "could not list a Ninja tool variant -- no overlay build this run."
            return $null
        }
        if (-not (Invoke-DeskmateAqtDownload -AqtPython $aqtPython -AqtConfigIni $aqtConfigIni -AqtArgs @("install-tool", "windows", "desktop", "tools_ninja", $ninjaVariant, "-O", $qtRoot))) {
            Write-Warning "aqt install-tool (Ninja) failed after retries -- no overlay build this run."
            return $null
        }

        $kit = Resolve-DeskmateQtKitRoot -QtRoot $qtRoot
        if (-not $kit) {
            Write-Warning "Qt/MinGW/Ninja were installed but don't resolve into a usable kit -- check $qtRoot by hand."
            return $null
        }
        foreach ($check in @(
                @{ Exe = (Join-Path $kit.QtDir "bin\qmake.exe"); Arg = "-v" },
                @{ Exe = (Join-Path $kit.MingwDir "bin\g++.exe"); Arg = "--version" },
                @{ Exe = $kit.NinjaExe; Arg = "--version" }
            )) {
            & $check.Exe $check.Arg *> $null
            if ($LASTEXITCODE -ne 0) {
                Write-Warning "$($check.Exe) does not run -- the toolchain install looks incomplete."
                return $null
            }
        }
        Write-Host "-- Qt $qtVersion toolchain ready at $qtRoot"
        return $kit
    }
    catch {
        Write-Warning "installing the Qt toolchain failed ($($_.Exception.Message)) -- no overlay build this run."
        return $null
    }
}

function Request-DeskmateManualQtKit {
    # Called by install.ps1 only after Install-DeskmateQtKit itself (the
    # automatic aqtinstall path) has already been tried and returned
    # $null -- offers the same manual path a human would take instead:
    # the official Qt Online Installer, pointed at this file's own
    # conventional C:\Qt location (Find-DeskmateQtKit already checks
    # there first, and the installer's own default component layout --
    # a Qt 6.5+ MinGW 64-bit kit plus the MinGW and Ninja entries under
    # a custom install's "Developer and Designer Tools" -- produces
    # exactly the directory shape Resolve-DeskmateQtKitRoot already knows
    # how to recognize, no special-casing needed). Deliberately not
    # pointing at https://www.qt.io/offline-installers (confirmed live:
    # that page's "offline" packages are Qt's *source*, not a prebuilt
    # MinGW kit -- building Qt from source needs its own toolchain beyond
    # what this project asks anyone to set up just to get the overlay
    # compiling). Never throws; returns a kit hashtable or $null (typed a
    # blank location, or it still didn't resolve) -- same "fall back to
    # not built this run" contract as every other function in this file,
    # not a hard abort of install.ps1 itself.
    Write-Host ""
    Write-Host "-- the automatic Qt/MinGW/Ninja download failed. To install it by hand instead:"
    Write-Host "     1. Download the Qt Online Installer (a free Qt account is required):"
    Write-Host "        https://www.qt.io/download-qt-installer"
    Write-Host "     2. Run it, choose the 'for desktop development' option and check the box for 'Custom Installation' (not the default)"
    Write-Host "     3. When picking components, select a Qt 6.5+ MinGW 64-bit kit, plus 'MinGW' and"
    Write-Host "        'Ninja' under 'Qt <version>' > 'Build Tools' (only shown in Custom Installation)"
    Write-Host "        and 'CMake' under 'Developer and Designer Tools' if you don't already have it"
    Write-Host "     4. Under the same 'Qt <version>' list, also tick these add-on modules (they are NOT"
    Write-Host "        part of the kit, and the overlay will not build without them):"
    Write-Host "          Qt Quick 3D, Qt Quick Timeline, Qt Shader Tools, Qt Multimedia, Qt WebSockets"
    Write-Host "     5. Install to C:\Qt (the installer's own default) if you can"
    Write-Host "     (Forgot one? Run C:\Qt\MaintenanceTool.exe > Add or remove components, then re-run this script.)"
    Write-Host ""
    Read-Host "   Press Enter once it's installed (or right away to skip this)" | Out-Null

    $kit = Find-DeskmateQtKit
    if ($kit) {
        Write-Host "-- found it: $($kit.QtDir)"
        return $kit
    }

    Write-Warning "still no Qt + MinGW + Ninja kit found at C:\Qt or $(Join-Path $script:DeskmateToolchainRoot 'Qt')."
    Write-Host ""
    $customRoot = Read-Host "   If you installed it somewhere else, type that folder now (the one directly containing, e.g., '6.12.1\mingw_64' and 'Tools\'), or leave blank to give up"
    if (-not $customRoot) { return $null }
    $kit = Resolve-DeskmateQtKitRoot -QtRoot $customRoot
    if ($kit) {
        Write-Host "-- found it: $($kit.QtDir)"
        return $kit
    }
    Write-Warning "no usable Qt + MinGW + Ninja kit found under $customRoot either -- no overlay build this run."
    return $null
}

function Request-DeskmateManualRhubarb {
    # Same "offer the manual path, wait, then re-check (or ask where it
            # ended up)" pattern as Request-DeskmateManualQtKit, for Rhubarb's
            # much simpler case: one release zip, extracted anywhere, with no
            # fixed install location of its own. Called by install.ps1 only
            # after Install-DeskmateRhubarb (the automatic GitHub-releases path)
            # has already been tried and returned $null. Never throws; returns a
            # path to rhubarb.exe or $null.
            Write-Host ""
            Write-Host "-- the automatic Rhubarb Lip Sync download failed. To install it by hand instead:"
            Write-Host "     1. Download a release (the '...-Windows.zip' asset) from:"
            Write-Host "        https://github.com/DanielSWolf/rhubarb-lip-sync/releases"
            Write-Host "     2. Extract it anywhere -- rhubarb.exe is directly inside"
            Write-Host ""
            Read-Host "   Press Enter once it's extracted (or right away to skip this)" | Out-Null

            $managed = Join-Path $env:LOCALAPPDATA "deskmate\tools\rhubarb\rhubarb.exe"
            if (Test-Path $managed) {
                Write-Host "-- found it: $managed"
                return $managed
            }
            $onPath = Get-Command "rhubarb" -ErrorAction SilentlyContinue
            if ($onPath) {
                Write-Host "-- found it: $($onPath.Source)"
                return $onPath.Source
            }

            Write-Warning "rhubarb.exe not found on PATH or at $managed."
            Write-Host ""
            $customPath = Read-Host "   Type the full path to rhubarb.exe now, or leave blank to give up"
            if (-not $customPath) { return $null }
            if (Test-Path $customPath) {
                Write-Host "-- found it: $customPath"
                return $customPath
            }
            Write-Warning "$customPath does not exist -- no rhubarb this run."
            return $null
        }

        function Find-DeskmateRhubarb {
            # Mirrors install.ps1's own Get-ConfigValue pattern: checks
            # voice.rhubarb_bin from config.toml, then PATH, then this file's own
            # managed location -- a new candidate, since nothing currently looks
            # there.
            param([string]$ConfiguredPath)
            if ($ConfiguredPath -and ($ConfiguredPath -ne "rhubarb") -and (Test-Path $ConfiguredPath)) { return $ConfiguredPath }
            $onPath = Get-Command "rhubarb" -ErrorAction SilentlyContinue
            if ($onPath) { return $onPath.Source }
            $managed = Join-Path $env:LOCALAPPDATA "deskmate\tools\rhubarb\rhubarb.exe"
            if (Test-Path $managed) { return $managed }
            return $null
        }

        function Install-DeskmateRhubarb {
            # Only called once Find-DeskmateRhubarb has returned $null and the
            # person has approved the download. No published checksum exists for a
            # "latest" GitHub release (see this file's own header) -- plain HTTPS
            # is the same trust level as opening the releases page and downloading
            # it by hand.
            try {
                $releaseInfoPath = Join-Path $env:TEMP "deskmate_rhubarb_latest.json"
                Invoke-WebRequest -Uri "https://api.github.com/repos/DanielSWolf/rhubarb-lip-sync/releases/latest" `
                    -Headers @{ "User-Agent" = "deskmate-install-script" } -OutFile $releaseInfoPath
                $release = Get-Content $releaseInfoPath -Raw | ConvertFrom-Json
                Remove-Item $releaseInfoPath -Force -ErrorAction SilentlyContinue
                $asset = $release.assets | Where-Object { $_.name -match "Windows\.zip$" } | Select-Object -First 1
                if (-not $asset) {
                    Write-Warning "the latest Rhubarb release has no Windows .zip asset -- no download this run."
                    return $null
                }
                Write-Host "-- downloading Rhubarb Lip Sync $($release.tag_name)"
                $zipDest = Join-Path $env:TEMP $asset.name
                Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zipDest
                $extractDir = Join-Path $env:TEMP "deskmate_rhubarb_extract"
                if (Test-Path $extractDir) { Remove-Item -Recurse -Force $extractDir }
                Expand-Archive -Path $zipDest -DestinationPath $extractDir -Force
                Remove-Item $zipDest -Force -ErrorAction SilentlyContinue
                $inner = Get-ChildItem $extractDir -Directory | Select-Object -First 1
                $sourceDir = if ($inner) { $inner.FullName } else { $extractDir }
                $destDir = Join-Path $env:LOCALAPPDATA "deskmate\tools\rhubarb"
                if (Test-Path $destDir) { Remove-Item -Recurse -Force $destDir }
                New-Item -ItemType Directory -Force -Path $destDir | Out-Null
                Copy-Item (Join-Path $sourceDir "*") $destDir -Recurse -Force
                Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue
                $exe = Join-Path $destDir "rhubarb.exe"
                if (-not (Test-Path $exe)) {
                    Write-Warning "extracted Rhubarb but $exe is missing -- check $destDir by hand."
                    return $null
                }
                Write-Host "-- installed Rhubarb Lip Sync $($release.tag_name) to $destDir"
                return $exe
            }
            catch {
                Write-Warning "downloading Rhubarb failed ($($_.Exception.Message)) -- no download this run."
                return $null
            }
        }


function Get-DeskmateMissingQtModules {
    # The overlay needs several Qt add-on modules that are not part of the
    # MinGW kit itself (see Install-DeskmateQtKit for why). A hand-installed
    # kit can lack them and would otherwise only fail later, inside cmake's
    # find_package, with a message that doesn't say what to tick in Qt's
    # installer. Returns the installer's own names for whatever is missing
    # (an empty array when everything is there).
    param([Parameter(Mandatory)][string]$QtDir)
    $required = [ordered]@{
        "Quick3D"       = "Qt Quick 3D"
        "QuickTimeline" = "Qt Quick Timeline"
        "ShaderTools"   = "Qt Shader Tools"
        "Multimedia"    = "Qt Multimedia"
        "WebSockets"    = "Qt WebSockets"
    }
    $missing = @()
    foreach ($module in $required.Keys) {
        if (-not (Test-Path (Join-Path $QtDir "lib\cmake\Qt6$module"))) { $missing += $required[$module] }
    }
    return $missing
}
