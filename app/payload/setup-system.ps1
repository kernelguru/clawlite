# clawlite – System-Setup (läuft als SYSTEM aus SetupComplete.cmd, offline)
$ErrorActionPreference = 'Continue'
$Root = 'C:\ClawSetup'
New-Item -ItemType Directory -Force -Path "$Root\logs" | Out-Null
Start-Transcript -Path "$Root\logs\system.log" -Append | Out-Null

$cfg = Get-Content "$Root\config.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$tw = @($cfg.tweaks)
function Has($t) { return $tw -contains $t }

function Set-Reg($Path, $Name, $Value, $Type = 'DWord') {
    if (-not (Test-Path $Path)) { New-Item -Path $Path -Force | Out-Null }
    New-ItemProperty -Path $Path -Name $Name -Value $Value -PropertyType $Type -Force | Out-Null
}
function Set-Svc($Name, $Mode) {
    $s = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($s) {
        try { Set-Service -Name $Name -StartupType $Mode -ErrorAction Stop; Write-Host "Dienst $Name -> $Mode" }
        catch { Write-Host "Dienst ${Name}: $($_.Exception.Message)" }
    }
}

# Starttyp direkt in der Registry setzen – klappt auch bei geschützten Diensten (z. B. DoSvc)
# 2 = automatisch, 3 = manuell, 4 = deaktiviert
function Set-SvcStart($Name, [int]$Start) {
    $k = "HKLM:\SYSTEM\CurrentControlSet\Services\$Name"
    if (Test-Path $k) {
        try { Set-ItemProperty -Path $k -Name Start -Value $Start -Type DWord -ErrorAction Stop; Write-Host "Dienst $Name -> Start=$Start" }
        catch { Write-Host "Dienst ${Name}: $($_.Exception.Message)" }
    }
}

# ---------------------------------------------------------------- Paket entpacken
if (Test-Path "$Root\payload.zip") {
    Write-Host '== payload.zip entpacken'
    & tar.exe -xf "$Root\payload.zip" -C $Root
    if ($LASTEXITCODE -eq 0) { Remove-Item "$Root\payload.zip" -Force }
    else { Write-Host "tar fehlgeschlagen ($LASTEXITCODE), versuche Expand-Archive"
           Expand-Archive "$Root\payload.zip" -DestinationPath $Root -Force }
}

# ---------------------------------------------------------------- Treiber
if (Test-Path "$Root\Drivers") {
    Write-Host '== Treiber installieren (pnputil)'
    & pnputil.exe /add-driver "$Root\Drivers\*.inf" /subdirs /install
    Write-Host "pnputil exit $LASTEXITCODE"
}

# ---------------------------------------------------------------- Tweaks
Write-Host "== Tweaks: $($tw -join ', ')"

if (Has 'telemetry_off') {
    Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\DataCollection' 'AllowTelemetry' 0
    Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\DataCollection' 'DoNotShowFeedbackNotifications' 1
    Set-Svc 'DiagTrack' 'Disabled'
    Set-Svc 'dmwappushservice' 'Disabled'
    Get-ScheduledTask -TaskPath '\Microsoft\Windows\Application Experience\' -ErrorAction SilentlyContinue |
        Disable-ScheduledTask -ErrorAction SilentlyContinue | Out-Null
    Get-ScheduledTask -TaskPath '\Microsoft\Windows\Customer Experience Improvement Program\' -ErrorAction SilentlyContinue |
        Disable-ScheduledTask -ErrorAction SilentlyContinue | Out-Null
}

if (Has 'consumer_features_off') {
    Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent' 'DisableWindowsConsumerFeatures' 1
    Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent' 'DisableSoftLanding' 1
    Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent' 'DisableCloudOptimizedContent' 1
}

# gamedvr_off: nur beim Benutzer (setup-user.ps1). Die Richtlinie AllowGameDVR=0 würde
# die Game Bar blockieren, die MSI Center M für die Quick Settings braucht.
Remove-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\GameDVR' 'AllowGameDVR' -ErrorAction SilentlyContinue

if (Has 'bg_apps_off') {
    Set-Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' 'NoLockScreen' 1   # Sperrbildschirm aus
}

if (Has 'vbs_off') {
    Set-Reg 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard' 'EnableVirtualizationBasedSecurity' 0
    Set-Reg 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity' 'Enabled' 0
    Set-Reg 'HKLM:\SYSTEM\CurrentControlSet\Control\Lsa' 'LsaCfgFlags' 0
    & bcdedit.exe /set hypervisorlaunchtype off | Out-Null
}

if (Has 'hibernate_off') { & powercfg.exe /hibernate off }

if (Has 'reserved_storage_off') {
    & dism.exe /Online /Set-ReservedStorageState /State:Disabled /NoRestart
}

if (Has 'services_trim') {
    foreach ($s in 'MapsBroker', 'lfsvc', 'RetailDemo', 'RemoteRegistry', 'Fax', 'WpcMonSvc', 'PhoneSvc') { Set-Svc $s 'Disabled' }
    foreach ($s in 'WerSvc', 'wisvc', 'TrkWks') { Set-Svc $s 'Manual' }
    # Xbox-Dienste (XblAuthManager, XblGameSave, XboxNetApiSvc) bleiben bewusst aktiv
}

if (Has 'ram_trim') {
    $edge = 'HKLM:\SOFTWARE\Policies\Microsoft\Edge'
    Set-Reg $edge 'StartupBoostEnabled' 0
    Set-Reg $edge 'BackgroundModeEnabled' 0
    Set-Reg $edge 'HubsSidebarEnabled' 0
    foreach ($s in 'Spooler', 'DPS', 'WdiServiceHost', 'WdiSystemHost', 'DiagTrack') { Set-SvcStart $s 4 }
    foreach ($s in 'DoSvc', 'CDPSvc', 'PrintNotify') { Set-SvcStart $s 3 }
    # TabletInputService (Touch-Tastatur) und Bluetooth bleiben unangetastet
}

if (Has 'search_index_off') { Stop-Service WSearch -Force -ErrorAction SilentlyContinue; Set-Svc 'WSearch' 'Disabled' }
if (Has 'sysmain_off')      { Stop-Service SysMain -Force -ErrorAction SilentlyContinue; Set-Svc 'SysMain' 'Disabled' }

if (Has 'updates_manual') {
    $wu = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'
    Set-Reg "$wu\AU" 'NoAutoUpdate' 0
    Set-Reg "$wu\AU" 'AUOptions' 2          # nur benachrichtigen
    Set-Reg "$wu\AU" 'NoAutoRebootWithLoggedOnUsers' 1
    Set-Reg $wu 'ExcludeWUDriversInQualityUpdate' 1   # Intel-GPU-Treiber nicht überschreiben
}

# CompactOS zuletzt (dauert ein paar Minuten)
if (Has 'compact_os') {
    Write-Host '== CompactOS'
    & compact.exe /CompactOS:always
}

Write-Host '== System-Setup fertig'
Stop-Transcript | Out-Null
