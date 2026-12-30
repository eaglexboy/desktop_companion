# Launches a console-subsystem executable with no visible console window --
# the Windows-side way to make it behave like a systemd unit, which never
# opens a window for a unit's stdout either.
#
# Why this exists at all: a Scheduled Task's own "Hidden" setting
# (New-ScheduledTaskSettingsSet -Hidden) hides the *task* from the Task
# Scheduler UI -- confirmed live, it does nothing to suppress the console
# window Windows actually opens for a console-subsystem exe (python.exe
# included) run at logon. Running python.exe as pythonw.exe instead was
# tried and rejected: confirmed live, deskmate-brain exited immediately
# (code 1) under pythonw, for reasons not investigated further -- not a
# safe drop-in. What does work, confirmed live: a parent PowerShell started
# with -WindowStyle Hidden shares its (hidden) console with whatever
# console-subsystem child it execs, so the child never shows one either.
#
# This script is that parent, invoked as:
#   powershell.exe -NoProfile -WindowStyle Hidden -File run_hidden.ps1 <args...>
# rather than building a nested -Command string: Task Scheduler's own
# Arguments field is parsed into argv exactly once this way (the same
# single parse that already works for every unwrapped task today), so an
# argument a real exe needs double-quoted for its own sake (a path with a
# space) is never re-quoted or re-escaped by a second layer -- install.ps1
# already documented PowerShell mangling embedded quotes once a second
# layer of re-quoting gets involved; this avoids that class of bug
# entirely by never introducing a second layer.
#
# A leading argument of the form "ENV:NAME=VALUE" sets that environment
# variable for the child process and is consumed, not passed through --
# this is how a Pocket TTS task sets POCKET_TTS_MODEL/_PORT/etc. without
# cmd.exe's own "set X=Y&& ..." chaining, which this script does not need.
# A leading argument of the form "LOG:PATH" (any number, mixed freely with
# ENV: ones) merges the real executable's stdout+stderr into that file
# instead of leaving them to vanish into this wrapper's own (hidden, and
# otherwise unread) console -- see below. The first argument that isn't in
# either form is the real executable; every argument after it is passed
# through to that executable unchanged.

# Belt-and-suspenders: confirmed live, deskmate-brain's own console was
# visible on screen even though deskmate-status and deskmate-resources-
# agent's consoles (registered and launched the exact same way, via the
# same -WindowStyle Hidden, at the same moment) were correctly invisible --
# so -WindowStyle Hidden passed to Task Scheduler's own powershell.exe
# action is not reliably enough on its own. Hiding this script's own
# console window directly, rather than trusting the caller's WindowStyle,
# fixes that regardless of why it happened for that one task and not the
# others. GetConsoleWindow returns NULL (no-op below) when this script is
# run some other way that has no console at all (e.g. already hidden
# successfully, or run from a non-console host), so this is always safe.
Add-Type -Name Win32 -Namespace DeskmateHidden -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
'@
$consoleWindow = [DeskmateHidden.Win32]::GetConsoleWindow()
if ($consoleWindow -ne [IntPtr]::Zero) {
    [void][DeskmateHidden.Win32]::ShowWindow($consoleWindow, 0)  # SW_HIDE
}

$rest = $args
$LogFile = $null
while ($rest.Count -gt 0 -and $rest[0] -match '^(ENV:[^=]+=.*|LOG:.+)$') {
    if ($rest[0] -match '^LOG:(.+)$') {
        $LogFile = $Matches[1]
    }
    elseif ($rest[0] -match '^ENV:([^=]+)=(.*)$') {
        if ($Matches[1] -eq "PATH") {
            # Prepended to the task's own inherited PATH, never a flat
            # replacement: a caller passing "ENV:PATH=..." wants to add
            # directories (e.g. deskmate-overlay's Qt/MinGW/Ninja bin dirs --
            # install.ps1), not discard System32 etc. Reading it back via
            # GetEnvironmentVariable rather than $env:PATH so this still works
            # if PATH is set more than once in the same ENV: chain.
            $priorPath = [System.Environment]::GetEnvironmentVariable("PATH")
            [System.Environment]::SetEnvironmentVariable("PATH", "$($Matches[2]);$priorPath")
        }
        else {
            [System.Environment]::SetEnvironmentVariable($Matches[1], $Matches[2])
        }
    }
    # The @(...) must wrap the WHOLE if/else, not just one branch: PowerShell
    # unwraps a 1-element array down to a bare scalar string when an if/else
    # used as a value-returning expression produces exactly one item, even if
    # that one item was itself already an array wrapped in @() -- confirmed
    # live (PSVersion 5.1.19041.6456). Splatting that scalar string with
    # @exeArgs below then explodes it one CHARACTER per argument instead of
    # passing it whole -- this is exactly what made Pocket TTS's python.exe
    # see a script path of just "C" (the first character) when exactly one
    # argument followed the executable.
    $rest = @(if ($rest.Count -gt 1) { $rest[1..($rest.Count - 1)] } else { @() })
}
if ($rest.Count -lt 1) {
    Write-Error "run_hidden.ps1: no executable given (only ENV:/LOG: assignments, or no arguments at all)"
    exit 1
}
$exe = $rest[0]
$exeArgs = @(if ($rest.Count -gt 1) { $rest[1..($rest.Count - 1)] } else { @() })

if ($LogFile) {
    # A console-subsystem child's stdout/stderr otherwise go to this
    # wrapper's own console -- hidden above, and never read by anything,
    # Task Scheduler included (unlike systemd, which journals a unit's
    # output for free on Linux; see status_page/app.py's own comment on
    # why Windows has no equivalent). Pocket TTS is the first caller of
    # this: it is third-party code that never calls brain/logsetup.py's
    # own configure_logging(), so without this its process has no log at
    # all on Windows, even though the Admin app already knows to look for
    # one (brain.logsetup.log_path(), the same file every deskmate-owned
    # process writes to).
    #
    # Routed through cmd.exe's own "> file 2>&1", not PowerShell's: with a
    # native exe, PowerShell's `2>&1` captured into a variable/pipeline
    # wraps each stderr line in an ErrorRecord and flips $? to false even
    # on a clean exit -- irrelevant here since cmd.exe, not this script,
    # does the actual redirecting, the same real OS-level handle merge a
    # plain shell would do. Confirmed live, including a path/argument with
    # an embedded space (install.ps1's own PATH is one such case).
    #
    # Overwritten, not appended, on every launch: this wrapper runs once
    # per Task Scheduler start *or* restart, so appending forever would
    # grow this file without bound (brain's own logs are capped via
    # RotatingFileHandler -- logsetup.py -- which third-party code like
    # Pocket's has no way to opt into); the Admin app's log pane already
    # tails live, so only the current run's output needs to be there.
    New-Item -ItemType Directory -Force -Path (Split-Path $LogFile -Parent) | Out-Null
    $quoted = (@($exe) + $exeArgs) | ForEach-Object { '"' + ($_ -replace '"', '""') + '"' }
    & cmd.exe /c "$($quoted -join ' ') > `"$LogFile`" 2>&1"
    exit $LASTEXITCODE
}

& $exe @exeArgs
# For a console-subsystem exe (python.exe), `&` above already blocked until
# it exited -- $LASTEXITCODE is its real exit code, and the code below
# never finds a matching process (it has already exited), so this changes
# nothing for brain/status/resources-agent/pocket-tts.
#
# For a GUI-subsystem exe, `&` does NOT wait the same way -- confirmed
# live: deskmate-overlay's own Scheduled Task reported LastTaskResult=0 and
# State=Ready within moments of starting, while deskmate_overlay.exe itself
# kept running for the rest of the session, never actually connecting to
# the brain from Task Scheduler's point of view even though it was working
# fine. Since Task Scheduler's "Running"/"Ready" state is driven entirely
# by whether THIS wrapper process is still alive, exiting here immediately
# left it permanently wrong. Waits on the real process by exact image name
# instead -- not a generic "is $exe a GUI exe" check, and deliberately not
# a bare Get-Process -Name for whatever $exe happens to be: this project
# only ever launches one GUI-subsystem exe through this wrapper, and
# matching e.g. python.exe the same way would be unsafe (an unrelated
# python.exe process already running elsewhere on the machine could match
# instead of the one this script just started).
if ((Split-Path $exe -Leaf) -ieq "deskmate_overlay.exe") {
    $overlay = Get-Process -Name "deskmate_overlay" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($overlay) {
        $overlay.WaitForExit()
        exit $overlay.ExitCode
    }
}
exit $LASTEXITCODE
