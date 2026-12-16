; tools/windows/installer.iss -- Inno Setup script for ANetBBS on Windows.
; Built by tools/windows/build-windows.ps1, which passes:
;   /DAppVersion=1.2.3  /DStageDir=<folder with the ANetBBS files>  /DOutDir=<output folder>
;   /DPinsFile=<runtime-pins.iss>: the exact Python, Node.js, DOSBox-X,
;   SEXYZ, ClamAV and Visual C++ runtime downloads (URL, version, SHA-256)
;   build-windows.ps1 picked and checked against their publishers.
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
#ifndef PinsFile
  #error PinsFile must be defined (build-windows.ps1 writes it)
#endif
#include PinsFile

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
; ExtractArchive unpacks the downloaded .zip files (Python's NuGet package).
ArchiveExtraction=full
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
; or database. Python, its libraries, Node.js, DOSBox-X, SEXYZ and ClamAV are
; not in the installer: PrepareToInstall downloads the versions pinned in
; PinsFile, checks each against its SHA-256, and runs runtime_install.py.
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; The same two files, for PrepareToInstall to run before anything is copied.
Source: "{#StageDir}\anetbbs\winsvc\runtime_install.py"; Flags: dontcopy
Source: "{#StageDir}\requirements.txt"; Flags: dontcopy
; Run with the installed Python before an upgrade replaces anything.
Source: "{#StageDir}\anetbbs\winsvc\backup.py"; Flags: dontcopy

[Icons]
Name: "{autoprograms}\ANetBBS Control Center"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray"; WorkingDir: "{app}"; IconFilename: "{app}\deploy\windows\anetbbs.ico"
Name: "{autoprograms}\ANetBBS Web Admin"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray --open-web"; WorkingDir: "{app}"; IconFilename: "{app}\deploy\windows\anetbbs.ico"
Name: "{userstartup}\ANetBBS Control Center"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray --minimized"; WorkingDir: "{app}"; IconFilename: "{app}\deploy\windows\anetbbs.ico"; Tasks: trayatlogin

[Tasks]
Name: "nodejs"; Description: "Download Node.js {#NodeVersion} (runs the Synchronet JS games: LORD, TW2, BotWars)"; GroupDescription: "Downloads:"
Name: "dosboxx"; Description: "Download DOSBox-X {#DosBoxVersion} (runs DOS door games)"; GroupDescription: "Downloads:"
Name: "sexyz"; Description: "Download SEXYZ {#SexyzVersion} (ZMODEM, YMODEM and XMODEM file transfers for terminal callers)"; GroupDescription: "Downloads:"
Name: "clamav"; Description: "Download ClamAV {#ClamAVVersion} (virus scanning of uploads; without it Microsoft Defender scans them)"; GroupDescription: "Downloads:"; Flags: unchecked
Name: "trayatlogin"; Description: "Open the ANetBBS Control Center in the tray when I sign in"; GroupDescription: "Control Center:"

[Run]
Filename: "{app}\python\python.exe"; Parameters: "-m anetbbs.winsvc setup --answers ""{tmp}\answers.json""{code:EnableParams}"; WorkingDir: "{app}"; StatusMsg: "Setting up the database, firewall and service..."; Flags: runhidden waituntilterminated
Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray"; WorkingDir: "{app}"; Description: "Open the ANetBBS Control Center"; Flags: postinstall nowait skipifsilent
; An update started from the Control Center runs silently and closes the
; tray first; this brings the tray and its window back for the sysop who
; started it (the tray closes the old, disconnected window first).
Filename: "{app}\python\pythonw.exe"; Parameters: "-m anetbbs.winsvc.tray"; WorkingDir: "{app}"; Flags: nowait runasoriginaluser; Check: RelaunchTray

[UninstallRun]
Filename: "{app}\python\python.exe"; Parameters: "-m anetbbs.winsvc remove"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveService"

[UninstallDelete]
; Byte-code caches and the bundled Python are ours; data\, .env and logs\
; stay unless the sysop deletes them, so a reinstall picks up where it left off.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\node"
Type: filesandordirs; Name: "{app}\dosbox-x"
Type: filesandordirs; Name: "{app}\sexyz"
Type: filesandordirs; Name: "{app}\clamav"
Type: filesandordirs; Name: "{app}\python.new"
Type: filesandordirs; Name: "{app}\python.unpack"
Type: filesandordirs; Name: "{app}\node.new"
Type: filesandordirs; Name: "{app}\dosbox-x.new"
Type: filesandordirs; Name: "{app}\sexyz.new"
Type: filesandordirs; Name: "{app}\clamav.new"
Type: filesandordirs; Name: "{app}\anetbbs\__pycache__"
Type: filesandordirs; Name: "{app}\anetbbs.egg-info"

[Code]
// Uninstall: close the Control Center tray and anything else running from
// the install's own Python, Node.js, DOSBox-X, SEXYZ or ClamAV, or their
// open files keep the folders from being deleted. [UninstallRun] then
// removes the service.
function InitializeUninstall: Boolean;
var
  Code: Integer;
  App: String;
begin
  Result := True;
  App := ExpandConstant('{app}');
  Exec(ExpandConstant('{sys}\sc.exe'), 'stop ANetBBS', '', SW_HIDE, ewWaitUntilTerminated, Code);
  if FileExists(App + '\python\python.exe') then
    Exec(App + '\python\python.exe',
      '-I "' + App + '\anetbbs\winsvc\runtime_install.py" stop --install-dir "' + App + '"' +
      ' python node dosbox-x sexyz clamav', App, SW_HIDE, ewWaitUntilTerminated, Code);
  Sleep(1000);
end;

var
  // Was ClamAV there before this run? (set by Prepare)
  ClamAVBefore: Boolean;

// [Run]: switch on the program of a tool installed for the first time by
// this run; an update leaves it as the sysop set it (on or off).
function EnableParams(Param: String): String;
begin
  Result := '';
  if WizardIsTaskSelected('clamav') and (not ClamAVBefore) and
     FileExists(ExpandConstant('{app}\clamav\clamscan.exe')) then
    Result := ' --enable clamav';
end;

function RelaunchTray: Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCHTRAY|0}') = '1';
end;

var
  BoardPage, SysopPage, PortsPage: TInputQueryWizardPage;
  ServicesPage: TInputOptionWizardPage;
  ReachPage: TInputOptionWizardPage;
  DownloadPage: TDownloadWizardPage;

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
  BoardPage.Add('Location (city, state/region, country):', False);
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
  ServicesPage.Add('Inter-BBS instant messages (MSP, port 18, and SYSTAT, port 11)');

  ReachPage := CreateInputOptionPage(ServicesPage.ID, 'Who can connect',
    'ANetBBS opens its ports in Windows Firewall for you.',
    'Start with your local network while you set things up; switch to the internet once your router forwards the ports.',
    True, False);
  ReachPage.Add('Computers on my local network only');
  ReachPage.Add('Anyone on the internet');
  ReachPage.SelectedValueIndex := 0;

  DownloadPage := CreateDownloadPage('Downloading',
    'Setup is downloading Python and the extras you chose.', nil);
  DownloadPage.ShowBaseNameInsteadOfUrl := True;
end;

var
  TasksAdjusted: Boolean;

// An upgrade keeps the tools a previous setup installed up to date by
// itself (ToolNeeded: downloaded only when the pinned version changed), so
// their boxes show ticked, greyed out, and say so.
procedure MarkInstalled(TaskName, ExePath, ToolName, Version: String);
var
  I: Integer;
begin
  if not FileExists(AddBackslash(WizardDirValue) + ExePath) then
    Exit;
  WizardSelectTasks(TaskName);
  for I := 0 to WizardForm.TasksList.Items.Count - 1 do
    if Pos('Download ' + ToolName + ' ', WizardForm.TasksList.ItemCaption[I]) = 1 then
    begin
      WizardForm.TasksList.ItemCaption[I] := ToolName + ' ' + Version +
        ' (installed: Setup keeps it up to date, downloading only a new version)';
      WizardForm.TasksList.ItemEnabled[I] := False;
    end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  // Only the first visit: going Back and Next again keeps the sysop's ticks.
  if (CurPageID = wpSelectTasks) and (not TasksAdjusted) then
  begin
    TasksAdjusted := True;
    if IsUpgrade then
    begin
      MarkInstalled('nodejs', 'node\node.exe', 'Node.js', '{#NodeVersion}');
      MarkInstalled('dosboxx', 'dosbox-x\dosbox-x.exe', 'DOSBox-X', '{#DosBoxVersion}');
      MarkInstalled('sexyz', 'sexyz\sexyz.exe', 'SEXYZ', '{#SexyzVersion}');
      MarkInstalled('clamav', 'clamav\clamscan.exe', 'ClamAV', '{#ClamAVVersion}');
    end;
  end;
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

function ReadStatus(Path: String): String;
var
  S: AnsiString;
begin
  Result := '';
  if LoadStringFromFile(Path, S) then
    Result := Trim(String(S));
end;

// Back up .env and the database (anetbbs/winsvc/backup.py, standard
// library only, so the old or the newly downloaded Python both run it).
// Returns '' or the reason to stop Setup, with the service started again.
function RunBackup(Dir: String): String;
var
  Code: Integer;
begin
  Result := '';
  ExtractTemporaryFile('backup.py');
  ForceDirectories(Dir + '\logs');
  if not Exec(ExpandConstant('{cmd}'),
              '/C ""' + Dir + '\python\python.exe" -I "' + ExpandConstant('{tmp}\backup.py') +
              '" create "' + Dir + '" "v{#AppVersion}" > "' + Dir + '\logs\setup-backup.log" 2>&1"',
              '', SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
  begin
    Result := 'Setup could not back up the settings and database before upgrading,' +
      ' so it stopped. The BBS files were not changed.' + #13#10 +
      'Details: ' + Dir + '\logs\setup-backup.log';
    Exec(ExpandConstant('{sys}\sc.exe'), 'start ANetBBS', '', SW_HIDE, ewNoWait, Code);
  end;
end;

// Download one file into {tmp}, checked against its pinned SHA-256.
function Fetch(Url, Name, Sha256: String; var Err: String): Boolean;
begin
  DownloadPage.Clear;
  DownloadPage.Add(Url, Name, Sha256);
  try
    DownloadPage.Download;
    Result := True;
  except
    Err := GetExceptionMessage;
    Result := False;
  end;
end;

// True when <Dir>\<Folder> was installed from exactly this download
// (runtime_install.py records its SHA-256 there): nothing to download.
function ToolCurrent(Dir, Folder, Sha256: String): Boolean;
var
  Have: AnsiString;
begin
  Result := LoadStringFromFile(Dir + '\' + Folder + '\anetbbs-download.sha256', Have) and
            (Lowercase(Trim(String(Have))) = Lowercase(Sha256));
end;

// A tool is wanted when its box is ticked, or on an upgrade when it is
// installed already (an installed tool is kept up to date even if its box
// was unticked on a later run); it is downloaded only when what is
// installed differs from the pinned download.
function ToolNeeded(Dir, Task, Folder, Sha256: String): Boolean;
begin
  Result := (WizardIsTaskSelected(Task) or (IsUpgrade and DirExists(Dir + '\' + Folder))) and
            not ToolCurrent(Dir, Folder, Sha256);
  if not Result and DirExists(Dir + '\' + Folder) and ToolCurrent(Dir, Folder, Sha256) then
    Log(Folder + ' is up to date: not downloading it');
end;

// Download the tools that need it; Params gets the runtime_install.py
// arguments for each one that arrived, Warn the others.
procedure FetchTools(Dir: String; var Params, Warn: String);
var
  Err: String;
begin
  if ToolNeeded(Dir, 'nodejs', 'node', '{#NodeSha256}') then
    if Fetch('{#NodeUrl}', 'node.zip', '{#NodeSha256}', Err) then
      Params := Params + ' --node "' + ExpandConstant('{tmp}\node.zip') + '"'
    else Warn := Warn + 'Node.js: ' + Err + #13#10;
  if ToolNeeded(Dir, 'dosboxx', 'dosbox-x', '{#DosBoxSha256}') then
    if Fetch('{#DosBoxUrl}', 'dosbox-x.zip', '{#DosBoxSha256}', Err) then
      Params := Params + ' --dosbox "' + ExpandConstant('{tmp}\dosbox-x.zip') + '"'
    else Warn := Warn + 'DOSBox-X: ' + Err + #13#10;
  if ToolNeeded(Dir, 'sexyz', 'sexyz', '{#SexyzSha256}') then
  begin
    if Fetch('{#SexyzUrl}', 'sexyz.zip', '{#SexyzSha256}', Err) then
    begin
      Params := Params + ' --sexyz "' + ExpandConstant('{tmp}\sexyz.zip') + '"';
      // SEXYZ is a 32-bit program built with Visual C++.
      if not FileExists(ExpandConstant('{syswow64}\vcruntime140.dll')) then
        if Fetch('{#VcRedistUrl}', 'vc_redist.x86.exe', '{#VcRedistSha256}', Err) then
          Params := Params + ' --vcredist "' + ExpandConstant('{tmp}\vc_redist.x86.exe') + '"'
        else Warn := Warn + 'Visual C++ runtime (for SEXYZ): ' + Err + #13#10;
    end
    else Warn := Warn + 'SEXYZ: ' + Err + #13#10;
  end;
  if ToolNeeded(Dir, 'clamav', 'clamav', '{#ClamAVSha256}') then
    if Fetch('{#ClamAVUrl}', 'clamav.zip', '{#ClamAVSha256}', Err) then
      Params := Params + ' --clamav "' + ExpandConstant('{tmp}\clamav.zip') + '"'
    else Warn := Warn + 'ClamAV: ' + Err + #13#10;
end;

function RemoveDir(Path: String): Boolean;
begin
  Result := (not DirExists(Path)) or DelTree(Path, True, True, True);
end;

// Is the installed Python already the pinned one, with this release's
// libraries (runtime_install.py check-python)? Then an update keeps it and
// downloads no Python at all.
function PythonCurrent(Dir, LogFile: String): Boolean;
var
  Code: Integer;
begin
  Result := IsUpgrade and FileExists(Dir + '\python\python.exe') and
    Exec(Dir + '\python\python.exe',
      '-I "' + ExpandConstant('{tmp}\runtime_install.py') + '" check-python --install-dir "' + Dir + '"' +
      ' --requirements "' + ExpandConstant('{tmp}\requirements.txt') + '"' +
      ' --python-version {#PythonVersion} --log "' + LogFile + '"',
      Dir, SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0);
end;

// Python: unpack the NuGet package into python.new and install the
// libraries there (runtime_install.py on the new Python itself). The BBS
// keeps running meanwhile: nothing in use is touched until SwapPython.
// Returns '' or what went wrong; python.new is removed on any failure.
function BuildPython(Dir, LogFile, StatusFile: String; Page: TOutputMarqueeProgressWizardPage): String;
var
  Code: Integer;
begin
  Result := '';
  Page.SetText('Unpacking Python {#PythonVersion}', '');
  RemoveDir(Dir + '\python.new');
  RemoveDir(Dir + '\python.unpack');
  try
    ExtractArchive(ExpandConstant('{tmp}\python.zip'), Dir + '\python.unpack', '', True, nil);
  except
    Result := 'Unpacking Python failed: ' + GetExceptionMessage;
    Exit;
  end;
  if not RenameFile(Dir + '\python.unpack\tools', Dir + '\python.new') then
  begin
    Result := 'The Python download has no tools folder.';
    RemoveDir(Dir + '\python.unpack');
    Exit;
  end;
  RemoveDir(Dir + '\python.unpack');

  Page.SetText('Installing the Python libraries ANetBBS uses',
    'This takes a few minutes. The BBS stays on the air until it is done.');
  if not Exec(Dir + '\python.new\python.exe',
      '-I "' + ExpandConstant('{tmp}\runtime_install.py') + '" python --install-dir "' + Dir + '"' +
      ' --requirements "' + ExpandConstant('{tmp}\requirements.txt') + '"' +
      ' --log "' + LogFile + '" --status "' + StatusFile + '"',
      Dir, SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
  begin
    Result := ReadStatus(StatusFile);
    if Result = '' then Result := 'Installing the Python libraries failed.';
    RemoveDir(Dir + '\python.new');
  end;
end;

// With the BBS stopped: put python.new in place of python\. Returns '' or
// what went wrong; the old python\ stays on any failure.
function SwapPython(Dir: String): String;
begin
  Result := '';
  RemoveDir(Dir + '\python.old');
  if DirExists(Dir + '\python') and not RenameFile(Dir + '\python', Dir + '\python.old') then
  begin
    Result := 'The old Python folder is in use; close the ANetBBS Control Center and try again.';
    RemoveDir(Dir + '\python.new');
    Exit;
  end;
  if not RenameFile(Dir + '\python.new', Dir + '\python') then
  begin
    RenameFile(Dir + '\python.old', Dir + '\python');
    Result := 'Could not put the new Python in place.';
    Exit;
  end;
  RemoveDir(Dir + '\python.old');
end;

// Close everything still running from python\ (the service's programs, the
// Control Center tray), so its files can be replaced.
procedure StopPrograms(Dir: String);
var
  Code: Integer;
  Py: String;
begin
  Py := Dir + '\python.new\python.exe';
  if not FileExists(Py) then Py := Dir + '\python\python.exe';
  if FileExists(Py) and DirExists(Dir + '\python') then
    Exec(Py, '-I "' + ExpandConstant('{tmp}\runtime_install.py') + '" stop --install-dir "' + Dir + '" python node dosbox-x sexyz clamav',
         Dir, SW_HIDE, ewWaitUntilTerminated, Code);
end;

// Run runtime_install.py with Args on the newest Python there is (the
// one just built if any); a failure is added to Warn, the BBS goes on.
procedure RunTools(Dir, Args, LogFile, StatusFile, Failed: String; var Warn: String);
var
  Code: Integer;
  Py, Status: String;
begin
  Py := Dir + '\python.new\python.exe';
  if not FileExists(Py) then Py := Dir + '\python\python.exe';
  if not Exec(Py, '-I "' + ExpandConstant('{tmp}\runtime_install.py') + '" ' + Args +
      ' --install-dir "' + Dir + '" --log "' + LogFile + '" --status "' + StatusFile + '"',
      Dir, SW_HIDE, ewWaitUntilTerminated, Code) then
    Code := -1;
  if Code <> 0 then
  begin
    Status := ReadStatus(StatusFile);
    if Status = '' then Status := Failed;
    Warn := Warn + Status + #13#10;
  end;
end;

procedure StartService;
var
  Code: Integer;
begin
  Exec(ExpandConstant('{sys}\sc.exe'), 'start ANetBBS', '', SW_HIDE, ewNoWait, Code);
end;

// Order, so the BBS is off the air as briefly as possible: download what
// changed and build a new Python while the BBS still runs; then stop it,
// back up, swap folders, and let Setup copy the program files.
function Prepare: String;
var
  Code: Integer;
  BackedUp, KeepPython: Boolean;
  Dir, StatusFile, LogFile, Params, Warn, Err: String;
  Page: TOutputMarqueeProgressWizardPage;
begin
  Result := '';
  Dir := RemoveBackslash(WizardDirValue);
  ForceDirectories(Dir + '\logs');
  LogFile := Dir + '\logs\setup-downloads.log';
  StatusFile := ExpandConstant('{tmp}\status.txt');
  ExtractTemporaryFile('runtime_install.py');
  ExtractTemporaryFile('requirements.txt');
  Params := '';
  Warn := '';
  ClamAVBefore := FileExists(Dir + '\clamav\clamscan.exe');

  // 1. What needs downloading (each checked against its pinned SHA-256).
  KeepPython := PythonCurrent(Dir, LogFile);
  DownloadPage.Show;
  try
    if not KeepPython then
      if not Fetch('{#PythonUrl}', 'python.zip', '{#PythonSha256}', Err) then
        Result := 'Python {#PythonVersion}: ' + Err;
    if Result = '' then
      FetchTools(Dir, Params, Warn);
  finally
    DownloadPage.Hide;
  end;

  Page := CreateOutputMarqueeProgressPage('Installing',
    'Setup is installing ANetBBS and what it needs to run.');
  Page.Show;
  try
    Page.Animate;
    // 2. A new Python, built beside the running one, and the extras
    // unpacked beside theirs (<tool>.new), while the BBS stays on the air.
    if (Result = '') and not KeepPython then
      Result := BuildPython(Dir, LogFile, StatusFile, Page);
    if (Result = '') and (Params <> '') then
    begin
      Page.SetText('Unpacking the extras', 'The BBS stays on the air until it is done.');
      RunTools(Dir, 'tools --stage' + Params, LogFile, StatusFile, 'Unpacking the extras failed.', Warn);
    end;
    if Result <> '' then
    begin
      Log('Setup stopped: ' + Result);
      RemoveDir(Dir + '\node.new');
      RemoveDir(Dir + '\dosbox-x.new');
      RemoveDir(Dir + '\sexyz.new');
      RemoveDir(Dir + '\clamav.new');
      Result := 'Setup could not download or install what ANetBBS needs to run.' + #13#10#13#10 +
        Result + #13#10#13#10 +
        'Check the internet connection and run Setup again. Nothing was changed, ' +
        'and the BBS kept running.' + #13#10 + 'Details: ' + LogFile;
      Exit;
    end;

    // 3. Off the air from here: stop the service and whatever else runs
    // from python\ (the tray), back up, swap in the new Python and tools.
    Page.SetText('Stopping the BBS', '');
    Exec(ExpandConstant('{sys}\sc.exe'), 'stop ANetBBS', '', SW_HIDE, ewWaitUntilTerminated, Code);
    Sleep(3000);
    StopPrograms(Dir);

    // Upgrade: back up .env and the database first, as update.sh does on
    // Linux (data\backups\anetbbs-backup-<time>, listed in Admin -> Backups).
    // It runs on the installed Python; with none there (a reinstall after
    // uninstalling, which keeps data\ and .env) it runs on the new one,
    // still before any file is copied.
    BackedUp := False;
    if IsUpgrade and FileExists(Dir + '\python\python.exe') then
    begin
      Page.SetText('Backing up the settings and database', '');
      Result := RunBackup(Dir);
      if Result <> '' then
      begin
        RemoveDir(Dir + '\python.new');
        Exit;
      end;
      BackedUp := True;
    end;

    if not KeepPython then
    begin
      Page.SetText('Putting Python {#PythonVersion} in place', '');
      Result := SwapPython(Dir);
      if Result <> '' then
      begin
        Log('Setup stopped: ' + Result);
        StartService;
        Exit;
      end;
    end;

    if Params <> '' then
    begin
      Page.SetText('Putting the extras in place', '');
      RunTools(Dir, 'swap-tools node dosbox-x sexyz clamav', LogFile, StatusFile,
               'Putting the extras in place failed.', Warn);
    end;
  finally
    Page.Hide;
  end;

  if Warn <> '' then
  begin
    // Python is ready; an optional tool failed. Go on without it.
    Log('Optional download failed: ' + Warn);
    if not WizardSilent then
      MsgBox('Not installed:' + #13#10 + Warn + #13#10 +
        'The BBS runs without them; run Setup again later to retry.' + #13#10 +
        'Details: ' + LogFile, mbInformation, MB_OK);
  end;
  if IsUpgrade and (not BackedUp) then
    Result := RunBackup(Dir);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
  Dir: String;
begin
  Result := Prepare;
  // An update from the Control Center closed the tray when it started:
  // if Setup stops here, bring the tray and its window back.
  Dir := RemoveBackslash(WizardDirValue);
  if (Result <> '') and RelaunchTray and FileExists(Dir + '\python\pythonw.exe') then
    ExecAsOriginalUser(Dir + '\python\pythonw.exe', '-m anetbbs.winsvc.tray', Dir,
                       SW_SHOWNORMAL, ewNoWait, Code);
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
    '"bbs_location":"' + JsonEscape(BoardPage.Values[3]) + '",' +
    '"sysop_name":"' + JsonEscape(SysopPage.Values[0]) + '",' +
    '"sysop_user":"' + JsonEscape(Trim(SysopPage.Values[1])) + '",' +
    '"sysop_password":"' + JsonEscape(SysopPage.Values[2]) + '",' +
    '"telnet_port":' + IntToStr(StrToInt(Trim(PortsPage.Values[0]))) + ',' +
    '"ssh_port":' + IntToStr(StrToInt(Trim(PortsPage.Values[1]))) + ',' +
    '"web_port":' + IntToStr(StrToInt(Trim(PortsPage.Values[2]))) + ',' +
    '"programs":[' + Programs + '],' +
    '"msp":' + JsonBool(ServicesPage.Values[4]) + ',' +
    '"reach":"' + Reach + '"' +
    '}';
  // {tmp} is this installer's private folder, removed when setup ends;
  // `setup` deletes the file as soon as it has read it.
  SaveUtf8(ExpandConstant('{tmp}\answers.json'), Json);
end;
