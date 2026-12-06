; krevon-player.iss — the Windows installer for the Krevon player (2026-11-29).
;
; Packs the PyInstaller build (packaging\krevon-player.spec → dist\KrevonPlayer)
; into one Krevon-Player-Setup-<version>.exe. Built with Inno Setup 7 on the
; Windows build machine, from the repo root:
;
;     ISCC.exe /DAppVersion=1.0.0 packaging\krevon-player.iss
;
; Output: dist\installer\Krevon-Player-Setup-<version>.exe
;
; What it does:
;   - installs for everyone into Program Files (one admin prompt), Start menu
;     and desktop shortcuts, an entry in Settings > Apps with an uninstaller;
;   - lets the player be reached on the local network: the server pushes
;     channel changes to it and the phone remote talks to it on port 7979,
;     and it announces itself with Bonjour. One firewall rule for the player's
;     program, for addresses on the same network only (LocalSubnet), on every
;     network type: Windows marks most home networks "Public", so a rule for
;     "Private" networks only would leave the player unreachable;
;   - starts the player when it finishes, as the signed-in user (not as the
;     administrator who approved the install), so its settings land in that
;     user's own folder (%LOCALAPPDATA%\Krevon);
;   - sets up updating (2026-11-30, krevon\windows_update.py): a download
;     folder %ProgramData%\Krevon\updates the player may write, and two tasks
;     (register-tasks.ps1) — "Krevon Player Update" installs an update as
;     SYSTEM after checking its signature with Krevon's release key (in
;     {app}\updater, administrators only), so an update needs no admin
;     prompt; "Krevon Player Start" starts the player again afterwards.
; Uninstalling removes the program and the firewall rule and keeps the
; user's settings, so a reinstall picks up where it left off.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName "Krevon Player"
#define AppExe "KrevonPlayer.exe"
#define RuleName "Krevon Player"

[Setup]
; The AppId identifies this app to Windows across versions. Never change it.
AppId={{FE20F32F-B020-4DBF-814D-8969D30D148B}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Krevon
AppPublisherURL=https://krevon.tv
AppSupportURL=https://krevon.tv
AppUpdatesURL=https://krevon.tv
AppCopyright=© 2026 Robert Geistlinger
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
DefaultDirName={autopf}\{#AppName}
; Always Program Files: the "Krevon Player Update" task runs
; {app}\updater\apply-update.ps1 as SYSTEM, and a folder picked here (say
; C:\Krevon Player) inherits write access for every user, which would let
; any user change what SYSTEM runs. register-tasks.ps1 also locks
; {app}\updater to administrators.
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir=..\dist\installer
OutputBaseFilename=Krevon-Player-Setup-{#AppVersion}
SetupIconFile=icons\krevon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
CloseApplications=yes
RestartApplications=no
#ifdef Sign
; The build hands Inno Setup the "krevon" sign tool (windows/sign.ps1).
SignTool=krevon
SignedUninstaller=yes
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Put a Krevon Player shortcut on the desktop"; GroupDescription: "Shortcuts:"

[Dirs]
Name: "{commonappdata}\Krevon\updates"; Permissions: users-modify

[Files]
Source: "..\dist\KrevonPlayer\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "apply-update.ps1"; DestDir: "{app}\updater"; Flags: ignoreversion
Source: "register-tasks.ps1"; DestDir: "{app}\updater"; Flags: ignoreversion
Source: "..\install\release-signing-key.pem"; DestDir: "{app}\updater"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
; The firewall rule: removed first, so a reinstall or update never doubles it.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#RuleName}"""; Flags: runhidden; StatusMsg: "Letting Krevon Player reach your network..."
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""{#RuleName}"" dir=in action=allow program=""{app}\{#AppExe}"" enable=yes profile=any remoteip=localsubnet"; Flags: runhidden
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File ""{app}\updater\register-tasks.ps1"" -App ""{app}"""; Flags: runhidden; StatusMsg: "Setting up updates..."
Filename: "{app}\{#AppExe}"; Description: "Start Krevon Player"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Registry]
; Launch at login (krevon/qt/windows_autostart.py): the player writes it
; from its Settings; uninstalling takes it away.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "Krevon Player"; Flags: uninsdeletevalue dontcreatekey

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#RuleName}"""; Flags: runhidden; RunOnceId: "RemoveFirewallRule"
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""Krevon Player Update"" /F"; Flags: runhidden; RunOnceId: "RemoveUpdateTask"
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""Krevon Player Start"" /F"; Flags: runhidden; RunOnceId: "RemoveStartTask"
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""Krevon Player Keep Running"" /F"; Flags: runhidden; RunOnceId: "RemoveKeepRunningTask"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\updater\work"
Type: files; Name: "{app}\updater\update.log"

[Code]
// The Keep Running task (register-tasks.ps1) starts the player again
// within a minute of anything but its user closing it. While Setup
// replaces or removes the files it must not, so it is switched off first;
// register-tasks.ps1 registers it again, on, at the end of an install.
procedure SwitchKeepRunning(Change: String);
var
  ResultCode: Integer;
begin
  if Exec(ExpandConstant('{sys}\schtasks.exe'), '/Change /TN "Krevon Player Keep Running" /' + Change,
          '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Log('  Keep Running task /' + Change + ': exit ' + IntToStr(ResultCode));
end;

procedure EndPlayer;
var
  ResultCode: Integer;
begin
  Log('Ending Krevon Player if it is running');
  // {sysnative}: the 64-bit taskkill, which can see a 64-bit process.
  Exec(ExpandConstant('{sysnative}\taskkill.exe'), '/F /T /IM {#AppExe}', '',
       SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Log('  taskkill exit ' + IntToStr(ResultCode));
  Sleep(800);
end;

// Before an install replaces the files: end the player. Windows could not
// always close it for Setup, and a silent install (an update) then gave up
// (2026-12-03, a reinstall over a running player: "Some applications could
// not be shut down", exit 5).
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  SwitchKeepRunning('DISABLE');
  EndPlayer;
end;

// An install that stopped part-way leaves the task as it was: on.
procedure DeinitializeSetup;
begin
  SwitchKeepRunning('ENABLE');
end;

// Before an uninstall removes the files: end the player if it is running.
// Inno Setup closes running programs only when installing, so an
// uninstall with the player open left it running (2026-12-03, the same
// gap that left Krevon Server running and its folder behind).
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep <> usUninstall then
    exit;
  SwitchKeepRunning('DISABLE');
  EndPlayer;
end;
