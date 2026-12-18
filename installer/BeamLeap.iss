; Inno Setup Script for Desktop Agent (Per-User, Zero Admin Required)
#define MyAppName "Desktop Agent"
#define MyAppSlug "bl-agent"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Desktop Agent"
#define MyAppExeName "bl-agent.exe"

[Setup]
AppId={{7B6F8F3D-4D3E-4C2B-9A1D-8E5D2F1C6B9A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\{#MyAppSlug}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=bl-agent-Setup
SetupIconFile=..\assets\icon.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "autostart"; Description: "Launch BeamLeap automatically when I sign in to Windows"; GroupDescription: "Additional options:"

[Files]
Source: "..\dist\bl-agent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"

[Registry]
; Custom URL scheme for single-click connection from the web dashboard
Root: HKCU; Subkey: "Software\Classes\bl-agent"; ValueType: string; ValueName: ""; ValueData: "URL:Desktop Agent Protocol"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\bl-agent"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\bl-agent\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"",0"
Root: HKCU; Subkey: "Software\Classes\bl-agent\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" --uri ""%1"""

; Optional auto-start at Windows sign-in
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "DesktopAgent"; ValueData: """{app}\{#MyAppExeName}"""; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent
