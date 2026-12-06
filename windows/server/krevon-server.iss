; krevon-server.iss — the Windows installer for Krevon Server (2026-11-30).
;
; Packs the folder stage.sh + build.ps1 made (python\, krevon\, tools\,
; libs\, the tray app) into one Krevon-Server-Setup-<version>.exe. Built
; with Inno Setup on a Windows machine, from that folder:
;
;     ISCC.exe /DAppVersion=1.0.0 krevon-server.iss
;
; What it does:
;   - installs for everyone into Program Files (one admin prompt), a Start
;     menu shortcut, an entry in Settings > Apps with an uninstaller;
;   - lets the TVs reach the server: one firewall rule for the server's
;     Python, for addresses on the same network only (LocalSubnet), on every
;     network type (Windows marks most home networks "Public");
;   - starts the tray app when it finishes, as the signed-in user (not the
;     administrator who approved the install): the server runs as that user,
;     with its data in that user's %LOCALAPPDATA%\Krevon Server, and the tray
;     app adds itself to that user's sign-in (it has a switch for it).
; Uninstalling removes the program, the firewall rule and the sign-in entry
; and keeps the server's data, so a reinstall picks up where it left off.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName "Krevon Server"
#define RuleName "Krevon Server"

[Setup]
; The AppId identifies this app to Windows across versions. Never change it.
AppId={{111D826C-D235-4074-9B68-832F1C1C97E7}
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
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir=dist
OutputBaseFilename=Krevon-Server-Setup-{#AppVersion}
SetupIconFile=krevon.ico
UninstallDisplayIcon={app}\krevon.ico
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
CloseApplications=yes
RestartApplications=no
#ifdef Sign
; build.ps1 hands Inno Setup the "krevon" sign tool (sign.ps1).
SignTool=krevon
SignedUninstaller=yes
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "python\*"; DestDir: "{app}\python"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "krevon\*"; DestDir: "{app}\krevon"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "tools\*"; DestDir: "{app}\tools"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "libs\*"; DestDir: "{app}\libs"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "krevon_server_app.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "krevon.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\krevon_server_app.py"""; WorkingDir: "{app}"; IconFilename: "{app}\krevon.ico"

[Run]
; The firewall rule: removed first, so a reinstall or update never doubles it.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#RuleName}"""; Flags: runhidden; StatusMsg: "Letting Krevon Server reach your network..."
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""{#RuleName}"" dir=in action=allow program=""{app}\python\python.exe"" enable=yes profile=any remoteip=localsubnet"; Flags: runhidden
Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\krevon_server_app.py"""; WorkingDir: "{app}"; Description: "Start Krevon Server"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#RuleName}"""; Flags: runhidden; RunOnceId: "RemoveFirewallRule"

[Registry]
; The tray app's own sign-in entry (it writes it on first start).
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "{#AppName}"; Flags: uninsdeletevalue dontcreatekey

[InstallDelete]
; pango\ became libs\ (2026-12-02); an update takes the old folder away.
Type: filesandordirs; Name: "{app}\pango"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\krevon"
Type: filesandordirs; Name: "{app}\libs"
Type: filesandordirs; Name: "{app}\pango"

[Code]
// End every program still running from this install folder: the tray, the
// server, and a helper the server started (a transcription batch) that an
// older server left running after it stopped. That helper held files open
// and an update failed with exit 5 (2026-12-02). Run before an update
// replaces the files, and before an uninstall removes them: Inno Setup
// closes running programs only when installing, so uninstalling with the
// server running left it running, and the python and libs folders in
// Program Files with it (2026-12-03). The server's data is safe: SQLite
// survives a stopped process, and the helpers write nothing they can't
// redo.
procedure EndProgramsInApp(WorkDir: String);
var
  ResultCode: Integer;
  Script, ScriptFile, StopLog: String;
  Lines: TArrayOfString;
  I: Integer;
begin
  if not DirExists(ExpandConstant('{app}\python')) then
    exit;
  // A script file, not -Command: no quoting to get wrong. It writes its
  // own log (ASCII), which goes into Setup's log.
  ScriptFile := AddBackslash(WorkDir) + 'krevon-stop.ps1';
  StopLog := AddBackslash(WorkDir) + 'krevon-stop.log';
  DeleteFile(StopLog);
  Script :=
    '$app = ''' + ExpandConstant('{app}') + '\''' + #13#10 +
    '$log = ''' + StopLog + '''' + #13#10 +
    'function Mine { Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($app, [StringComparison]::OrdinalIgnoreCase) } }' + #13#10 +
    'for ($round = 1; $round -le 5; $round++) {' + #13#10 +
    '  $p = @(Mine)' + #13#10 +
    '  if ($p.Count -eq 0) { Add-Content -Encoding ASCII $log "nothing running"; break }' + #13#10 +
    '  Add-Content -Encoding ASCII $log ("ending: " + (($p | ForEach-Object { "$($_.Id) $($_.ProcessName)" }) -join ", "))' + #13#10 +
    '  $p | Stop-Process -Force -ErrorAction SilentlyContinue' + #13#10 +
    '  Start-Sleep -Milliseconds 800' + #13#10 +
    '}' + #13#10;
  SaveStringToFile(ScriptFile, Script, False);
  Log('Ending programs still running from ' + ExpandConstant('{app}'));
  // {sysnative}: the 64-bit PowerShell. Setup is a 32-bit program, and
  // the 32-bit PowerShell it would get from {sys} can't read a 64-bit
  // process's path, so it matched nothing (2026-12-02).
  if Exec(ExpandConstant('{sysnative}\WindowsPowerShell\v1.0\powershell.exe'),
          '-NoProfile -ExecutionPolicy Bypass -File "' + ScriptFile + '"',
          '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    if LoadStringsFromFile(StopLog, Lines) then
      for I := 0 to GetArrayLength(Lines) - 1 do
        Log('  ' + Lines[I]);
  end else
    Log('Could not run PowerShell: ' + SysErrorMessage(ResultCode));
  DeleteFile(ScriptFile);
  DeleteFile(StopLog);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  EndProgramsInApp(ExpandConstant('{tmp}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    EndProgramsInApp(GetTempDir());
end;
