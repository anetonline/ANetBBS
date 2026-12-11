; tools/windows/installer.iss -- Inno Setup script for ANetBBS on Windows.
; Built by tools/windows/build-windows.ps1, which passes:
;   /DAppVersion=1.2.3  /DStageDir=<folder with ANetBBS + python>  /DOutDir=<output folder>
;
; Layout follows Synchronet's Windows install (everything in C:\sbbs):
; code, bundled Python and data all live under C:\ANetBBS, like /opt/anetbbs
; on Linux. Upgrades replace program files and never touch .env or data\.
; First-time questions (BBS name, sysop account, ports, services, who may
; connect) go into a JSON file in the installer's private temp folder;
; `python -m anetbbs.winsvc setup` reads it, deletes it and does the rest.

#ifndef AppVersion
  #error AppVersion must be defined
#endif
#ifndef StageDir
  #error StageDir must be defined
#endif
#ifndef OutDir
  #define OutDir "."
#endif

[Setup]
AppId={{6F3E2B71-9C4A-4E8D-B5A7-2D1C0E9F4A63}
AppName=ANetBBS
AppVersion={#AppVersion}
AppVerName=ANetBBS {#AppVersion}
AppPublisher=ANetBBS
AppPublisherURL=https://github.com/
DefaultDirName={sd}\ANetBBS
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#OutDir}
OutputBaseFilename=ANetBBS-v{#AppVersion}-win64-setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
UninstallDisplayName=ANetBBS {#AppVersion}
UninstallDisplayIcon={app}\deploy\windows\anetbbs.ico
SetupIconFile={#StageDir}\deploy\windows\anetbbs.ico
CloseApplications=no
RestartApplications=no

[Files]
; Program files. .env and data\ are never in the stage (build-windows.ps1
; leaves them out), so an upgrade can't overwrite a sysop's settings, data
; or database.
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\ANetBBS Control Center"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray"; WorkingDir: "{app}"; IconFilename: "{app}\deploy\windows\anetbbs.ico"
Name: "{autoprograms}\ANetBBS Web Admin"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray --open-web"; WorkingDir: "{app}"; IconFilename: "{app}\deploy\windows\anetbbs.ico"
Name: "{userstartup}\ANetBBS Control Center"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray --minimized"; WorkingDir: "{app}"; IconFilename: "{app}\deploy\windows\anetbbs.ico"; Tasks: trayatlogin

[Tasks]
Name: "trayatlogin"; Description: "Open the ANetBBS Control Center in the tray when I sign in"

[Run]
Filename: "{app}\python\python.exe"; Parameters: "-m anetbbs.winsvc setup --answers ""{tmp}\answers.json"""; WorkingDir: "{app}"; StatusMsg: "Setting up the database, firewall and service..."; Flags: runhidden waituntilterminated
Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray"; WorkingDir: "{app}"; Description: "Open the ANetBBS Control Center"; Flags: postinstall nowait skipifsilent
; An update started from the Control Center runs silently and closes the
; tray first; this brings the tray back for the sysop who started it.
Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray --minimized"; WorkingDir: "{app}"; Flags: nowait runasoriginaluser; Check: RelaunchTray

[UninstallRun]
Filename: "{app}\python\python.exe"; Parameters: "-m anetbbs.winsvc remove"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveService"

[UninstallDelete]
; Byte-code caches and the bundled Python are ours; data\, .env and logs\
; stay unless the sysop deletes them, so a reinstall picks up where it left off.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\anetbbs\__pycache__"

[Code]
function RelaunchTray: Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCHTRAY|0}') = '1';
end;

var
  BoardPage, SysopPage, PortsPage: TInputQueryWizardPage;
  ServicesPage: TInputOptionWizardPage;
  ReachPage: TInputOptionWizardPage;

function JsonEscape(S: String): String;
var
  I: Integer;
  C: Char;
begin
  Result := '';
  for I := 1 to Length(S) do
  begin
    C := S[I];
    if C = '\' then Result := Result + '\\'
    else if C = '"' then Result := Result + '\"'
    else if Ord(C) < 32 then Result := Result + ' '
    else Result := Result + C;
  end;
end;

function JsonBool(B: Boolean): String;
begin
  if B then Result := 'true' else Result := 'false';
end;

function IsUpgrade: Boolean;
begin
  // An existing .env in the chosen folder means this is an upgrade.
  Result := FileExists(AddBackslash(WizardDirValue) + '.env');
end;

procedure InitializeWizard;
begin
  BoardPage := CreateInputQueryPage(wpSelectDir, 'Your board',
    'What callers will see.', '');
  BoardPage.Add('BBS name:', False);
  BoardPage.Add('One-line description:', False);
  BoardPage.Add('Address callers use (host name or IP):', False);
  BoardPage.Values[0] := 'My ANetBBS';
  BoardPage.Values[1] := 'An ANetBBS bulletin board';
  BoardPage.Values[2] := 'localhost';

  SysopPage := CreateInputQueryPage(BoardPage.ID, 'Sysop account',
    'Your own login, with full admin rights.', 'Keep this password safe; it signs in to the web admin as well as telnet and SSH.');
  SysopPage.Add('Your name:', False);
  SysopPage.Add('Login name:', False);
  SysopPage.Add('Password:', True);
  SysopPage.Add('Password again:', True);
  SysopPage.Values[0] := 'Sysop';
  SysopPage.Values[1] := 'sysop';

  PortsPage := CreateInputQueryPage(SysopPage.ID, 'Ports',
    'Where callers connect.', 'Telnet and SSH are the terminal ports; the web port serves the site and the admin.');
  PortsPage.Add('Telnet port:', False);
  PortsPage.Add('SSH port:', False);
  PortsPage.Add('Web port:', False);
  PortsPage.Values[0] := '2233';
  PortsPage.Values[1] := '2234';
  PortsPage.Values[2] := '5000';

  ServicesPage := CreateInputOptionPage(PortsPage.ID, 'Network services',
    'Optional services. You can change these later in the Control Center.', '', False, False);
  ServicesPage.Add('BinkP echomail mailer (FidoNet-style networks)');
  ServicesPage.Add('MRC multi-relay chat');
  ServicesPage.Add('Finger (port 79)');
  ServicesPage.Add('Internet mail receiver (SMTP, port 25)');

  ReachPage := CreateInputOptionPage(ServicesPage.ID, 'Who can connect',
    'ANetBBS opens its ports in Windows Firewall for you.',
    'Start with your local network while you set things up; switch to the internet once your router forwards the ports.',
    True, False);
  ReachPage.Add('Computers on my local network only');
  ReachPage.Add('Anyone on the internet');
  ReachPage.SelectedValueIndex := 0;
end;

function HasAnswersFile: Boolean;
begin
  Result := ExpandConstant('{param:ANSWERS|}') <> '';
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  // An upgrade keeps every existing setting, and /ANSWERS supplies them:
  // only ask on an interactive first install.
  Result := (IsUpgrade or HasAnswersFile) and ((PageID = BoardPage.ID) or (PageID = SysopPage.ID) or
    (PageID = PortsPage.ID) or (PageID = ServicesPage.ID) or (PageID = ReachPage.ID));
end;

function ValidPort(S: String): Boolean;
var
  N: Integer;
begin
  N := StrToIntDef(Trim(S), -1);
  Result := (N >= 1) and (N <= 65535);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  // A silent install passes every page with its defaults and nobody can
  // answer a complaint (it would wait forever). Without /ANSWERS it gets
  // no sysop password, and the first start creates "admin" with a random
  // one in data\admin_password.txt, as on Linux.
  if WizardSilent then Exit;
  if CurPageID = SysopPage.ID then
  begin
    if Trim(SysopPage.Values[1]) = '' then
    begin
      MsgBox('Choose a login name.', mbError, MB_OK);
      Result := False;
    end
    else if Length(SysopPage.Values[2]) < 8 then
    begin
      MsgBox('Use a password of at least 8 characters.', mbError, MB_OK);
      Result := False;
    end
    else if SysopPage.Values[2] <> SysopPage.Values[3] then
    begin
      MsgBox('The two passwords are different.', mbError, MB_OK);
      Result := False;
    end;
  end
  else if CurPageID = PortsPage.ID then
  begin
    if not (ValidPort(PortsPage.Values[0]) and ValidPort(PortsPage.Values[1]) and ValidPort(PortsPage.Values[2])) then
    begin
      MsgBox('Ports are numbers from 1 to 65535.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  // Stop the running service so its files can be replaced.
  Exec(ExpandConstant('{sys}\sc.exe'), 'stop ANetBBS', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Sleep(3000);
  Result := '';
end;

procedure SaveUtf8(Path, Text: String);
var
  Lines: TArrayOfString;
begin
  SetArrayLength(Lines, 1);
  Lines[0] := Text;
  SaveStringsToUTF8File(Path, Lines, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Programs, Json, Reach: String;
begin
  if CurStep <> ssInstall then Exit;
  // Unattended installs: /ANSWERS=<file> supplies the answers (same JSON
  // keys as below). The copy in {tmp} is deleted once read; the file
  // given is left alone, so keep it somewhere private and delete it after.
  if (not IsUpgrade) and HasAnswersFile then
  begin
    if not FileCopy(ExpandConstant('{param:ANSWERS}'), ExpandConstant('{tmp}\answers.json'), False) then
      RaiseException('Could not read the answers file ' + ExpandConstant('{param:ANSWERS}'));
    Exit;
  end;
  if IsUpgrade then
  begin
    SaveUtf8(ExpandConstant('{tmp}\answers.json'), '{}');
    Exit;
  end;
  if ReachPage.SelectedValueIndex = 1 then Reach := 'internet' else Reach := 'lan';
  Programs := '"web","terminal"';
  if ServicesPage.Values[0] then Programs := Programs + ',"binkp"';
  if ServicesPage.Values[1] then Programs := Programs + ',"mrc-bridge"';
  if ServicesPage.Values[2] then Programs := Programs + ',"finger"';
  if ServicesPage.Values[3] then Programs := Programs + ',"mail"';
  Json := '{' +
    '"bbs_name":"' + JsonEscape(BoardPage.Values[0]) + '",' +
    '"bbs_description":"' + JsonEscape(BoardPage.Values[1]) + '",' +
    '"domain":"' + JsonEscape(BoardPage.Values[2]) + '",' +
    '"sysop_name":"' + JsonEscape(SysopPage.Values[0]) + '",' +
    '"sysop_user":"' + JsonEscape(Trim(SysopPage.Values[1])) + '",' +
    '"sysop_password":"' + JsonEscape(SysopPage.Values[2]) + '",' +
    '"telnet_port":' + IntToStr(StrToInt(Trim(PortsPage.Values[0]))) + ',' +
    '"ssh_port":' + IntToStr(StrToInt(Trim(PortsPage.Values[1]))) + ',' +
    '"web_port":' + IntToStr(StrToInt(Trim(PortsPage.Values[2]))) + ',' +
    '"programs":[' + Programs + '],' +
    '"reach":"' + Reach + '"' +
    '}';
  // {tmp} is this installer's private folder, removed when setup ends;
  // `setup` deletes the file as soon as it has read it.
  SaveUtf8(ExpandConstant('{tmp}\answers.json'), Json);
end;
