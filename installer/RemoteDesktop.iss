; One-click setup for the Remote Desktop host.
; - Installs for the current user only (no admin prompt), so automatic updates can
;   run silently while you're away from the PC.
; - Starts with Windows, adds a Start menu shortcut, and opens the app at the end.
; - Installs Tailscale (for away-from-home access) if it isn't on the PC yet.
;   Tailscale's own installer asks Windows for permission once.
; The app downloads and runs this same setup silently to update itself (/AUTOUPDATE=1).

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6C1F3B0E-7E43-4B8B-9E2A-5D1B2C7A9F41}
AppName=Remote Desktop
AppVersion={#AppVersion}
AppVerName=Remote Desktop {#AppVersion}
AppPublisher=Remote Desktop
DefaultDirName={localappdata}\Programs\Remote Desktop
DefaultGroupName=Remote Desktop
DisableProgramGroupPage=yes
DisableDirPage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
OutputDir=..\host\dist
OutputBaseFilename=RemoteDesktopSetup
SetupIconFile=..\host\icon.ico
UninstallDisplayIcon={app}\RemoteDesktopHost.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no

[Files]
Source: "..\host\dist\RemoteDesktopHost.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\Remote Desktop"; Filename: "{app}\RemoteDesktopHost.exe"
Name: "{userdesktop}\Remote Desktop"; Filename: "{app}\RemoteDesktopHost.exe"; Check: not IsAutoUpdate

[Registry]
; Same entry the app's "Start with Windows" box uses, now pointing at the installed copy.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
  ValueName: "RemoteDesktopHost"; ValueData: """{app}\RemoteDesktopHost.exe"" --minimized"; Flags: uninsdeletevalue

[Run]
; After an update the app comes back minimized, as it does at login; after a first install it opens.
Filename: "{app}\RemoteDesktopHost.exe"; Parameters: "--minimized"; Flags: nowait; Check: IsAutoUpdate
Filename: "{app}\RemoteDesktopHost.exe"; Description: "Open Remote Desktop"; Flags: nowait postinstall; Check: not IsAutoUpdate

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /IM RemoteDesktopHost.exe /F"; Flags: runhidden; RunOnceId: "StopApp"

[Code]
const
  TailscaleURL = 'https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe';

var
  DownloadPage: TDownloadWizardPage;

function IsAutoUpdate: Boolean;
begin
  Result := ExpandConstant('{param:AUTOUPDATE|0}') = '1';
end;

function TailscaleInstalled: Boolean;
begin
  Result := FileExists(ExpandConstant('{commonpf64}\Tailscale\tailscale.exe')) or
            FileExists(ExpandConstant('{commonpf}\Tailscale\tailscale.exe'));
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage('Getting Tailscale',
    'Tailscale lets your iPad and iPhone reach this PC when you are away from home.', nil);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  // Close any running copy, including an older one started from the Downloads folder,
  // so the new one can use the same port.
  Exec(ExpandConstant('{cmd}'), '/C taskkill /IM RemoteDesktopHost.exe /F', '', SW_HIDE,
       ewWaitUntilTerminated, Code);
  Sleep(500);
  Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
begin
  if (CurStep = ssPostInstall) and not IsAutoUpdate and not WizardSilent and not TailscaleInstalled then
  begin
    DownloadPage.Clear;
    DownloadPage.Add(TailscaleURL, 'tailscale-setup.exe', '');
    DownloadPage.Show;
    try
      try
        DownloadPage.Download;
        // Tailscale's installer asks Windows for permission (one "Yes") and then opens Tailscale.
        if not ShellExec('', ExpandConstant('{tmp}\tailscale-setup.exe'), '/passive', '', SW_SHOWNORMAL,
                         ewWaitUntilTerminated, Code) then
          MsgBox('Tailscale could not be installed. You can get it later from tailscale.com/download.',
                 mbInformation, MB_OK);
      except
        MsgBox('Tailscale could not be downloaded. You can get it later from tailscale.com/download.',
               mbInformation, MB_OK);
      end;
    finally
      DownloadPage.Hide;
    end;
  end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and not IsAutoUpdate then
    WizardForm.FinishedLabel.Caption :=
      'Remote Desktop is installed and starts with Windows.' + #13#10#13#10 +
      'If Tailscale asks you to sign in, use the same account as on your iPad and iPhone. ' +
      'The Remote Desktop window then shows an "Away from home (Tailscale)" code to scan.' + #13#10#13#10 +
      'Remote Desktop updates itself from now on.';
end;
