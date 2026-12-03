; ZD-WRJ 无人机诊断的 Inno Setup 6 安装脚本。
;
; 构建（在仓库根目录，先完成 PyInstaller 打包）：
;   ISCC.exe /DAppVersion=<版本> installer\zdwrj.iss
; 产物：installer\Output\ZD-WRJ-Setup-<版本>.exe
;
; 语言文件 ChineseSimplified.isl 来自 jrsoftware/issrc 的 6.7.1 标签，构建前
; 需要复制到 Inno Setup 的 Languages 目录（见 docs/发布说明/README.md 与工作流）。

#define MyAppName "ZD-WRJ 无人机诊断"
#define MyAppPublisher "ZD-WRJ"
#define MyAppExeName "ZD-WRJ.exe"
; 固定 AppId，升级时沿用原目录；以后永不更改。
#define MyAppId "{{A3D7B261-5C4E-4F0A-9B6D-2E8C1F4A7D93}"

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppVerName={#MyAppName} {#AppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\ZD-WRJ
DisableProgramGroupPage=yes
; 仅当前用户安装，不需要管理员权限。
PrivilegesRequired=lowest
; 升级时沿用上次的安装目录。
UsePreviousAppDir=yes
; 与 src/zdwrj/app/single_instance.py 中的命名互斥量保持一致。
AppMutex=ZDWRJ_SingleInstance
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
OutputDir=Output
OutputBaseFilename=ZD-WRJ-Setup-{#AppVersion}
SetupIconFile=zdwrj.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
Source: "..\dist\ZD-WRJ\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; 升级前清空旧程序库目录，避免残留上一版本的 _internal 文件。
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{autoprograms}\ZD-WRJ\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\ZD-WRJ\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即运行 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
{ 目录选择：所选路径的最后一级不是 ZD-WRJ 时自动追加 \ZD-WRJ， }
{ 防止装进盘符根目录、桌面或任意目录。 }
function NextButtonClick(CurPageID: Integer): Boolean;
var
  Dir, LastPart: String;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    Dir := RemoveBackslashUnlessRoot(WizardDirValue);
    LastPart := ExtractFileName(Dir);
    if CompareText(LastPart, 'ZD-WRJ') <> 0 then
      WizardForm.DirEdit.Text := AddBackslash(Dir) + 'ZD-WRJ';
  end;
end;

{ 卸载完成后询问是否删除用户数据（诊断记录、日志和缓存），默认“否”。 }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Response: Integer;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    Response := SuppressibleMsgBox(
      '是否同时删除诊断记录、日志和缓存？' + #13#10 +
      '选择“是”将删除 ' + ExpandConstant('{localappdata}\ZD-WRJ') + '，此操作不可恢复。',
      mbConfirmation, MB_YESNO, IDNO);
    if Response = IDYES then
      DelTree(ExpandConstant('{localappdata}\ZD-WRJ'), True, True, True);
  end;
end;
