; Compile with Inno Setup 7. The input is the verified portable ZIP tree.
#ifndef AppDir
  #error AppDir is required
#endif
#define Version GetStringFileInfo(AppDir + "\Orchard.exe", "ProductVersion")
[Setup]
AppId={{D22788C6-FF46-4A04-9230-F60F90216D78}
AppName=Orchard
AppVersion={#Version}
AppPublisher=Orchard
AppPublisherURL=https://github.com/CharlesTS/orchard
AppSupportURL=https://github.com/CharlesTS/orchard/issues
DefaultDirName={localappdata}\Programs\Orchard
DefaultGroupName=Orchard
PrivilegesRequired=lowest
SetupArchitecture=x64
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile={#AppDir}\Orchard.ico
UninstallDisplayIcon={app}\Orchard.exe
VersionInfoVersion={#Version}.0
OutputBaseFilename=Orchard-{#Version}-windows-amd64-setup
OutputDir=..\dist
WizardStyle=modern
Compression=lzma2/normal
SolidCompression=yes
AllowNoIcons=yes
DisableProgramGroupPage=yes
CloseApplications=no
RestartApplications=no
ChangesAssociations=no
UsePreviousAppDir=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Files]
Source: "{#AppDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Orchard"; Filename: "{app}\Orchard.exe"

[Run]
Filename: "{app}\Orchard.exe"; Description: "{cm:LaunchProgram,Orchard}"; Flags: nowait postinstall skipifsilent

[Code]
function InitializeSetup(): Boolean;
begin
  Result := FileExists(ExpandConstant('{sys}\vcruntime140.dll')) and
            FileExists(ExpandConstant('{sys}\vcruntime140_1.dll'));
  if not Result then
    SuppressibleMsgBox('Install Microsoft Visual C++ Redistributable (x64) and run Setup again.' + #13#10 +
      'https://aka.ms/vc14/vc_redist.x64.exe', mbError, MB_OK, IDOK);
end;
