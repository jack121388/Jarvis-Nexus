; Inno Setup 7, Windows x64 per-user installer.
; Generate InstallerLanguages.iss with packaging/localize.py --windows <build folder>.
; Before compiling, generate paths.iss (product metadata, payload, artwork and output paths),
; owned-dirs.iss (directories owned by this release), and matching UTF-8 files.sha256 and
; incoming.sha256 inventories. ManifestHash is the SHA-256 of files.sha256 including its BOM.
#include "paths.iss"
#define DisplayName "Jarvis"
[Setup]
AppId={#ProductId}
AppName={#DisplayName}
AppVersion={#AppVer}
AppVerName=Jarvis {#AppVer}
VersionInfoVersion={#AppVer}.0
VersionInfoProductVersion={#AppVer}.0
VersionInfoProductTextVersion={#AppVer}
VersionInfoDescription=Jarvis 安装程序
VersionInfoProductName=Jarvis
VersionInfoCompany=Jarvis
AppPublisher=Jarvis
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupArchitecture=x64
SetupMutex=Local\Jarvis.Desktop.Windows.x64.Setup
MinVersion=10.0.17763
PrivilegesRequired=lowest
DefaultDirName={#DefaultHome}
DefaultGroupName=Jarvis
; Inno omits files with a Check function from its free space estimate.
ExtraDiskSpaceRequired={#IncomingBytes}
UsePreviousAppDir=yes
DisableWelcomePage=yes
DisableFinishedPage=yes
DisableDirPage=auto
DisableProgramGroupPage=yes
DisableReadyPage=no
AlwaysShowDirOnReadyPage=yes
DirExistsWarning=no
AllowUNCPath=no
AllowNetworkDrive=no
AllowRootDirectory=no
WizardStyle=modern dynamic
WizardImageFile={#ArtDir}\wizard.png
WizardImageFileDynamicDark={#ArtDir}\wizard.png
WizardSmallImageFile={#ArtDir}\small.png
WizardSmallImageFileDynamicDark={#ArtDir}\small.png
WizardSizePercent=111
SetupIconFile={#ProductIcon}
UninstallDisplayIcon={app}\Jarvis.exe
UninstallDisplayName=Jarvis
UninstallFilesDir={app}\.setup
; Every build installs a complete payload. Keeping records for retired paths
; could make a future uninstall delete unrelated files created at those paths.
UninstallLogMode=overwrite
CreateUninstallRegKey={#CreateReg}
CloseApplications=no
RestartApplications=no
DisableStartupPrompt=yes
ShowLanguageDialog=yes
LanguageDetectionMethod=none
UsePreviousLanguage=no
Compression=lzma2/normal
SolidCompression=yes
OutputDir={#OutDir}
OutputBaseFilename=Jarvis-Setup-Windows-x64

#include "InstallerLanguages.iss"

[Dirs]
; Rebuild only current package directories after replacing the uninstall log.
#include "owned-dirs.iss"

[Files]
Source: "incoming.sha256"; Flags: dontcopy
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs; Check: CanCopyPayload; AfterInstall: RecordCreatedPayload
Source: "files.sha256"; DestDir: "{app}\.setup"; Flags: ignoreversion; BeforeInstall: RetireAssets

[Icons]
Name: "{#MenuDir}\{code:StartPath}"; Filename: "{app}\Jarvis.exe"; WorkingDir: "{app}"; Check: NewStart; Flags: uninsneveruninstall; AfterInstall: Remember('start')
Name: "{#DeskDir}\{code:DeskPath}"; Filename: "{app}\Jarvis.exe"; WorkingDir: "{app}"; Check: NewDesktop; Flags: uninsneveruninstall; AfterInstall: Remember('desktop')

[Code]
const
  CurrentProcessToken = -4;
  TokenElevation = 20;
  AttrInvalid = $FFFFFFFF;
  AttrLink = $400;
  LegacyTag = 'Jarvis x64 payload 1';
  Tag = 'Jarvis x64 payload 2';
var
  StartBase, DeskBase: String;
  CanStart, CanDesk: Boolean;
  OldFiles, OldHashes, NewHashes: TArrayOfString;
  ReplacementPaths, ReplacementHashes: TArrayOfString;
  AbsentPaths, AbsentHashes: TArrayOfString;
  Created: array of Boolean;
  BackupSerial: Integer;
  UpdateFrom, WatchId, RecoveryDir, BackupRoot: String;
  Ready, Done, Accepted, Failed: NativeInt;
  RetainBackup, FailedTrial: Boolean;
  ProtectedUpgrade, RestoreOnExit, LaunchHandled, PayloadVerified, RetirementDone: Boolean;

function Attributes(FileName: String): Cardinal;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function Exists(Path: String): Boolean;
begin
  Result := Attributes(Path) <> AttrInvalid;
end;

function ConfirmedAbsent(Path: String): Boolean;
var Error: Integer;
begin
  { A failed attribute query can also mean that the file was inaccessible. }
  Result := False;
  if Attributes(Path) <> AttrInvalid then Exit;
  Error := DLLGetLastError;
  Result := (Error = 2) or (Error = 3);
end;

function Ordinary(Path: String): Boolean;
var
  A: Cardinal;
  Parent: String;
begin
  Result := False;
  while Length(Path) > 3 do begin
    A := Attributes(Path);
    if (A <> AttrInvalid) and ((A and AttrLink) <> 0) then Exit;
    Parent := ExtractFileDir(Path);
    if Parent = Path then Exit;
    Path := Parent;
  end;
  Result := True;
end;

function EmptyDir(Path: String): Boolean;
var
  Hit: TFindRec;
begin
  Result := not Exists(Path);
  if Result then Exit;
  if not DirExists(Path) then Exit;
  if not FindFirst(AddBackslash(Path) + '*', Hit) then Exit;
  try
    repeat
      if (Hit.Name <> '.') and (Hit.Name <> '..') then Exit;
    until not FindNext(Hit);
    Result := True;
  finally
    FindClose(Hit);
  end;
end;

function RootFor(Kind: String): String;
begin
  if Kind = 'start' then Result := ExpandConstant('{#MenuDir}')
  else Result := ExpandConstant('{#DeskDir}');
end;

function Shortcut(Kind: String; Alt: Boolean): String;
begin
  Result := AddBackslash(RootFor(Kind)) + 'Jarvis';
  if Alt then Result := Result + ' 桌面版';
end;

function Occupied(Kind: String; Alt: Boolean): Boolean;
var Base, PublicBase: String;
begin
  Base := Shortcut(Kind, Alt);
  Result := Exists(Base + '.lnk') or Exists(Base + '.url') or Exists(Base);
#if CreateReg == "yes"
  if Kind = 'start' then PublicBase := ExpandConstant('{commonprograms}\')
  else PublicBase := ExpandConstant('{commondesktop}\');
  PublicBase := PublicBase + ExtractFileName(Base);
  Result := Result or Exists(PublicBase + '.lnk') or Exists(PublicBase + '.url') or Exists(PublicBase);
#endif
end;

function Stamp(Kind: String): String;
begin
  if IsUninstaller then Result := ExpandConstant('{app}')
  else Result := WizardDirValue;
  Result := AddBackslash(Result) + '.setup\' + Kind + '.sha256';
end;

function MatchesStamp(Kind: String; Alt: Boolean): Boolean;
var Link: String; Lines: TArrayOfString;
begin
  Result := False;
  Link := Shortcut(Kind, Alt) + '.lnk';
  if not Ordinary(Stamp(Kind)) or not Ordinary(Link) or not FileExists(Link) then Exit;
  if not LoadStringsFromFile(Stamp(Kind), Lines) then Exit;
  if GetArrayLength(Lines) <> 2 then Exit;
  Result := (Lines[0] = ExtractFileName(Link)) and (Lines[1] = GetSHA256OfFile(Link));
end;

function PickBase(Kind: String; var Available: Boolean): String;
var Alt: Boolean;
begin
  Available := False;
  if MatchesStamp(Kind, False) then begin Result := Shortcut(Kind, False); Exit; end;
  if MatchesStamp(Kind, True) then begin Result := Shortcut(Kind, True); Exit; end;
  Alt := Occupied(Kind, False);
  Result := Shortcut(Kind, Alt);
  Available := not Occupied(Kind, Alt) and Ordinary(Result + '.lnk');
end;

function StartPath(Param: String): String;
begin
  Result := ExtractFileName(StartBase);
end;

function DeskPath(Param: String): String;
begin
  Result := ExtractFileName(DeskBase);
end;

function NewStart: Boolean;
begin
  Result := not ProtectedUpgrade and CanStart and not Exists(StartBase + '.lnk');
end;

function NewDesktop: Boolean;
begin
  Result := not ProtectedUpgrade and CanDesk and not Exists(DeskBase + '.lnk');
end;

procedure Remember(Kind: String);
var Link: String; Lines: TArrayOfString;
begin
  if Kind = 'start' then Link := StartBase + '.lnk' else Link := DeskBase + '.lnk';
  if not Ordinary(Link) or not FileExists(Link) then Exit;
  SetArrayLength(Lines, 2);
  Lines[0] := ExtractFileName(Link);
  Lines[1] := GetSHA256OfFile(Link);
  SaveStringsToUTF8File(Stamp(Kind), Lines, False);
end;

procedure CheckPaths;
begin
  StartBase := PickBase('start', CanStart);
  DeskBase := PickBase('desktop', CanDesk);
end;

procedure InitializeWizard;
begin
  CheckPaths;
end;

function SafeName(Name: String): Boolean;
begin
  Result := ((Name = 'Jarvis.exe') or (Copy(Name, 1, 10) = '_internal\')) and
    (Pos('..\', Name) = 0) and (Pos(':', Name) = 0) and (Pos('/', Name) = 0);
end;

function ListedHash(const Rows: TArrayOfString; Name: String): String;
var I: Integer;
begin
  Result := '';
  for I := 1 to GetArrayLength(Rows)-1 do
    if Copy(Rows[I], 66, MaxInt) = Name then begin
      Result := Copy(Rows[I], 1, 64);
      Exit;
    end;
end;

{ Only these two unmodified resources shipped at the old paths in 1.0.0–1.0.2.
  A modified local inventory must never authorize deleting anything else. }
function MovedAsset(Name, Digest: String): String;
begin
  Result := '';
  if ((Name = '_internal\desktop\jarvis.ico') and
      (Digest = 'eaf95a4a91d9730d6bf03d653cb9c6bd3b17d4920c31247c9aaaad1506d3edfe')) or
     ((Name = '_internal\desktop\mark.svg') and
      (Digest = 'e6b6d248b61bf44e7b29091d58eb6ec640761f48d68e2477fa529f8f5b243fac')) then
    Result := '_internal\jarvis\desktop\assets\' + ExtractFileName(Name);
end;

function Inspect(Dir: String; var Rows: TArrayOfString): String;
var I: Integer; Name, Path, Manifest: String; Main: Boolean;
begin
  Result := CustomMessage('JarvisEmptyFolder');
  Manifest := Dir + '\.setup\files.sha256';
  if not Ordinary(Manifest) or not FileExists(Manifest) then Exit;
  if not LoadStringsFromFile(Manifest, Rows) then Exit;
  if GetArrayLength(Rows) < 2 then Exit;
  if (Rows[0] <> Tag) and (Rows[0] <> LegacyTag) then Exit;
  Main := False;
  for I := 1 to GetArrayLength(Rows)-1 do begin
    Name := Copy(Rows[I], 66, MaxInt);
    if not SafeName(Name) then Exit;
    if Name = 'Jarvis.exe' then Main := True;
    Path := Dir + '\' + Name;
    if not Ordinary(Path) then begin Result := CustomMessage('JarvisLinkedFolder'); Exit; end;
    if Exists(Path) then
      if not FileExists(Path) or (Copy(Rows[I], 1, 64) <> GetSHA256OfFile(Path)) then begin
        Result := CustomMessage('JarvisModified') + #13#10 + Name;
        Exit;
      end;
  end;
  if Main then Result := '';
end;

function CheckDir(Dir: String): String;
var Rows, Incoming: TArrayOfString; I: Integer; Name, Path, Existing, Replacement, SettingsRoot: String;
    InstalledVersion, IncomingVersion: Int64;
begin
  Result := CustomMessage('JarvisLocalOnly');
  if not Ordinary(Dir) then Exit;
  if Length(Dir) > {#MaxRoot} then begin Result := CustomMessage('JarvisShorter'); Exit; end;
  SettingsRoot := AddBackslash(ExpandConstant('{localappdata}\Jarvis'));
  if CompareText(Copy(AddBackslash(Dir), 1, Length(SettingsRoot)), SettingsRoot) = 0 then begin
    Result := CustomMessage('JarvisPersonalData'); Exit;
  end;
#if CreateReg == "yes"
  if RegQueryStringValue(HKCU64, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#ProductId}_is1',
    'InstallLocation', Existing) then begin
    Existing := RemoveBackslashUnlessRoot(Existing);
    if DirExists(Existing) and (CompareText(Existing, Dir) <> 0) then begin
      Result := CustomMessage('JarvisExistingPath'); Exit;
    end;
    { A missing executable must not let a repair downgrade a newer installation. }
    if (CompareText(Existing, Dir) = 0) and not FileExists(Dir + '\Jarvis.exe') and
       FileExists(Dir + '\.setup\files.sha256') then begin
      Result := CustomMessage('JarvisVersionCheck');
      if not RegQueryStringValue(HKCU64, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#ProductId}_is1',
        'DisplayVersion', Name) then Exit;
      if not StrToVersion(Name, InstalledVersion) or
         not StrToVersion('{#AppVer}.0', IncomingVersion) then Exit;
      if ComparePackedVersion(InstalledVersion, IncomingVersion) > 0 then begin
        Result := CustomMessage('JarvisNewerVersion'); Exit;
      end;
    end;
  end;
#endif
  if EmptyDir(Dir) then begin Result := ''; Exit; end;
  Result := Inspect(Dir, Rows);
  if Result <> '' then Exit;
  Path := Dir + '\Jarvis.exe';
  if FileExists(Path) then begin
    if not GetPackedVersion(Path, InstalledVersion) or
       not StrToVersion('{#AppVer}.0', IncomingVersion) then begin
      Result := CustomMessage('JarvisVersionCheck'); Exit;
    end;
    if ComparePackedVersion(InstalledVersion, IncomingVersion) > 0 then begin
      Result := CustomMessage('JarvisNewerVersion'); Exit;
    end;
  end;
  if not FileExists(ExpandConstant('{tmp}\incoming.sha256')) then ExtractTemporaryFile('incoming.sha256');
  if not LoadStringsFromFile(ExpandConstant('{tmp}\incoming.sha256'), Incoming) then
    begin Result := CustomMessage('JarvisUnreadable'); Exit; end;
  { Any other removed library requires a clean install. }
  for I := 1 to GetArrayLength(Rows)-1 do begin
    Name := Copy(Rows[I], 66, MaxInt);
    if ListedHash(Incoming, Name) = '' then begin
      Replacement := MovedAsset(Name, Copy(Rows[I], 1, 64));
      if (Replacement = '') or (ListedHash(Incoming, Replacement) = '') then begin
        Result := CustomMessage('JarvisComponentsChanged'); Exit;
      end;
      if Exists(Dir + '\' + Replacement) then begin
        Result := CustomMessage('JarvisFileConflict') + #13#10 + Replacement; Exit;
      end;
    end;
  end;
  for I := 1 to GetArrayLength(Incoming)-1 do begin
    Name := Copy(Incoming[I], 66, MaxInt);
    Path := Dir + '\' + Name;
    if not Ordinary(Path) then begin Result := CustomMessage('JarvisLinkedTarget'); Exit; end;
    if Exists(Path) and (ListedHash(Rows, Name) = '') then begin
      Result := CustomMessage('JarvisFileConflict') + #13#10 + Name; Exit;
    end;
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var Error: String;
begin
  Result := True;
  if CurPageID <> wpSelectDir then Exit;
  Error := CheckDir(RemoveBackslashUnlessRoot(WizardDirValue));
  Result := Error = '';
  if Result then CheckPaths;
  if not Result and not WizardSilent then MsgBox(Error, mbError, MB_OK);
end;

{ New supervisors identify the exact source inventory and create one-use
  events before starting Setup. Older and interactive installers use neither. }
function OpenSignal(Access: Cardinal; Inherit: Integer; Name: String): NativeInt;
  external 'OpenEventW@kernel32.dll stdcall';
function NotifySignal(Event: NativeInt): Integer;
  external 'SetEvent@kernel32.dll stdcall';
function WaitSignal(Event: NativeInt; Milliseconds: Cardinal): Cardinal;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseWatchHandle(Event: NativeInt): Integer;
  external 'CloseHandle@kernel32.dll stdcall';
function OpenExisting(Name: String; Access, Share: Cardinal; Security: NativeInt;
  Disposition, Flags: Cardinal; Template: NativeInt): NativeInt;
  external 'CreateFileW@kernel32.dll stdcall';
function FlushBuffers(Handle: NativeInt): Integer;
  external 'FlushFileBuffers@kernel32.dll stdcall';
function ConsoleSession: Cardinal;
  external 'WTSGetActiveConsoleSessionId@kernel32.dll stdcall';
function SessionOf(Id: Cardinal; var Session: Cardinal): Integer;
  external 'ProcessIdToSessionId@kernel32.dll stdcall';
function ProcessId: Cardinal;
  external 'GetCurrentProcessId@kernel32.dll stdcall';

function ActiveSession: Boolean;
var Id: Cardinal;
begin
  Result := (SessionOf(ProcessId, Id) <> 0) and (Id > 0) and (Id = ConsoleSession);
end;

function OrdinaryUser: Boolean; forward;

function BindUpdate(Dir: String): Boolean;
var I: Integer; Base, Manifest: String;
begin
  UpdateFrom := ExpandConstant('{param:JARVISFROM|}');
  WatchId := ExpandConstant('{param:JARVISWATCH|}');
  Result := (UpdateFrom = '') and (WatchId = '');
  if Result then Exit;
  if not WizardSilent or not OrdinaryUser or not ActiveSession or
     (Length(UpdateFrom) <> 64) or (Length(WatchId) <> 32) then Exit;
  for I := 1 to Length(WatchId) do
    if Pos(WatchId[I], '0123456789abcdef') = 0 then Exit;
  Manifest := Dir + '\.setup\files.sha256';
  if not Ordinary(Manifest) or not FileExists(Manifest) or
     (GetSHA256OfFile(Manifest) <> UpdateFrom) then Exit;
  Base := 'Local\Jarvis.Update.' + WatchId;
  Ready := OpenSignal(2, 0, Base + '.ready');
  Done := OpenSignal($100000, 0, Base + '.done');
  Accepted := OpenSignal($100000, 0, Base + '.accepted');
  Failed := OpenSignal($100000, 0, Base + '.failed');
  Result := (Ready <> 0) and (Done <> 0) and (Accepted <> 0) and (Failed <> 0) and
    (WaitSignal(Done, 0) = 258) and (WaitSignal(Accepted, 0) = 258) and
    (WaitSignal(Failed, 0) = 258);
end;

function FlushBackup(Path: String): Boolean;
var Handle: NativeInt;
begin
  Result := False;
  Handle := OpenExisting(Path, $40000000, 1, 0, 3, 0, 0);
  if Handle = -1 then Exit;
  try
    Result := FlushBuffers(Handle) <> 0;
  finally
    CloseWatchHandle(Handle);
  end;
end;

function SavedFile(Index: Integer): String;
begin
  if RecoveryDir <> '' then begin
    Result := RecoveryDir + Copy(OldFiles[Index], Length(BackupRoot)+1, MaxInt);
    Exit;
  end;
  Result := ExpandConstant('{tmp}\jarvis-') + IntToStr(BackupSerial) +
    '-' + IntToStr(Index) + '.save';
end;

{ Inno rolls back new files, but cannot recover previously replaced bytes.
  Save only verified, pre-existing application files, never user settings. }
function SaveUpgrade(Dir: String): String;
var
  Rows, Incoming: TArrayOfString;
  I, Count: Integer;
  Path, Name, Manifest, Package, Replacement: String;
  FreeBytes, TotalBytes, Bytes, Required: Int64;
begin
  ProtectedUpgrade := False;
  Result := '';
  if EmptyDir(Dir) then begin
    if UpdateFrom <> '' then Result := CustomMessage('JarvisManifestCheck');
    Exit;
  end;
  Result := Inspect(Dir, Rows);
  if Result <> '' then Exit;
  Result := CustomMessage('JarvisManifestCheck');
  Manifest := Dir + '\.setup\files.sha256';
  Package := ExpandConstant('{tmp}\incoming.sha256');
  if not LoadStringsFromFile(Package, Incoming) then Exit;
  if GetArrayLength(Incoming) < 2 then Exit;
  if Incoming[0] <> Tag then Exit;
  BackupSerial := BackupSerial + 1;
  SetArrayLength(OldFiles, GetArrayLength(Rows));
  SetArrayLength(OldHashes, GetArrayLength(Rows));
  SetArrayLength(NewHashes, GetArrayLength(Rows));
  SetArrayLength(ReplacementPaths, GetArrayLength(Rows));
  SetArrayLength(ReplacementHashes, GetArrayLength(Rows));
  OldFiles[0] := Manifest;
  OldHashes[0] := GetSHA256OfFile(Manifest);
  if (UpdateFrom <> '') and (OldHashes[0] <> UpdateFrom) then Exit;
  NewHashes[0] := GetSHA256OfFile(Package);
  if NewHashes[0] <> '{#ManifestHash}' then Exit;
  { New components and missing files repaired by this run have no saved copy.
    Only consider names from this installer's verified incoming inventory. }
  Count := 0;
  SetArrayLength(AbsentPaths, GetArrayLength(Incoming));
  SetArrayLength(AbsentHashes, GetArrayLength(Incoming));
  for I := 1 to GetArrayLength(Incoming)-1 do begin
    Name := Copy(Incoming[I], 66, MaxInt);
    if not SafeName(Name) then Exit;
    Path := Dir + '\' + Name;
    if not Ordinary(Path) then Exit;
    if not Exists(Path) then begin
      if not ConfirmedAbsent(Path) then Exit;
      AbsentPaths[Count] := Path;
      AbsentHashes[Count] := Copy(Incoming[I], 1, 64);
      Count := Count + 1;
    end;
  end;
  SetArrayLength(AbsentPaths, Count);
  SetArrayLength(AbsentHashes, Count);
  SetArrayLength(Created, 0);
  SetArrayLength(Created, Count);
  if not FileSize64(Manifest, Required) then Exit;
  for I := 1 to GetArrayLength(Rows)-1 do begin
    OldFiles[I] := '';
    ReplacementPaths[I] := '';
    Name := Copy(Rows[I], 66, MaxInt);
    Path := Dir + '\' + Name;
    if (WatchId <> '') and not FileExists(Path) then Exit;
    if FileExists(Path) then begin
      OldFiles[I] := Path;
      OldHashes[I] := Copy(Rows[I], 1, 64);
      NewHashes[I] := ListedHash(Incoming, Name);
      if NewHashes[I] = '' then begin
        Replacement := MovedAsset(Name, OldHashes[I]);
        if Replacement = '' then Exit;
        ReplacementPaths[I] := Dir + '\' + Replacement;
        ReplacementHashes[I] := ListedHash(Incoming, Replacement);
        if (ReplacementHashes[I] = '') or Exists(ReplacementPaths[I]) then Exit;
      end;
      if not FileSize64(Path, Bytes) then Exit;
      Required := Required + Bytes;
    end;
  end;
  Result := CustomMessage('JarvisTempSpace');
  if WatchId = '' then begin
    if not GetSpaceOnDisk64(ExpandConstant('{tmp}'), FreeBytes, TotalBytes) then Exit;
  end else if not GetSpaceOnDisk64(Dir, FreeBytes, TotalBytes) then Exit;
  if FreeBytes < Required + 8388608 then Exit;
  Result := CustomMessage('JarvisBackupFailed');
  if WatchId <> '' then begin
    { Preserve a usable previous payload and receipt across setup termination
      or a power interruption. Never adopt an earlier run's directory. }
    Path := Dir + '\.setup\rollback-' + WatchId;
    if not Ordinary(Path) or not ConfirmedAbsent(Path) or not CreateDir(Path) then Exit;
    BackupRoot := Dir;
    RecoveryDir := Path;
  end;
  for I := 0 to GetArrayLength(OldFiles)-1 do begin
    Path := OldFiles[I];
    if Path <> '' then begin
      if (RecoveryDir <> '') and (not Ordinary(SavedFile(I)) or
         not ForceDirectories(ExtractFileDir(SavedFile(I)))) then Exit;
      if not Ordinary(Path) or not Ordinary(SavedFile(I)) or
         not CopyFile(Path, SavedFile(I), True) then Exit;
      if (RecoveryDir <> '') and not FlushBackup(SavedFile(I)) then Exit;
      if GetSHA256OfFile(SavedFile(I)) <> OldHashes[I] then Exit;
    end;
  end;
  Result := CustomMessage('JarvisDiskSpace');
  if not GetSpaceOnDisk64(Dir, FreeBytes, TotalBytes) then Exit;
  if FreeBytes < {#IncomingBytes} + 8388608 then Exit;
  if (WatchId <> '') and (not ActiveSession or not Ordinary(Manifest) or
     (GetSHA256OfFile(Manifest) <> UpdateFrom)) then Exit;
  ProtectedUpgrade := True;
  Result := '';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var Dir: String;
begin
  Dir := RemoveBackslashUnlessRoot(WizardDirValue);
  Result := CheckDir(Dir);
  if Result <> '' then Exit;
  if not BindUpdate(Dir) then begin
    Result := CustomMessage('JarvisManifestCheck');
    Exit;
  end;
  CheckPaths;
  Result := SaveUpgrade(Dir);
end;

function AbsentIndex: Integer;
var I: Integer; Path: String;
begin
  Result := -1;
  if not ProtectedUpgrade or (GetArrayLength(AbsentPaths) = 0) then Exit;
  Path := ExpandConstant(CurrentFileName);
  for I := 0 to GetArrayLength(AbsentPaths)-1 do
    if CompareText(Path, AbsentPaths[I]) = 0 then begin Result := I; Exit; end;
end;

function CanCopyPayload: Boolean;
var I: Integer;
begin
  I := AbsentIndex;
  Result := True;
  if I >= 0 then Result := Ordinary(AbsentPaths[I]) and ConfirmedAbsent(AbsentPaths[I]);
end;

procedure RecordCreatedPayload;
var I: Integer;
begin
  I := AbsentIndex;
  if I >= 0 then Created[I] := True;
end;

{ PrivilegesRequired=lowest never requests elevation. When a caller was
  *already* elevated, ExecAsOriginalUser alone would still inherit it. }
function QueryToken(Handle: NativeInt; Kind: Cardinal; var Value: Cardinal;
  ValueBytes: Cardinal; var Written: Cardinal): Integer;
  external 'GetTokenInformation@advapi32.dll stdcall';

function OrdinaryUser: Boolean;
var Elevated, Written: Cardinal;
begin
  Result := False;
  if IsAdmin then Exit;
  if QueryToken(CurrentProcessToken, TokenElevation, Elevated, 4, Written) = 0 then Exit;
  Result := (Written = 4) and (Elevated = 0);
end;

function InstalledPayloadComplete(Dir: String): Boolean;
var
  Manifest: String;
  Rows: TArrayOfString;
  I: Integer;
begin
  Result := False;
  Manifest := Dir + '\.setup\files.sha256';
  if not Ordinary(Manifest) or not FileExists(Manifest) then Exit;
  if GetSHA256OfFile(Manifest) <> '{#ManifestHash}' then Exit;
  if Inspect(Dir, Rows) <> '' then Exit;
  { Inspect permits missing files for repair. Never auto-open a partial installation. }
  for I := 1 to GetArrayLength(Rows)-1 do
    if not FileExists(Dir + '\' + Copy(Rows[I], 66, MaxInt)) then Exit;
  Result := True;
end;

{ A script exception in a file callback need not abort Inno. Keep our
  rollback armed until the entire payload passes, even in silent mode. }
procedure VerifyInstalledPayload;
begin
  try
    PayloadVerified := (not ProtectedUpgrade or RetirementDone) and
      InstalledPayloadComplete(ExpandConstant('{app}'));
  except
    PayloadVerified := False;
  end;
  if not PayloadVerified then begin
    Log('Jarvis payload verification failed.');
    if not WizardSilent then MsgBox(CustomMessage('JarvisFilesMissing'), mbError, MB_OK);
  end;
end;

function GetCustomSetupExitCode: Integer;
begin
  if PayloadVerified then Result := 0 else Result := 10;
end;

procedure SaveInitialLanguage;
var Path, Value: String;
begin
  Path := Stamp('language');
  Value := CustomMessage('JarvisCode');
  if not Ordinary(Path) or not ConfirmedAbsent(Path) or
     not SaveStringToFile(Path, Value + #10 + GetSHA256OfString(Value), False) then
    Log('Unable to save initial Jarvis language.');
end;

procedure RetireInitialLanguage;
var Path: String; Rows: TArrayOfString; Size: Int64;
begin
  Path := Stamp('language');
  if not Ordinary(Path) or not FileSize64(Path, Size) or (Size > 80) then Exit;
  if LoadStringsFromFile(Path, Rows) and (GetArrayLength(Rows) = 2) and
     (GetSHA256OfString(Rows[0]) = Rows[1]) then DeleteFile(Path);
end;

procedure OpenInstalledJarvis;
var Target: String; Code: Integer;
begin
  if LaunchHandled then Exit;
  LaunchHandled := True;
  if WizardSilent then begin
    Log('Jarvis launch skipped: silent.');
    Exit;
  end;
  try
    if not OrdinaryUser then begin
      Log('Jarvis launch skipped: ordinary user required.');
      MsgBox(CustomMessage('JarvisStandardUser'), mbInformation, MB_OK);
      Exit;
    end;
    Target := ExpandConstant('{app}\Jarvis.exe');
    if not InstalledPayloadComplete(ExpandConstant('{app}')) then begin
      Log('Jarvis launch skipped: incomplete installation.');
      MsgBox(CustomMessage('JarvisFilesMissing'), mbError, MB_OK);
      Exit;
    end;
    if Ordinary(Target) and (GetSHA256OfFile(Target) = '{#MainHash}') then begin
      Log('Jarvis launch requested.');
      if ExecAsOriginalUser(Target, '--install-language ' + CustomMessage('JarvisCode'), ExpandConstant('{app}'), SW_SHOWNORMAL, ewNoWait, Code) then begin
        Log('Jarvis launch accepted.');
        Exit;
      end;
    end;
  except
    Log('Jarvis automatic launch exception.');
  end;
  MsgBox(CustomMessage('JarvisManualStart'), mbInformation, MB_OK);
end;

function CanRestoreTrial: Boolean;
var I: Integer; Path: String; Handle: NativeInt;
begin
  Result := False;
  if (UpdateFrom <> OldHashes[0]) or not ActiveSession or
     not InstalledPayloadComplete(BackupRoot) then Exit;
  for I := 0 to GetArrayLength(OldFiles)-1 do begin
    Path := SavedFile(I);
    if not Ordinary(Path) or not FileExists(Path) or
       (GetSHA256OfFile(Path) <> OldHashes[I]) then Exit;
  end;
  { A second instance may have appeared after the supervisor's last check.
    Request exclusive write access without writing, creating or truncating. }
  Handle := OpenExisting(BackupRoot + '\Jarvis.exe', $40000000, 0, 0, 3, 0, 0);
  if Handle = -1 then Exit;
  Result := CloseWatchHandle(Handle) <> 0;
end;

procedure VerifyStartup;
var Code, I: Integer; Dir, Target: String;
begin
  if not ProtectedUpgrade or not WizardSilent then Exit;
  Dir := ExpandConstant('{app}');
  Target := Dir + '\Jarvis.exe';
  if WatchId = '' then begin
    { Existing desktop supervisors wait for Setup to exit before reopening.
      The packaged --check path uses temporary settings and no network. }
    if GetEnv('PYINSTALLER_RESET_ENVIRONMENT') <> '1' then Exit;
    for I := 0 to GetArrayLength(OldFiles)-1 do
      if OldFiles[I] = '' then Exit;
    if OrdinaryUser and ActiveSession then
      PayloadVerified := Ordinary(Target) and (GetSHA256OfFile(Target) = '{#MainHash}') and
        Exec(Target, '--check', Dir, SW_HIDE, ewWaitUntilTerminated, Code) and
        (Code = 0) and InstalledPayloadComplete(Dir);
    Exit;
  end;
  { The supervisor checks the complete payload, runs --check and observes the
    actual child. A lost supervisor, session switch or ambiguous result must
    never trigger restoration over a client that could still be running. }
  RestoreOnExit := False;
  RetainBackup := True;
  { No installer controls remain actionable during the startup observation. }
  WizardForm.Hide;
  if not ActiveSession or (NotifySignal(Ready) = 0) or
     (WaitSignal(Done, 90000) <> 0) or not ActiveSession then Exit;
  if (WaitSignal(Accepted, 0) = 0) and (WaitSignal(Failed, 0) = 258) then begin
    RetainBackup := not InstalledPayloadComplete(Dir);
    Exit;
  end;
  if (WaitSignal(Failed, 0) <> 0) or (WaitSignal(Accepted, 0) <> 258) then Exit;
  PayloadVerified := False;
  FailedTrial := True;
  RestoreOnExit := True;
  RetainBackup := False;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var I: Integer; Folder: String;
begin
  if (CurStep = ssDone) and PayloadVerified then OpenInstalledJarvis;
  if CurStep = ssInstall then RestoreOnExit := ProtectedUpgrade;
  if CurStep = ssPostInstall then begin
    VerifyInstalledPayload;
    if not PayloadVerified then Exit;
    VerifyStartup;
    if not PayloadVerified then Exit;
    if not ProtectedUpgrade then SaveInitialLanguage;
    RestoreOnExit := False;
    if ProtectedUpgrade then
      for I := 1 to GetArrayLength(OldFiles)-1 do
        if ReplacementPaths[I] <> '' then begin
          Folder := ExtractFileDir(OldFiles[I]);
          if (Folder = ExpandConstant('{app}\_internal\desktop')) and
             Ordinary(Folder) and DirExists(Folder) and EmptyDir(Folder) then
            RemoveDir(Folder);
          Break;
        end;
  end;
end;

procedure RetireAssets;
var I: Integer; Previous, Target: String;
begin
  if not ProtectedUpgrade then Exit;
  for I := 1 to GetArrayLength(OldFiles)-1 do begin
    Target := ReplacementPaths[I];
    if Target <> '' then begin
      Previous := OldFiles[I];
      if not Ordinary(Target) or not FileExists(Target) or
         (GetSHA256OfFile(Target) <> ReplacementHashes[I]) or
         not Ordinary(SavedFile(I)) or not FileExists(SavedFile(I)) or
         (GetSHA256OfFile(SavedFile(I)) <> OldHashes[I]) or
         not Ordinary(Previous) or not FileExists(Previous) or
         (GetSHA256OfFile(Previous) <> OldHashes[I]) then
        RaiseException(CustomMessage('JarvisAssetsChanged'));
      if not DeleteFile(Previous) then
        RaiseException(CustomMessage('JarvisAssetsBusy'));
      Log('Retired verified Jarvis asset.');
    end;
  end;
  RetirementDone := True;
end;

function RestoreFile(Index: Integer): Boolean;
var Path, Saved, Hash: String;
begin
  Path := OldFiles[Index];
  Result := Path = '';
  if Result then Exit;
  Saved := SavedFile(Index);
  if not Ordinary(Path) or not Ordinary(Saved) or not FileExists(Saved) then Exit;
  if FileExists(Path) then begin
    Hash := GetSHA256OfFile(Path);
    if Hash = OldHashes[Index] then begin Result := True; Exit; end;
    { Never replace unrecognized edits made while the installer was running. }
    if Hash <> NewHashes[Index] then Exit;
  end;
  if GetSHA256OfFile(Saved) <> OldHashes[Index] then Exit;
  if not CopyFile(Saved, Path, False) then Exit;
  Result := GetSHA256OfFile(Path) = OldHashes[Index];
end;

procedure ReleaseBackup;
var I: Integer; Path, Parent: String;
begin
  if RetainBackup or (RecoveryDir = '') or not Ordinary(RecoveryDir) then Exit;
  for I := GetArrayLength(OldFiles)-1 downto 0 do begin
    Path := SavedFile(I);
    if (OldFiles[I] <> '') and Ordinary(Path) and FileExists(Path) and
       (GetSHA256OfFile(Path) = OldHashes[I]) then DeleteFile(Path);
    Parent := ExtractFileDir(Path);
    while (Length(Parent) > Length(RecoveryDir)) and
          (Copy(Parent, 1, Length(RecoveryDir)+1) = RecoveryDir + '\') do begin
      if not Ordinary(Parent) or not RemoveDir(Parent) then Break;
      Parent := ExtractFileDir(Parent);
    end;
  end;
  RemoveDir(RecoveryDir);
end;

procedure DeinitializeSetup;
var I: Integer; Complete: Boolean;
begin
  if Ready <> 0 then CloseWatchHandle(Ready);
  if Done <> 0 then CloseWatchHandle(Done);
  if Accepted <> 0 then CloseWatchHandle(Accepted);
  if Failed <> 0 then CloseWatchHandle(Failed);
  if not RestoreOnExit then begin
    ReleaseBackup;
    Exit;
  end;
  if FailedTrial and not CanRestoreTrial then Exit;
  Complete := True;
  { Inno may have committed the new files before our final verification failed.
    A skipped copy, an unrelated file or a subsequent edit is never ours to remove. }
  for I := GetArrayLength(AbsentPaths)-1 downto 0 do begin
    try
      if Created[I] and Exists(AbsentPaths[I]) then begin
        if not Ordinary(AbsentPaths[I]) or not FileExists(AbsentPaths[I]) or
           (GetSHA256OfFile(AbsentPaths[I]) <> AbsentHashes[I]) then
          Complete := False
        else if not DeleteFile(AbsentPaths[I]) then Complete := False;
      end;
    except
      Complete := False;
    end;
  end;
  for I := GetArrayLength(OldFiles)-1 downto 0 do begin
    try
      if not RestoreFile(I) then Complete := False;
    except
      Complete := False;
    end;
  end;
  if Complete and (RecoveryDir <> '') then
    for I := 0 to GetArrayLength(OldFiles)-1 do
      if not Ordinary(OldFiles[I]) or not FileExists(OldFiles[I]) or
         (GetSHA256OfFile(OldFiles[I]) <> OldHashes[I]) then Complete := False;
  if Complete then begin
    Log('Restored previous Jarvis files.');
    ReleaseBackup;
  end
  else begin
    Log('Unable to restore every previous Jarvis file.');
    if not WizardSilent then
      MsgBox(CustomMessage('JarvisIncompleteRestore'), mbError, MB_OK);
  end;
end;

function InitializeUninstall: Boolean;
var Error: String; Rows: TArrayOfString;
begin
  Error := Inspect(ExpandConstant('{app}'), Rows);
  Result := Error = '';
  if not Result and not UninstallSilent then MsgBox(Error, mbError, MB_OK);
end;

procedure RetireLink(Kind: String);
var Alt: Boolean;
begin
  if not Ordinary(Stamp(Kind)) then Exit;
  for Alt := False to True do
    if MatchesStamp(Kind, Alt) then DeleteFile(Shortcut(Kind, Alt) + '.lnk');
  DeleteFile(Stamp(Kind));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then begin
    RetireLink('start');
    RetireLink('desktop');
    RetireInitialLanguage;
  end;
end;
