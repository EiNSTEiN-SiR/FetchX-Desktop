; Inno Setup script: builds FetchX-Setup.exe from the PyInstaller output in dist\FetchX
#define AppName "FetchX"
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6F3C2B7A-5E0D-4C57-9B1A-FE7C4A1D2E90}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Emtrix
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\FetchX.exe
OutputDir=..\installer-output
OutputBaseFilename=FetchX-Setup
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
WizardStyle=modern
LicenseFile=..\LICENSE

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "autostart"; Description: "Start FetchX when Windows starts"; GroupDescription: "Options:"; Flags: unchecked

[Files]
Source: "..\dist\FetchX\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
Source: "..\browser_extension\*"; DestDir: "{app}\browser_extension"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\FetchX"; Filename: "{app}\FetchX.exe"
Name: "{autodesktop}\FetchX"; Filename: "{app}\FetchX.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "FetchX"; ValueData: """{app}\FetchX.exe"" --minimized"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\FetchX.exe"; Description: "Launch FetchX"; Flags: nowait postinstall skipifsilent
