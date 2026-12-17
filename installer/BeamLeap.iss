; Inno Setup Script for BeamLeap Desktop Agent (Per-User, Zero Admin Required)
#define MyAppName "BeamLeap"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "BeamLeap"
#define MyAppExeName "BeamLeap-Agent.exe"

[Setup]
AppId={{7B6F8F3D-4D3E-4C2B-9A1D-8E5D2F1C6B9A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\BeamLeap
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=BeamLeap-Setup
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
Source: "..\dist\BeamLeap-Agent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"

[Registry]
; Custom URL scheme for single-click connection from the web dashboard
Root: HKCU; Subkey: "Software\Classes\beamleap"; ValueType: string; ValueName: ""; ValueData: "URL:BeamLeap Protocol"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\beamleap"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\beamleap\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"",0"
Root: HKCU; Subkey: "Software\Classes\beamleap\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""

; Optional auto-start at Windows sign-in
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "BeamLeapAgent"; ValueData: """{app}\{#MyAppExeName}"""; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName} Desktop Agent}"; Flags: nowait postinstall skipifsilent
