#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "Ninety-Nine Seller"
#define MyAppExeName "NinetyNineSeller.exe"
#define MyAppPublisher "Ninety-Nine"

[Setup]
#ifdef SmokeTest
AppId=NinetyNineSeller-Isolated-Build-Test
DefaultDirName={tmp}\NinetyNineSeller-Isolated-Build-Test
OutputDir=..\build\installer-smoke
OutputBaseFilename=NinetyNineSeller-Smoke-{#MyAppVersion}
Uninstallable=no
CreateUninstallRegKey=no
UsePreviousAppDir=no
UsePreviousTasks=no
UsePreviousGroup=no
CloseApplications=no
#else
AppId={{9C29BC00-4C80-4E5E-9C8F-6F7B2C1DB734}
DefaultDirName={localappdata}\Programs\NinetyNineSeller
OutputDir=..\dist\installer
OutputBaseFilename=NinetyNineSeller-Setup-{#MyAppVersion}
UsePreviousAppDir=yes
UsePreviousTasks=yes
CloseApplications=yes
#endif
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=..\assets\app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
RestartApplications=no
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} installer
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Tasks]
#ifndef SmokeTest
Name: "desktopicon"; Description: "바탕 화면에 바로가기 만들기"; GroupDescription: "추가 바로가기:"
#endif

[Files]
Source: "..\dist\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\assets\rembg\models\u2net\u2net.onnx"; DestDir: "{app}\models\rembg\models\u2net"; Flags: ignoreversion

[Icons]
#ifndef SmokeTest
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon
#endif

[Run]
#ifndef SmokeTest
Filename: "{app}\{#MyAppExeName}"; Description: "{#MyAppName} 실행"; Flags: nowait postinstall skipifsilent
#endif
