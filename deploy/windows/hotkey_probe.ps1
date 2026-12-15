# Tests whether a global shortcut string (the same syntax config.toml's
# [shortcuts] table uses, e.g. "Ctrl+Alt+D") is actually free to claim on
# this machine, by registering it for real with RegisterHotKey and
# immediately releasing it -- the only way to know for certain, since
# Windows has no API to list another process's registered hotkeys.
#
# Mirrors overlay/src/shortcut_manager_windows.cpp's own parsing exactly
# (same modifier names -> same MOD_* flags, same single-key -> VK mapping),
# so a combo that tests available here is guaranteed to parse the same way
# there -- this never approves something the overlay would then refuse to
# register for a different reason.
#
# Dot-sourced by install.ps1 and setup_deskmate.ps1 (docs/ADR_WINDOWS_PORT.md
# section 2.3): both seed [shortcuts] defaults once, on a fresh install, and
# both need to catch a default that's already claimed by something else on
# this machine before it ever reaches config.toml silently broken.

if (-not ("DeskmateHotkeyProbe" -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class DeskmateHotkeyProbe {
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool UnregisterHotKey(IntPtr hWnd, int id);
}
"@
}

# MOD_* flags (winuser.h); MOD_NOREPEAT is part of every real registration
# the overlay makes, so it's included here too -- it doesn't change which
# combos conflict, but keeps this probe honest about what gets registered.
$script:DeskmateHotkeyModNames = @{
    "ctrl" = 0x0002; "control" = 0x0002
    "alt" = 0x0001
    "shift" = 0x0004
    "meta" = 0x0008; "win" = 0x0008; "super" = 0x0008
}
$script:DeskmateHotkeyModNoRepeat = 0x4000

# Named keys shortcut_manager_windows.cpp's vkFromQtKey() maps explicitly;
# A-Z/0-9 and F1-F24 are handled separately below, the same way it does.
$script:DeskmateHotkeyNamedKeys = @{
    "escape" = 0x1B; "tab" = 0x09; "space" = 0x20; "return" = 0x0D; "enter" = 0x0D
    "backspace" = 0x08; "delete" = 0x2E; "insert" = 0x2D; "home" = 0x24; "end" = 0x23
    "pageup" = 0x21; "pagedown" = 0x22; "left" = 0x25; "right" = 0x27; "up" = 0x26; "down" = 0x28
}

function ConvertTo-DeskmateHotkey {
    # Parses e.g. "Ctrl+Alt+D" into @{ Mods = <uint32>; Vk = <uint32> }, or
    # $null if it isn't a single key with modifiers RegisterHotKey
    # understands (same restriction the overlay itself has).
    param([Parameter(Mandatory)][string]$KeySequence)
    $parts = ($KeySequence -split '\+') | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne "" }
    if ($parts.Count -lt 1) { return $null }
    $keyPart = $parts[-1]
    $mods = $script:DeskmateHotkeyModNoRepeat
    for ($i = 0; $i -lt $parts.Count - 1; $i++) {
        $name = $parts[$i].ToLowerInvariant()
        if (-not $script:DeskmateHotkeyModNames.ContainsKey($name)) { return $null }
        $mods = $mods -bor $script:DeskmateHotkeyModNames[$name]
    }
    $vk = 0
    if ($keyPart.Length -eq 1 -and $keyPart -match '^[A-Za-z0-9]$') {
        $vk = [uint32][byte][char]$keyPart.ToUpperInvariant()[0]
    }
    elseif ($keyPart -match '^[Ff](([1-9])|(1[0-9])|(2[0-4]))$') {
        $vk = [uint32](0x70 + [int]$keyPart.Substring(1) - 1)   # VK_F1 = 0x70
    }
    elseif ($script:DeskmateHotkeyNamedKeys.ContainsKey($keyPart.ToLowerInvariant())) {
        $vk = [uint32]$script:DeskmateHotkeyNamedKeys[$keyPart.ToLowerInvariant()]
    }
    else {
        return $null
    }
    return @{ Mods = [uint32]$mods; Vk = $vk }
}

function Test-DeskmateHotkeyAvailable {
    # $true only if this combo isn't already registered by any other
    # process on this session right now. Registers then immediately
    # unregisters -- it never stays claimed, so it can't itself cause the
    # conflict it's checking for.
    param([Parameter(Mandatory)][string]$KeySequence)
    $hk = ConvertTo-DeskmateHotkey $KeySequence
    if (-not $hk) { return $false }
    $testId = 0x4357  # arbitrary; never left registered either way
    $ok = [DeskmateHotkeyProbe]::RegisterHotKey([IntPtr]::Zero, $testId, $hk.Mods, $hk.Vk)
    if ($ok) { [DeskmateHotkeyProbe]::UnregisterHotKey([IntPtr]::Zero, $testId) | Out-Null }
    return $ok
}

function Read-DeskmateWorkingHotkey {
    # Tests $Default; returns it immediately, with no prompt, if it's
    # already free. Otherwise explains that something else already has it
    # and asks for a replacement, looping until one tests free or the
    # person chooses to keep the conflicting default anyway (blank input) --
    # never blocks the rest of setup on this alone.
    param(
        [Parameter(Mandatory)][string]$Label,
        [Parameter(Mandatory)][string]$Default
    )
    if (Test-DeskmateHotkeyAvailable $Default) {
        return $Default
    }
    Write-Warning "$Label shortcut '$Default' is already claimed by another running application on this machine -- it will not respond to the key as set."
    while ($true) {
        $answer = Read-Host "Enter a different shortcut for $Label (e.g. Ctrl+Alt+K), or press Enter to keep '$Default' anyway"
        if (-not $answer) {
            Write-Warning "Keeping '$Default' -- fix the conflict later by editing [shortcuts] in config.toml, or by closing/reconfiguring whatever else has claimed it."
            return $Default
        }
        if (Test-DeskmateHotkeyAvailable $answer) {
            Write-Output "-- '$answer' is free, using it for $Label"
            return $answer
        }
        Write-Warning "'$answer' also looks claimed (or isn't a shortcut RegisterHotKey understands -- one key plus Ctrl/Alt/Shift/Win). Try another."
    }
}
