#ifndef AppVersion
  #error AppVersion must be supplied with /DAppVersion
#endif

[Setup]
AppId={{6C4318AA-A4BB-4D48-98FA-8634BCDF8A6A}
AppName=PhotoFlow
AppVersion={#AppVersion}
AppPublisher=PhotoFlow
DefaultDirName={localappdata}\Programs\PhotoFlow
DefaultGroupName=PhotoFlow
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename=PhotoFlow-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
CloseApplications=yes
CloseApplicationsFilter=PhotoFlow.exe
RestartApplications=no
SetupIconFile=..\src\photoflow\gui\resources\photoflow.ico
UninstallDisplayIcon={app}\PhotoFlow.exe

[Files]
Source: "..\dist\PhotoFlow.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
; AppUserModelID must equal photoflow.gui.theme.APP_USER_MODEL_ID, which the
; running app sets on its process. Without a matching ID on the shortcut,
; Windows cannot tie the taskbar button to this shortcut and its icon, and
; falls back to whatever icon it has cached for the exe. A test pins the pair.
Name: "{group}\PhotoFlow"; Filename: "{app}\PhotoFlow.exe"; IconFilename: "{app}\PhotoFlow.exe"; IconIndex: 0; AppUserModelID: "sentania.photoflow"
