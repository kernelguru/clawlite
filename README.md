# clawlite

Web-App im Docker-Container, die aus einer **Windows 11 IoT Enterprise LTSC**-ISO eine
schlanke Gaming-ISO für die **MSI Claw A1M** baut – mit allen Treibern und Tools,
die automatisch frisch aus dem Netz geladen werden.

## Was passiert beim Build

1. ISO entpacken (`7z`), Edition *IoT Enterprise LTSC* aus der `install.wim` exportieren
   – alle anderen Editionen fliegen raus.
2. Offline-Tweaks per `hivex` direkt in die Registry der WIM (nur „Defender aus“).
3. Treiber & Tools laden:
   - **MSI-Support-API** (`msi.com/api/v1/product/support/panel`) – alle Claw-A1M-Treiber
     und MSI Center M, jeweils neueste Version, **SHA-256-geprüft**
   - **winget** von GitHub (fehlt in der LTSC)
   - **Intel-WLAN-Treiber** direkt von Intel statt der Killer-Suite von MSI – klappt
     der Download nicht, wird automatisch das Killer-Paket verwendet
   - optional: neuester Intel-Arc-Treiber direkt von Intel
4. Pakete einsortieren: Enthält ein Paket `.inf`-Dateien, wird es per `pnputil` installiert,
   sonst als Installer (Silent-Switch wird erkannt: MSI, Inno, NSIS, InstallShield, WiX).
   Unbekannte Installer landen im Desktop-Ordner „Claw – manuell installieren“.
5. **Windows-Updates fest einbauen:** neuestes kumulatives Update (inkl. Checkpoint-MSUs)
   und .NET-Update aus dem Microsoft Update Catalog laden (SHA-1-geprüft). Der Container
   bootet dafür die Wiederherstellungsumgebung (WinRE) aus dem Image selbst in **QEMU**, stellt die Dateien per Samba
   bereit und lässt **echtes DISM** die Updates einspielen und aufräumen (`/ResetBase`).
   Keine Windows-VM, keine Zusatzlizenz. Während der WinPE-Schritt läuft, zeigt die
   Oberfläche Bildschirmfotos und bietet **„Live ansehen“** (noVNC im Browser, über Port 8080). Schlägt das fehl, wird ohne Updates weitergebaut.
   Im selben Durchlauf wird eine **Enterprise LTSC** (z. B. die deutsche ISO) per
   `DISM /Set-Edition` in **IoT Enterprise LTSC** umgewandelt – sofern DISM die Edition
   als Ziel anbietet. Die WIM-Metadaten werden angepasst, damit der IoT-Key im Setup passt.
6. `autounattend.xml` (lokales Konto, kein MS-Konto, deutsch) + Setup-Skripte.
7. Image als ESD/LZMS komprimieren, ISO mit UEFI-Boot bauen (ohne „Press any key“).

**Microsoft Store, Game Bar, Gaming Services, Xbox:** MSI Center M 2.x braucht die
Game Bar (Quick Settings), die es nur über den Store gibt – die LTSC hat keinen. Beim ersten
Login installiert clawlite daher den Store (`wsreset -i`) und danach per winget aus der
Store-Quelle Gaming Services, Game Bar und Xbox – *vor* MSI Center M.

**Bei der Installation:** `SetupComplete.cmd` (SYSTEM) installiert die Treiber und
setzt die System-Tweaks. Beim **ersten Login** wartet `setup-user.ps1` auf WLAN,
installiert MSI Center M, winget und die winget-Pakete (Steam, VC++-Runtimes, DirectX …).
Falls etwas offen bleibt: Desktop-Verknüpfung **„Claw-Setup fortsetzen“**.
Logs: `C:\ClawSetup\logs`, Zusammenfassung: `clawlite-Status.txt` auf dem Desktop.

## Profile

| Tweak | Safe | Gaming |
|---|:-:|:-:|
| Telemetrie minimal, keine Vorschläge, Game DVR aus | ✓ | ✓ |
| Ruhezustand aus, reservierter Speicher aus, CompactOS | ✓ | ✓ |
| Unnötige Dienste (Xbox-Dienste bleiben!) | ✓ | ✓ |
| RAM sparen: Edge ohne Startup Boost/Hintergrund, Druck-, Diagnose-, Übermittlungs- und CDP-Dienste aus | ✓ | ✓ |
| Hintergrund-Apps aus: Intel Energy Server, Autostart Intel-Grafiksoftware, Sperrbildschirm, Websuche | ✓ | ✓ |
| Ohne Nahimic (Audioeffekte) | optional | optional |
| VBS/HVCI aus | | ✓ |
| Suchindex & SysMain aus | | ✓ |
| Updates nur manuell, keine Treiber über Windows Update | | ✓ |
| Defender aus | | ✓ |

Jeder Tweak lässt sich in der Oberfläche einzeln an-/abwählen. Es wird **nichts hart aus
der WIM gelöscht** – Updates und Reparatur (`sfc`/`DISM`) funktionieren weiter.

## Deployment auf Proxmox (Docker im LXC)

Der Container braucht **keine** Privilegien, kein Loop-Device und kein FUSE – alles läuft
über Dateioperationen. Für Docker im LXC reichen die üblichen Features:

```bash
# auf dem Proxmox-Host, CT-ID anpassen
pct set 123 -features nesting=1,keyctl=1
```

Plattenplatz: ca. **30 GB** frei unter `/data`, mit Update-Integration ca. **60 GB**.
RAM für den LXC: mind. **6 GB** (QEMU nutzt 4 GB).

### KVM für die Update-Integration

Ohne KVM emuliert QEMU die CPU – das dauert dann Stunden statt 20–40 Minuten.

```bash
# /etc/pve/lxc/<CT-ID>.conf
lxc.cgroup2.devices.allow: c 10:232 rwm
lxc.mount.entry: /dev/kvm dev/kvm none bind,optional,create=file

# nur bei unprivilegiertem LXC: /dev/kvm für alle freigeben (Proxmox-Host)
echo 'KERNEL=="kvm", MODE="0666"' > /etc/udev/rules.d/99-kvm.rules
udevadm control --reload && udevadm trigger --name-match=kvm
```

Danach den LXC neu starten. Oben rechts in der Oberfläche steht dann **KVM**. Ohne
`/dev/kvm` im LXC die Zeile `devices:` in der `docker-compose.yml` auskommentieren.

```bash
git clone https://github.com/kernelguru/clawlite && cd clawlite
docker compose up -d
# → http://<lxc-ip>:8080
```

Das Image wird per GitHub Actions nach `ghcr.io/kernelguru/clawlite` gebaut. Ist das
Repo privat, einmal `docker login ghcr.io` mit einem PAT (`read:packages`) – oder in der
`docker-compose.yml` `build: .` statt `image:` nutzen.

### Umgebungsvariablen

| Variable | Standard | |
|---|---|---|
| `AUTO_CHECK_HOURS` | `0` | Intervall für Versions-Check (0 = aus) |
| `AUTO_BUILD` | `false` | bei neuen Versionen mit den letzten Einstellungen neu bauen |
| `KEEP_OUTPUTS` | `3` | Anzahl fertiger ISOs, die behalten werden |

## Basis-ISO

Hochladen über die Oberfläche, direkt nach `/data/iso` kopieren oder unter
**Basis-ISO → ISO per URL laden** einen direkten Download-Link einfügen. Mit SHA-256
wird die Datei geprüft, sonst wird die Prüfsumme nach dem Download angezeigt.
Links, die auf eine Webseite statt auf die Datei zeigen, werden abgelehnt.

## Quellen anpassen

Neue Standardquellen aus Updates werden automatisch an die eigene `sources.yaml`
angehängt (selbst gelöschte bleiben gelöscht). Profile kommen aus dem Image; eigene
Profile per `/data/profiles.yaml`.

`/data/sources.yaml` – in der Oberfläche unter **Treiber & Tools → YAML bearbeiten**.
Weitere Typen: `url` (feste URL, optional `sha256`), `github_release` (Assets per Regex).
Silent-Switches lassen sich pro Paket erzwingen:

```yaml
install_args:
  MSI Center M: "/VERYSILENT /NORESTART"
```

## Auf USB bringen

Mit **Rufus** oder **Ventoy**. Ist `install.esd` > 4 GB, wird automatisch in `install.swm`
gesplittet, damit auch FAT32-Sticks funktionieren.

## Hinweise

- ISO und Lizenz bringst du selbst mit; die App lädt nichts von Microsoft.
- „Datenträger 0 automatisch löschen“ ist standardmäßig **aus** – sonst fragt das Setup
  nach der Partition.
- Getestet werden muss am echten Gerät: insbesondere ob MSI Center M silent installiert
  und der Controller-Modus danach läuft.
