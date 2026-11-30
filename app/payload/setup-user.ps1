# clawlite – Benutzer-Setup beim ersten Login (Admin-Konto)
# Kann jederzeit erneut gestartet werden: Desktop-Verknüpfung "Claw-Setup fortsetzen"
$ErrorActionPreference = 'Continue'
$Root = 'C:\ClawSetup'
New-Item -ItemType Directory -Force -Path "$Root\logs" | Out-Null
Start-Transcript -Path "$Root\logs\user.log" -Append | Out-Null
$Host.UI.RawUI.WindowTitle = 'clawlite – Einrichtung läuft, bitte nicht schließen'

$cfg = Get-Content "$Root\config.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$tw = @($cfg.tweaks)
function Has($t) { return $tw -contains $t }
function Set-Reg($Path, $Name, $Value, $Type = 'DWord') {
    if (-not (Test-Path $Path)) { New-Item -Path $Path -Force | Out-Null }
    New-ItemProperty -Path $Path -Name $Name -Value $Value -PropertyType $Type -Force | Out-Null
}
$Desktop = [Environment]::GetFolderPath('Desktop')
function New-Shortcut($Name, $Target, $Arguments = '') {
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut("$Desktop\$Name.lnk")
    $sc.TargetPath = $Target; $sc.Arguments = $Arguments; $sc.Save()
}
$DoneFile = "$Root\done.json"
$done = @{}
if (Test-Path $DoneFile) { (Get-Content $DoneFile -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $done[$_.Name] = $_.Value } }
function Mark($k) { $done[$k] = (Get-Date).ToString('s'); $done | ConvertTo-Json | Set-Content $DoneFile }

# ---------------------------------------------------------------- Benutzer-Tweaks
if (Has 'consumer_features_off') {
    $cdm = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager'
    foreach ($v in 'SilentInstalledAppsEnabled', 'SystemPaneSuggestionsEnabled', 'SoftLandingEnabled',
                   'SubscribedContent-338388Enabled', 'SubscribedContent-338389Enabled',
                   'SubscribedContent-353694Enabled', 'SubscribedContent-353696Enabled') { Set-Reg $cdm $v 0 }
    Set-Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo' 'Enabled' 0
}
if (Has 'gamedvr_off') {
    Set-Reg 'HKCU:\System\GameConfigStore' 'GameDVR_Enabled' 0
    Set-Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\GameDVR' 'AppCaptureEnabled' 0
}

# ---------------------------------------------------------------- Internet abwarten
function Test-Net { try { $null = Invoke-WebRequest 'https://cdn.winget.microsoft.com/cache/source.msix' -Method Head -UseBasicParsing -TimeoutSec 8; $true } catch { $false } }
$online = Test-Net
if (-not $online) {
    Write-Host 'Kein Internet – bitte WLAN verbinden (Taskleiste). Warte bis zu 5 Minuten …'
    for ($n = 0; $n -lt 30 -and -not $online; $n++) { Start-Sleep 10; $online = Test-Net }
}

# ---------------------------------------------------------------- winget bereitstellen
# Einträge: alt = nur ID (String), neu = {id, source, stage, name}
$pkgs = @(@($cfg.winget) | Where-Object { $_ } | ForEach-Object {
    if ($_ -is [string]) { [pscustomobject]@{ id = $_; source = 'winget'; stage = 'post'; name = $_ } }
    else { [pscustomobject]@{ id = $_.id; source = ($_.source, 'winget' -ne $null)[0]; stage = ($_.stage, 'post' -ne $null)[0]; name = ($_.name, $_.id -ne $null)[0] } }
})
$wg = Get-Command winget.exe -ErrorAction SilentlyContinue
if ($pkgs.Count -gt 0 -and -not $wg -and (Test-Path "$Root\Winget")) {
    Write-Host '== winget (App Installer) installieren'
    Get-ChildItem "$Root\Winget\deps" -Recurse -Include *.appx, *.msix -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match '\\x64\\' -or $_.Name -match 'x64' } |
        ForEach-Object { try { Add-AppxPackage -Path $_.FullName -ErrorAction Stop } catch { Write-Host "   $($_.Exception.Message)" } }
    $bundle = Get-ChildItem "$Root\Winget" -Filter *.msixbundle | Select-Object -First 1
    if ($bundle) {
        try { Add-AppxPackage -Path $bundle.FullName -ErrorAction Stop } catch { Write-Host "   $($_.Exception.Message)" }
    }
    Start-Sleep 5
    $wg = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $wg) { $wg = Get-Item "$env:LOCALAPPDATA\Microsoft\WindowsApps\winget.exe" -ErrorAction SilentlyContinue }
}

function Install-Pkgs($list) {
    if (-not $list -or @($list).Count -eq 0) { return }
    if (-not $wg)     { Write-Host '! winget nicht verfügbar'; return }
    if (-not $online) { Write-Host '! Offline – winget-Pakete übersprungen'; return }
    foreach ($p in @($list)) {
        if ($done.ContainsKey("wg:$($p.id)")) { continue }
        Write-Host "== $($p.name) ($($p.source): $($p.id))"
        & $wg.Source install --id $p.id --source $p.source -e --silent --accept-package-agreements `
            --accept-source-agreements --disable-interactivity
        if ($LASTEXITCODE -eq 0 -or $LASTEXITCODE -eq -1978335189) { Mark "wg:$($p.id)" }   # 0x8A15002B = schon installiert
        else { Write-Host "   exit $LASTEXITCODE" }
    }
}

# ---------------------------------------------------------------- Microsoft Store (fehlt in der LTSC)
# MSI Center M 2.x braucht Game Bar + Gaming Services, und die gibt es nur über den Store.
if ($online -and ($pkgs | Where-Object source -eq 'msstore') -and -not (Get-AppxPackage Microsoft.WindowsStore)) {
    Write-Host '== Microsoft Store installieren (wsreset -i) – dauert ein paar Minuten'
    Start-Process wsreset.exe -ArgumentList '-i' -WindowStyle Hidden
    for ($n = 0; $n -lt 60 -and -not (Get-AppxPackage Microsoft.WindowsStore); $n++) { Start-Sleep 10 }
    if (Get-AppxPackage Microsoft.WindowsStore) { Write-Host '   Store installiert'; Start-Sleep 20 }
    else { Write-Host '! Store nicht erschienen – Store-Pakete später über "Claw-Setup fortsetzen"' }
}

# Vor den Installern: Gaming Services, Game Bar, Xbox (MSI Center M prüft beim Update darauf)
Install-Pkgs ($pkgs | Where-Object stage -eq 'pre')

# ---------------------------------------------------------------- Installer (MSI Center M braucht Internet)
$manual = @()
foreach ($i in @($cfg.installers)) {
    if (-not $i) { continue }
    $key = "inst:$($i.title):$($i.version)"
    if ($done.ContainsKey($key)) { continue }
    $exe = Join-Path $Root $i.path
    if (-not (Test-Path $exe)) { Write-Host "fehlt: $exe"; continue }
    if ($null -eq $i.args) { $manual += $i; continue }
    Write-Host "== Installiere $($i.title) $($i.version)"
    if ($exe -like '*.msi') { $p = Start-Process msiexec.exe -ArgumentList "/i `"$exe`" $($i.args)" -Wait -PassThru }
    elseif ([string]::IsNullOrWhiteSpace($i.args)) { $p = Start-Process $exe -Wait -PassThru -WorkingDirectory (Split-Path $exe) }
    else { $p = Start-Process $exe -ArgumentList $i.args -Wait -PassThru -WorkingDirectory (Split-Path $exe) }
    Write-Host "   exit $($p.ExitCode)"
    if ($p.ExitCode -in 0, 3010, 1641) { Mark $key } else { $manual += $i }
}

# ---------------------------------------------------------------- übrige winget-Pakete
Install-Pkgs ($pkgs | Where-Object stage -ne 'pre')

# ---------------------------------------------------------------- Hintergrund-Apps (nach den Installern)
if (Has 'bg_apps_off') {
    # Intel Energy Server (kommt mit der Intel-Grafiksoftware)
    Get-Service | Where-Object Name -like 'ESRV*' | ForEach-Object {
        Stop-Service $_.Name -Force -ErrorAction SilentlyContinue
        Set-Service $_.Name -StartupType Disabled -ErrorAction SilentlyContinue
        Write-Host "Dienst $($_.Name) -> Disabled"
    }
    # Autostart der Intel-Grafiksoftware (Run-Einträge und Aufgaben)
    foreach ($run in 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run',
                     'HKLM:\Software\Microsoft\Windows\CurrentVersion\Run',
                     'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run') {
        if (-not (Test-Path $run)) { continue }
        (Get-Item $run).Property | Where-Object { $_ -match 'Intel.*Graphics|IntelGraphicsSoftware|IGCC' } | ForEach-Object {
            Remove-ItemProperty -Path $run -Name $_ -ErrorAction SilentlyContinue
            Write-Host "Autostart entfernt: $_"
        }
    }
    Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object TaskName -match 'Intel.*Graphics.*(Start|Logon|Launch)' |
        Disable-ScheduledTask -ErrorAction SilentlyContinue | Out-Null
    # Websuche im Startmenü aus
    Set-Reg 'HKCU:\Software\Policies\Microsoft\Windows\Explorer' 'DisableSearchBoxSuggestions' 1
    Set-Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Search' 'BingSearchEnabled' 0
}

# ---------------------------------------------------------------- Abschluss
$pending = @($pkgs | Where-Object { -not $done.ContainsKey("wg:$($_.id)") } | ForEach-Object { $_.name })
if ($pending.Count -gt 0 -or $manual.Count -gt 0) {
    New-Shortcut 'Claw-Setup fortsetzen' 'powershell.exe' "-NoProfile -ExecutionPolicy Bypass -File $Root\setup-user.ps1"
} else {
    Remove-Item "$Desktop\Claw-Setup fortsetzen.lnk" -ErrorAction SilentlyContinue
}
if ($manual.Count -gt 0) {
    New-Shortcut 'Claw – manuell installieren' 'explorer.exe' "$Root\Installers"
}

$msg = "clawlite-Einrichtung abgeschlossen (Profil: $($cfg.profile), gebaut $($cfg.built))`r`n"
if ($manual.Count)  { $msg += "`r`nManuell zu installieren (Desktop-Ordner):`r`n" + (($manual | ForEach-Object { " - $($_.title)" }) -join "`r`n") }
if ($pending.Count) { $msg += "`r`n`r`nNoch offen (Internet nötig): " + ($pending -join ', ') + "`r`n→ 'Claw-Setup fortsetzen' auf dem Desktop" }
if (@($cfg.failed).Count) { $msg += "`r`n`r`nBeim Build fehlgeschlagen:`r`n" + (($cfg.failed | ForEach-Object { " - $_" }) -join "`r`n") }
if (Has 'vbs_off') { $msg += "`r`n`r`nBitte einmal neu starten, damit VBS/HVCI aus ist." }
$msg | Set-Content "$Desktop\clawlite-Status.txt" -Encoding UTF8
Write-Host $msg
Stop-Transcript | Out-Null
Start-Sleep 5
