; Inno Setup Script for PageSmith (64-bit Windows Installer)
; Built automatically in GitHub Actions with:
;   iscc /DAppVersion=0.4.0 installer/PageSmith.iss

#ifndef AppVersion
  #define AppVersion "0.4.0"
#endif

[Setup]
AppId={{8D6B2A1E-9C4F-4E3A-B2D7-7A1E5F9C0B42}
AppName=PageSmith
AppVersion={#AppVersion}
AppVerName=PageSmith v{#AppVersion} by Abdul Samad
AppPublisher=Abdul Samad
AppPublisherURL=https://github.com/nuruszama/PageSmith
AppSupportURL=https://github.com/nuruszama/PageSmith/issues
AppUpdatesURL=https://github.com/nuruszama/PageSmith/releases/latest
; Default to per-user install (%LOCALAPPDATA%\Programs\PageSmith) so in-app updates
; succeed without admin prompts; users can still choose "All users" (Program Files).
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={autopf}\PageSmith
DefaultGroupName=PageSmith
AllowNoIcons=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
ChangesAssociations=yes
CloseApplications=yes
RestartApplications=no
OutputDir=..\dist
OutputBaseFilename=PageSmith-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\PageSmith.exe
UninstallDisplayName=PageSmith by Abdul Samad
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "pdfassoc"; Description: "Register PageSmith as an option for opening .pdf files"; GroupDescription: "File Associations:"; Flags: unchecked

[Files]
Source: "..\dist\PageSmith.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\PageSmith"; Filename: "{app}\PageSmith.exe"; Comment: "PageSmith 64-Bit PDF Studio by Abdul Samad"
Name: "{group}\{cm:UninstallProgram,PageSmith}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\PageSmith"; Filename: "{app}\PageSmith.exe"; Tasks: desktopicon; Comment: "PageSmith 64-Bit PDF Studio by Abdul Samad"

[Registry]
; Register in "Open With" for all PDFs
Root: HKA; Subkey: "Software\Classes\Applications\PageSmith.exe\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PageSmith.exe"" ""%1"""; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Applications\PageSmith.exe"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "PageSmith by Abdul Samad"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\.pdf\OpenWithProgids"; ValueType: string; ValueName: "PageSmith.PDF"; ValueData: ""; Flags: uninsdeletevalue
Root: HKA; Subkey: "Software\Classes\PageSmith.PDF"; ValueType: string; ValueName: ""; ValueData: "PDF Document (PageSmith)"; Flags: uninsdeletekey; Tasks: pdfassoc
Root: HKA; Subkey: "Software\Classes\PageSmith.PDF\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\PageSmith.exe,0"; Tasks: pdfassoc
Root: HKA; Subkey: "Software\Classes\PageSmith.PDF\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PageSmith.exe"" ""%1"""; Tasks: pdfassoc

[Run]
Filename: "{app}\PageSmith.exe"; Description: "{cm:LaunchProgram,PageSmith}"; Flags: nowait postinstall skipifsilent
