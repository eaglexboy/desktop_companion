; Deskmate end-user installer (docs/ADR_WINDOWS_PORT.md section 2.10): "for
; people who are not developers: download, run, answer a few questions."
;
; Packages deploy\windows\stage (built by build_installer.ps1, which itself
; needs overlay\build_win_release built first -- see both scripts' own
; headers) into one per-user installer: no administrator rights, carries
; its own Python runtime, the built overlay, and Rhubarb, so nothing on
; the target machine needs git, Python or Qt already installed. Pocket
; TTS's own heavy dependencies (PyTorch et al.) are NOT carried here --
; setup_pocket_python.ps1, run as part of [Run] below, provisions those
; live on the target machine, only if the "pocket" task is checked.
;
; Build with (after build_installer.ps1 has produced deploy\windows\stage):
;   "C:\Users\<you>\AppData\Local\Programs\Inno Setup 6\ISCC.exe" deploy\windows\deskmate.iss

#define MyAppName "Deskmate"
; MyAppVersion comes from here, not a literal in this file -- build_installer.ps1
; writes it from pyproject.toml's own version on every run, so a release that
; bumps that (.github/workflows/version-bump.yml) is what this installer picks
; up too, with nothing else to keep in sync by hand.
#include "stage\version.iss"
#define MyAppPublisher "Deskmate"

[Setup]
; Fixed once, never regenerated for a later version: this is what lets
; Inno Setup recognize a later installer as an upgrade of the same app
; (installing over {app}, not beside it) rather than a separate install --
; the mechanism "Upgrading keeps the user's data" (section 2.10) relies on.
AppId={{0A80066B-BEA5-4F97-90A9-BA3B0D4065E0}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
; Per-user install, no administrator rights (section 2.10) -- the same
; %LOCALAPPDATA%\Programs convention winget itself just used on this
; machine to install Inno Setup, not Program Files (which needs them).
DefaultDirName={localappdata}\Programs\Deskmate
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=output
OutputBaseFilename=DeskmateSetup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
LicenseFile=stage\LICENSE-deskmate.txt
WizardStyle=modern
; No code-signing certificate yet (ADR section 5, open question 1) -- the
; installer will show Windows's unsigned-publisher SmartScreen warning
; until one is bought. Recorded, not fixed here.

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "stage\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Tasks]
; Asked only on a fresh install (Check: IsFreshInstall) -- setup_deskmate.ps1
; never re-seeds an existing config.toml, so re-asking on an upgrade would
; be a question whose answer the installer could no longer act on. The
; nested "pocket\langXX" entries are plain Inno sub-tasks: unchecked by
; default, shown indented under "pocket" and selectable only once it is
; checked -- Pascal's GetSetupArgs (below) is the only place that actually
; reads any of these.
Name: "pocket"; Description: "Enable Pocket TTS (higher-quality offline neural voice; runs as a background service; needs internet access during this setup step, and may take several minutes the first time)"; Check: IsFreshInstall
Name: "pocket\langfr"; Description: "Also speak French"; Flags: unchecked; Check: IsFreshInstall
Name: "pocket\langde"; Description: "Also speak German"; Flags: unchecked; Check: IsFreshInstall
Name: "pocket\langpt"; Description: "Also speak Portuguese"; Flags: unchecked; Check: IsFreshInstall
Name: "pocket\langit"; Description: "Also speak Italian"; Flags: unchecked; Check: IsFreshInstall
Name: "pocket\langes"; Description: "Also speak Spanish"; Flags: unchecked; Check: IsFreshInstall
Name: "pocket\langnl"; Description: "Also speak Dutch"; Flags: unchecked; Check: IsFreshInstall

[Run]
; Shown, not hidden (runhidden), and waited on: setup_deskmate.ps1 prints
; the command to reveal the access token and the task-enable instructions,
; which the person installing needs to actually see once, not a silent
; background step.
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_deskmate.ps1"" {code:GetSetupArgs}"; \
    WorkingDir: "{app}"; Flags: waituntilterminated; StatusMsg: "Setting up Deskmate (if Pocket TTS is enabled, this downloads and installs its own Python the first time, and can take several minutes)..."

[UninstallRun]
; Scheduled Tasks are not files under {app} -- Inno Setup's own file-based
; uninstall never touches Task Scheduler, so they are unregistered
; explicitly, every one setup_deskmate.ps1 can create, before the files
; disappear. A missing task is silently ignored (-ErrorAction
; SilentlyContinue), since a never-enabled or already-removed task is not
; an uninstall failure. "deskmate-pocket-tts*" (a wildcard Get-ScheduledTask
; itself expands, not something this line needs to list by name) covers the
; base English task and every additional-language one setup_deskmate.ps1
; may have registered (deskmate-pocket-tts-fr, -de, ...).
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -Command ""Get-ScheduledTask -TaskName 'deskmate-brain','deskmate-status','deskmate-overlay','deskmate-resources-agent','deskmate-pocket-tts*','deskmate-backup' -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false"""; \
    Flags: runhidden waituntilterminated; RunOnceId: "UnregisterScheduledTasks"

[Code]
function IsFreshInstall: Boolean;
begin
  (* The same test setup_deskmate.ps1 itself makes, independently, before
     acting on anything this page asks -- this copy only decides whether to
     show the question at all; the Pascal-side and PowerShell-side checks
     agreeing is what keeps an upgrade from asking a question its own
     answer could not do anything with. *)
  Result := not FileExists(ExpandConstant('{localappdata}\deskmate\config.toml'));
end;

function GetSetupArgs(Param: String): String;
var
  Langs: String;
begin
  if not WizardIsTaskSelected('pocket') then
  begin
    Result := '-EnablePocket 0';
    exit;
  end;
  Langs := '';
  if WizardIsTaskSelected('pocket\langfr') then Langs := Langs + 'french,';
  if WizardIsTaskSelected('pocket\langde') then Langs := Langs + 'german,';
  if WizardIsTaskSelected('pocket\langpt') then Langs := Langs + 'portuguese,';
  if WizardIsTaskSelected('pocket\langit') then Langs := Langs + 'italian,';
  if WizardIsTaskSelected('pocket\langes') then Langs := Langs + 'spanish,';
  if WizardIsTaskSelected('pocket\langnl') then Langs := Langs + 'dutch,';
  Result := '-EnablePocket 1 -PocketLanguages "' + Langs + '"';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
  PocketPythonDir: String;
  HasData: Boolean;
  HasPocketPython: Boolean;
  Msg: String;
begin
  (* Section 2.10: "Uninstalling asks before deleting it." The companion's
     own data (config.toml, workspace, deploy, backup, and Pocket TTS's own
     venv at %LOCALAPPDATA%\deskmate\pocket-venv -- see
     setup_pocket_python.ps1) lives at %LOCALAPPDATA%\deskmate -- outside
     the install dir entirely (installer_config_template.toml's own paths),
     so plain file removal of the install dir never touches any of it on
     its own; this step is the only thing that ever deletes it, and only
     on an explicit yes.

     The dedicated Python 3.14 install setup_pocket_python.ps1 creates when
     no suitable system Python is found (%LOCALAPPDATA%\Programs\
     deskmate-python314) is separate from that: it is never a reused
     system Python (Find-SuitablePython only ever looks at other, already-
     registered install paths; this directory name is Deskmate's alone),
     so it is always safe to offer alongside the rest without asking twice. *)
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\deskmate');
    PocketPythonDir := ExpandConstant('{localappdata}\Programs\deskmate-python314');
    HasData := DirExists(DataDir);
    HasPocketPython := DirExists(PocketPythonDir);
    if HasData or HasPocketPython then
    begin
      Msg := 'Also delete Deskmate''s saved data (chat history, appearance, settings) at' + #13#10 + DataDir;
      if HasPocketPython then
        Msg := Msg + #13#10#13#10 + 'and the dedicated Python 3.14 Deskmate installed for Pocket TTS at' + #13#10 + PocketPythonDir;
      Msg := Msg + '?' + #13#10#13#10 + 'Choose No to keep these for a future reinstall.';
      if MsgBox(Msg, mbConfirmation, MB_YESNO) = IDYES then
      begin
        if HasData then DelTree(DataDir, True, True, True);
        if HasPocketPython then DelTree(PocketPythonDir, True, True, True);
      end;
    end;
  end;
end;
