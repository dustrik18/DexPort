; Inno Setup 6+ Script for DexPort Windows x64 Desktop Application (rc11-r22)
; Bundles branded DexPort-Uninstall.exe and overrides UninstallString in ssPostInstall
; so Inno Setup cannot overwrite it back to unins000.exe.

#define MyAppName "DexPort"
#define MyAppVersion "0.12.8"
#define MyAppPublisher "Dustrik"
#define MyAppURL "mailto:dexport.support@gmail.com"
#define MyAppExeName "DexPort.exe"
#define MySourceDist "..\dist_rc11_r22\DexPort"
#define MyBrandedUninstaller "..\dist_branded_uninstaller_rc11_r22\DexPort-Uninstall.exe"
#define MyAppIdKey "{9F82B3C4-7D6E-45A1-9B8C-123456789ABC}_is1"

[Setup]
AppId={{9F82B3C4-7D6E-45A1-9B8C-123456789ABC}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppSupportURL={#MyAppURL}
AppComments=Your content, on autopilot!
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DirExistsWarning=auto
AllowNoIcons=yes
OutputDir=..\dist_installer_rc11_r22
OutputBaseFilename=DexPort_Setup_v{#MyAppVersion}-rc11-r22_win_x64
SetupIconFile=..\static\branding\vector_compare\DexPort_from_svg.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
MinVersion=10.0

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#MySourceDist}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "*.db,*.db-wal,*.db-shm,*.sqlite,*.sqlite3,token.json,token.dpapi,*.dpapi,client_secret.json,.env,*.env,*.log,*.bak,*.tmp,staging_*,Launch_RC11_*,run_rc11_*"
Source: "{#MyBrandedUninstaller}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{app}\DexPort-Uninstall.exe"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent unchecked

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal\__pycache__"

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
var
  UninstKey: String;
  BrandedUninst: String;
  SilentUninst: String;
begin
  // Must run in ssPostInstall because Inno Setup writes its own Uninstall\{AppId}_is1
  // keys AFTER processing [Registry], silently overwriting UninstallString back to unins000.exe.
  if CurStep = ssPostInstall then
  begin
    UninstKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppIdKey}';
    BrandedUninst := '"' + ExpandConstant('{app}\DexPort-Uninstall.exe') + '"';
    SilentUninst := '"' + ExpandConstant('{uninstallexe}') + '" /VERYSILENT';
    RegWriteStringValue(HKCU, UninstKey, 'UninstallString', BrandedUninst);
    RegWriteStringValue(HKCU, UninstKey, 'QuietUninstallString', SilentUninst);
    RegWriteStringValue(HKCU, UninstKey, 'DisplayName', '{#MyAppName}');
    RegWriteStringValue(HKCU, UninstKey, 'Publisher', '{#MyAppPublisher}');
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  // Branded uninstaller drives /VERYSILENT and owns the Local Data Keep/Delete screen.
  if (CurUninstallStep = usPostUninstall) and (not UninstallSilent) then
  begin
    DataDir := ExpandConstant('{localappdata}\DexPort');
    if DirExists(DataDir) then
    begin
      if MsgBox('DexPort application files have been removed.' + #13#10 + #13#10 +
                'Your original videos and Pending/Uploaded/Failed/Rejected folders were NOT touched.' + #13#10 + #13#10 +
                'Keep your local settings, queue, history, logs, and protected credentials (Recommended)?' + #13#10 +
                'Select "No" only to permanently delete local application data in %LOCALAPPDATA%\DexPort.' + #13#10 + #13#10 +
                'Note: Removing local files does NOT revoke Google/YouTube authorization. Revoke access separately in Google Account -> Security -> Third-party apps.',
                mbConfirmation, MB_YESNO) = IDNO then
      begin
        DelTree(DataDir, True, True, True);
      end;
    end;
  end;
end;
