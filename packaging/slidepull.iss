; Inno Setup script for the Windows installer (SlidePull-Setup.exe).
;   iscc /DMyAppVersion=0.3.0 packaging\slidepull.iss
; Expects the PyInstaller onedir build in dist\SlidePull\.
#ifndef MyAppVersion
  #define MyAppVersion "0.3.0"
#endif

[Setup]
AppId={{7C2B1E6A-3E1B-4C0E-9A55-51D3E5A1F0B2}
AppName=SlidePull
AppVersion={#MyAppVersion}
AppPublisher=SlidePull
DefaultDirName={localappdata}\Programs\SlidePull
DefaultGroupName=SlidePull
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=SlidePull-Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\SlidePull.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\SlidePull\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\SlidePull"; Filename: "{app}\SlidePull.exe"
Name: "{autodesktop}\SlidePull"; Filename: "{app}\SlidePull.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SlidePull.exe"; Description: "Start SlidePull"; Flags: nowait postinstall skipifsilent
