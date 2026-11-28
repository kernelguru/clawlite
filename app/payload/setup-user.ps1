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

# ---------------------------------------------------------------- winget
if (@($cfg.winget).Count -gt 0) {
    $wg = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $wg -and (Test-Path "$Root\Winget")) {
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
    if ($wg -and $online) {
        foreach ($id in @($cfg.winget)) {
            if ($done.ContainsKey("wg:$id")) { continue }
            Write-Host "== winget: $id"
            & $wg.Source install --id $id -e --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
            if ($LASTEXITCODE -eq 0 -or $LASTEXITCODE -eq -1978335189) { Mark "wg:$id" }   # 0x8A15002B = schon installiert
            else { Write-Host "   exit $LASTEXITCODE" }
        }
    } elseif (-not $wg) { Write-Host '! winget nicht verfügbar' }
    else { Write-Host '! Offline – winget-Pakete übersprungen' }
}

# ---------------------------------------------------------------- Abschluss
$pending = @($cfg.winget | Where-Object { -not $done.ContainsKey("wg:$_") })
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
