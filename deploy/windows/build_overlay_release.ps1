# Builds the overlay in Release mode and runs windeployqt against it, so
# the result runs on a machine with no Qt or MinGW installed at all --
# unlike overlay\build_win (the dev build), which only runs because Qt's
# and MinGW's own bin directories happen to be on this machine's PATH.
#
# This is the end-user installer's (docs/ADR_WINDOWS_PORT.md section 2.10)
# own build step for the overlay: build_installer.ps1 copies
# overlay\build_win_release\* as-is into the staged tree. Not needed to
# develop or test the overlay day to day -- keep using build_win for that.
#
# Usage: powershell -File deploy\windows\build_overlay_release.ps1
#   [-QtDir C:\Qt\6.12.1\mingw_64] [-MingwDir C:\Qt\Tools\mingw1510_64]
#   [-NinjaExe C:\Qt\Tools\Ninja\ninja.exe]
#
# The defaults match this project's own dev machine (docs/WINDOWS_TEST_SETUP.md,
# git-ignored) -- pass the three parameters if yours differ.

param(
    [string]$QtDir = "C:\Qt\6.12.1\mingw_64",
    [string]$MingwDir = "C:\Qt\Tools\mingw1510_64",
    [string]$NinjaExe = "C:\Qt\Tools\Ninja\ninja.exe"
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$OverlayDir = Join-Path $RepoRoot "overlay"
$BuildDir = Join-Path $OverlayDir "build_win_release"

foreach ($p in @($QtDir, $MingwDir, $NinjaExe)) {
    if (-not (Test-Path $p)) { throw "not found: $p -- pass the matching -QtDir/-MingwDir/-NinjaExe" }
}

$env:PATH = "$MingwDir\bin;$(Split-Path $NinjaExe);$env:PATH"

# Qt's installer puts CMake in <Qt root>\Tools\CMake_64\bin but never adds it
# to PATH; use it for this run when no other cmake is available.
if (-not (Get-Command cmake -ErrorAction SilentlyContinue)) {
    $QtCMakeBin = Join-Path (Split-Path (Split-Path $NinjaExe)) "CMake_64\bin"
    if (Test-Path (Join-Path $QtCMakeBin "cmake.exe")) { $env:PATH = "$QtCMakeBin;$env:PATH" }
}
if (-not (Get-Command cmake -ErrorAction SilentlyContinue)) {
    throw "cmake not found on PATH or under Qt's Tools\CMake_64. Tick CMake in Qt's MaintenanceTool, or run 'winget install Kitware.CMake', then open a new terminal."
}

Write-Output "-- configuring $BuildDir (Release)"
cmake -S $OverlayDir -B $BuildDir -G Ninja `
    -DCMAKE_BUILD_TYPE=Release `
    -DCMAKE_PREFIX_PATH="$QtDir" `
    -DCMAKE_CXX_COMPILER="$MingwDir\bin\g++.exe" `
    -DCMAKE_C_COMPILER="$MingwDir\bin\gcc.exe" `
    -DCMAKE_MAKE_PROGRAM="$NinjaExe"
if ($LASTEXITCODE -ne 0) { throw "cmake configure failed" }

Write-Output "-- building deskmate_overlay (Release)"
cmake --build $BuildDir --target deskmate_overlay -j 8
if ($LASTEXITCODE -ne 0) { throw "cmake build failed" }

Write-Output "-- running windeployqt (gathers Qt + MinGW runtime DLLs next to the exe)"
Push-Location $BuildDir
try {
    & "$QtDir\bin\windeployqt.exe" --qmldir (Join-Path $OverlayDir "qml") --release deskmate_overlay.exe
    if ($LASTEXITCODE -ne 0) { throw "windeployqt failed" }
}
finally {
    Pop-Location
}

Write-Output "=========================================================="
Write-Output " $BuildDir is ready to stage -- deskmate_overlay.exe and"
Write-Output " every DLL it needs now sit next to each other."
Write-Output "=========================================================="
