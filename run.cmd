@echo off
setlocal
wpeinit
wpeutil DisableFirewall >nul 2>&1
set n=0
:waitnet
set /a n+=1
echo [clawlite] Verbinde mit \\10.0.2.2\work (Versuch %n%) ...
net use Z: \\10.0.2.2\work 0693ac9148a8f0f5ef60867c /user:clawlite /persistent:no > X:\nu.txt 2>&1 && goto net
type X:\nu.txt
if %n% geq 40 goto bye
ping -n 6 127.0.0.1 >nul
goto waitnet
:net
set L=Z:\log.txt
echo [clawlite] WinPE gestartet >> %L%
(echo select disk 0& echo clean& echo create partition primary& echo format fs=ntfs quick label=work& echo assign letter=W) > X:\dp.txt
diskpart /s X:\dp.txt >> %L% 2>&1 || goto fail
mkdir W:\mount W:\scratch W:\updates
echo [clawlite] kopiere install.wim und Updates >> %L%
copy /y Z:\install.wim W:\install.wim >> %L% 2>&1 || goto fail
if exist Z:\updates\*.msu copy /y Z:\updates\*.* W:\updates\ >> %L% 2>&1 || goto fail
echo [clawlite] Image einhaengen >> %L%
dism /English /Mount-Image /ImageFile:W:\install.wim /Index:1 /MountDir:W:\mount /ScratchDir:W:\scratch >> %L% 2>&1 || goto fail
set DX=dism
echo [clawlite] DISM fuer Servicing: %DX% >> %L%
echo [clawlite] moegliche Ziel-Editionen: >> %L%
%DX% /English /Image:W:\mount /Get-TargetEditions >> %L% 2>&1
echo [clawlite] Edition umstellen auf IoTEnterpriseS >> %L%
%DX% /English /Image:W:\mount /Set-Edition:IoTEnterpriseS /ScratchDir:W:\scratch >> %L% 2>&1 || goto noedition
echo OK> Z:\edition.txt
goto editiondone
:noedition
copy /y X:\Windows\Logs\DISM\dism.log Z:\dism-edition.log >nul 2>&1
echo [clawlite] IoTEnterpriseS wird nicht angeboten - Edition bleibt unveraendert >> %L%
echo SKIP> Z:\edition.txt
:editiondone
echo [clawlite] Update: windows11.0-kb5127690-x64-ndp481_2799c97224d973d4b106f7b02cf27a493c38ed95.msu >> %L%
%DX% /English /Image:W:\mount /Add-Package /PackagePath:W:\updates\windows11.0-kb5127690-x64-ndp481_2799c97224d973d4b106f7b02cf27a493c38ed95.msu /ScratchDir:W:\scratch >> %L% 2>&1 || goto fail
echo [clawlite] Komponentenbereinigung (ResetBase) >> %L%
%DX% /English /Image:W:\mount /Cleanup-Image /StartComponentCleanup /ResetBase /ScratchDir:W:\scratch >> %L% 2>&1
echo [clawlite] Image speichern >> %L%
dism /English /Unmount-Image /MountDir:W:\mount /Commit /ScratchDir:W:\scratch >> %L% 2>&1 || goto fail
echo [clawlite] Image exportieren >> %L%
dism /English /Export-Image /SourceImageFile:W:\install.wim /SourceIndex:1 /DestinationImageFile:W:\out.wim /Compress:max >> %L% 2>&1 || goto fail
echo [clawlite] zurueckkopieren >> %L%
copy /y W:\out.wim Z:\out.wim >> %L% 2>&1 || goto fail
echo OK> Z:\done.txt
goto bye
:fail
echo [clawlite] FEHLER - Abbruch >> %L%
copy /y X:\Windows\Logs\DISM\dism.log Z:\dism.log >nul 2>&1
dism /English /Unmount-Image /MountDir:W:\mount /Discard >nul 2>&1
echo FAIL> Z:\done.txt
:bye
net use Z: /delete /y >nul 2>&1
wpeutil shutdown
