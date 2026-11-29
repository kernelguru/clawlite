"""Windows-Updates fest in die install.wim einbauen – mit echtem DISM.

Ablauf:
  1. Aus der boot.wim der ISO (Index 1 = Windows PE) ein Mini-Boot-ISO bauen,
     das statt Setup unser Skript run.cmd startet (winpeshl.ini).
  2. Im Container einen Samba-Server auf 127.0.0.1:445 starten. QEMU-User-Networking
     leitet 10.0.2.2 an die Loopback-Adresse des Containers weiter.
  3. QEMU bootet WinPE (mit KVM, falls /dev/kvm da ist) mit einer leeren Arbeitsplatte.
     WinPE formatiert sie, kopiert install.wim + Updates vom Share, spielt die Updates
     per DISM ein, räumt auf (/ResetBase), exportiert und legt out.wim auf den Share.
  4. Container übernimmt out.wim.
"""
from __future__ import annotations

import os
import pathlib
import secrets
import shutil
import subprocess
import time

from . import builder

SMB_USER = "clawlite"
VNC_DISPLAY = 0          # → TCP 5900, wird von /api/vnc/ws an noVNC durchgereicht


def start_smbd(conf: pathlib.Path) -> subprocess.Popen:
    """smbd in eigener Session starten (Popen macht setsid). smbd schickt beim Beenden
    SIGTERM an seine Prozessgruppe – ohne eigene Session wäre das die des Webservers.
    --no-process-group bleibt nötig, sonst beendet sich smbd bei geschlossenem stdin."""
    return subprocess.Popen(["smbd", "--foreground", "--no-process-group", "-s", str(conf)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)


def stop_group(p: subprocess.Popen, timeout: int = 10) -> None:
    """Prozess samt seiner (eigenen) Prozessgruppe beenden."""
    import signal
    if p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout)
    except (ProcessLookupError, PermissionError):
        pass
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def kvm_available() -> bool:
    return os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)


def tools_missing() -> list[str]:
    return [t for t in ("qemu-system-x86_64", "qemu-img", "smbd", "smbpasswd")
            if not shutil.which(t)]


SCREEN_PNG = None  # wird in integrate() gesetzt


def _ppm_to_png(ppm: bytes) -> bytes:
    """Minimaler PPM(P6)→PNG-Konverter ohne Zusatzpakete."""
    import struct
    import zlib
    parts, i = [], 0
    while len(parts) < 4:                      # Magic, Breite, Höhe, Maxval
        while ppm[i:i + 1].isspace():
            i += 1
        if ppm[i:i + 1] == b"#":
            i = ppm.index(b"\n", i) + 1
            continue
        j = i
        while not ppm[j:j + 1].isspace():
            j += 1
        parts.append(ppm[i:j])
        i = j
    i += 1
    w, h = int(parts[1]), int(parts[2])
    data = ppm[i:i + w * h * 3]
    raw = b"".join(b"\x00" + data[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def screenshot(sock: pathlib.Path, ppm: pathlib.Path) -> None:
    """Bildschirm der VM über den QEMU-Monitor abgreifen → STATE/vm-screen.png"""
    import socket
    from . import settings
    try:
        ppm.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(str(sock))
            s.sendall(f"screendump {ppm}\n".encode())
            time.sleep(1.5)
        if ppm.exists() and ppm.stat().st_size > 100:
            png = _ppm_to_png(ppm.read_bytes())
            tmp = settings.STATE / "vm-screen.png.tmp"
            tmp.write_bytes(png)
            tmp.replace(settings.STATE / "vm-screen.png")
    except Exception:  # noqa: BLE001 – Diagnose darf den Build nie stören
        pass


def _crlf(text: str) -> bytes:
    return text.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii")


def _run_cmd(password: str, lcu: list[str], extra: list[str], reset_base: bool,
             set_edition: str | None = None) -> str:
    lines = [
        "@echo off",
        "setlocal",
        "wpeinit",
        "wpeutil DisableFirewall >nul 2>&1",
        # Netzwerk abwarten: net use wiederholen (Ping auf 10.0.2.2 klappt mit QEMU-User-Net nicht)
        "set n=0",
        ":waitnet",
        "set /a n+=1",
        "echo [clawlite] Verbinde mit \\\\10.0.2.2\\work (Versuch %n%) ...",
        f"net use Z: \\\\10.0.2.2\\work {password} /user:{SMB_USER} /persistent:no > X:\\nu.txt 2>&1 && goto net",
        "type X:\\nu.txt",
        "if %n% geq 40 goto bye",
        "ping -n 6 127.0.0.1 >nul",
        "goto waitnet",
        ":net",
        "set L=Z:\\log.txt",
        "echo [clawlite] WinPE gestartet >> %L%",
        "(echo select disk 0& echo clean& echo create partition primary& echo format fs=ntfs quick label=work& echo assign letter=W) > X:\\dp.txt",
        "diskpart /s X:\\dp.txt >> %L% 2>&1 || goto fail",
        "mkdir W:\\mount W:\\scratch W:\\updates",
        "echo [clawlite] kopiere install.wim und Updates >> %L%",
        "copy /y Z:\\install.wim W:\\install.wim >> %L% 2>&1 || goto fail",
        "if exist Z:\\updates\\*.msu copy /y Z:\\updates\\*.* W:\\updates\\ >> %L% 2>&1 || goto fail",
        "echo [clawlite] Image einhaengen >> %L%",
        "dism /English /Mount-Image /ImageFile:W:\\install.wim /Index:1 /MountDir:W:\\mount /ScratchDir:W:\\scratch >> %L% 2>&1 || goto fail",
    ]
    # Das Setup-WinPE hat kein vollständiges DISM (Paket-Installation → 0x80004002).
    # Für alle Servicing-Schritte daher das DISM aus dem eingehängten Image nehmen.
    lines += [
        "set DX=dism",
        "echo [clawlite] DISM fuer Servicing: %DX% >> %L%",
    ]
    if set_edition:
        # Edition offline umstellen (z. B. Enterprise LTSC → IoT Enterprise LTSC).
        # Wird die Ziel-Edition nicht angeboten, bleibt die bisherige – kein Abbruch.
        lines += [
            "echo [clawlite] moegliche Ziel-Editionen: >> %L%",
            "%DX% /English /Image:W:\\mount /Get-TargetEditions >> %L% 2>&1",
            f"echo [clawlite] Edition umstellen auf {set_edition} >> %L%",
            f"%DX% /English /Image:W:\\mount /Set-Edition:{set_edition} /ScratchDir:W:\\scratch >> %L% 2>&1 || goto noedition",
            "echo OK> Z:\\edition.txt",
            "goto editiondone",
            ":noedition",
            "copy /y X:\\Windows\\Logs\\DISM\\dism.log Z:\\dism-edition.log >nul 2>&1",
            f"echo [clawlite] {set_edition} wird nicht angeboten - Edition bleibt unveraendert >> %L%",
            "echo SKIP> Z:\\edition.txt",
            ":editiondone",
        ]
    # Bei Checkpoint-Updates genügt das neueste LCU-MSU; DISM nimmt die übrigen
    # MSUs aus demselben Ordner automatisch als Voraussetzung mit.
    for name in lcu + extra:
        lines += [
            f"echo [clawlite] Update: {name} >> %L%",
            f"%DX% /English /Image:W:\\mount /Add-Package /PackagePath:W:\\updates\\{name} /ScratchDir:W:\\scratch >> %L% 2>&1 || goto fail",
        ]
    if reset_base:
        lines += [
            "echo [clawlite] Komponentenbereinigung (ResetBase) >> %L%",
            "%DX% /English /Image:W:\\mount /Cleanup-Image /StartComponentCleanup /ResetBase /ScratchDir:W:\\scratch >> %L% 2>&1",
        ]
    lines += [
        "echo [clawlite] Image speichern >> %L%",
        "dism /English /Unmount-Image /MountDir:W:\\mount /Commit /ScratchDir:W:\\scratch >> %L% 2>&1 || goto fail",
        "echo [clawlite] Image exportieren >> %L%",
        "dism /English /Export-Image /SourceImageFile:W:\\install.wim /SourceIndex:1 /DestinationImageFile:W:\\out.wim /Compress:max >> %L% 2>&1 || goto fail",
        "echo [clawlite] zurueckkopieren >> %L%",
        "copy /y W:\\out.wim Z:\\out.wim >> %L% 2>&1 || goto fail",
        "echo OK> Z:\\done.txt",
        "goto bye",
        ":fail",
        "echo [clawlite] FEHLER - Abbruch >> %L%",
        "copy /y X:\\Windows\\Logs\\DISM\\dism.log Z:\\dism.log >nul 2>&1",
        "dism /English /Unmount-Image /MountDir:W:\\mount /Discard >nul 2>&1",
        "echo FAIL> Z:\\done.txt",
        ":bye",
        "net use Z: /delete /y >nul 2>&1",
        "wpeutil shutdown",
    ]
    return "\r\n".join(lines) + "\r\n"


WINPESHL = "[LaunchApps]\r\n%WINDIR%\\System32\\cmd.exe, /c X:\\clawlite\\run.cmd\r\n"


def _smb_conf(base: pathlib.Path, share: pathlib.Path) -> pathlib.Path:
    st = base / "samba"
    for d in ("private", "lock", "state", "cache", "pid", "log"):
        (st / d).mkdir(parents=True, exist_ok=True)
    conf = st / "smb.conf"
    conf.write_text(f"""[global]
  workgroup = WORKGROUP
  server role = standalone server
  interfaces = lo
  bind interfaces only = yes
  smb ports = 445
  disable netbios = yes
  server min protocol = SMB2_10
  map to guest = never
  passdb backend = tdbsam:{st / 'private' / 'passdb.tdb'}
  private dir = {st / 'private'}
  lock directory = {st / 'lock'}
  state directory = {st / 'state'}
  cache directory = {st / 'cache'}
  pid directory = {st / 'pid'}
  log file = {st / 'log' / 'smbd.log'}
  max log size = 1000
  log level = 2 auth_audit:3
  load printers = no
  printing = bsd
  printcap name = /dev/null
  disable spoolss = yes

[work]
  path = {share}
  read only = no
  valid users = {SMB_USER}
  force user = root
""")
    return conf


def integrate(wim: pathlib.Path, media: pathlib.Path, updates: list[dict],
              work: pathlib.Path, log, reset_base: bool = True,
              memory_mb: int = 4096, set_edition: str | None = None) -> dict:
    """Baut Updates in `wim` ein und stellt optional die Edition um.
    Rückgabe: {"edition": "OK" | "SKIP" | None}"""
    missing = tools_missing()
    if missing:
        raise builder.BuildError(f"Für die Update-Integration fehlt: {', '.join(missing)}")
    boot_wim = builder.ifind(media, "sources/boot.wim")
    etfs = builder.ifind(media, "boot/etfsboot.com")
    if not boot_wim or not etfs:
        raise builder.BuildError("boot.wim oder etfsboot.com fehlt in der ISO")

    lcu = [u for u in updates if u["kind"] == "lcu"]
    extra = [u for u in updates if u["kind"] != "lcu"]
    # Haupt-MSU = Datei, deren Name die KB-Nummer des Titels enthält
    lcu_main = [u["name"] for u in lcu if not u["title"].startswith("Voraussetzung")]
    extra_main = [u["name"] for u in extra if not u["title"].startswith("Voraussetzung")]

    sv = work / "servicing"
    share = sv / "share"
    (share / "updates").mkdir(parents=True)
    pe = sv / "pe"
    password = secrets.token_hex(12)

    # 1 ─ WinPE-Boot-ISO
    from . import settings
    (settings.STATE / "vm-screen.png").unlink(missing_ok=True)
    log("  WinPE vorbereiten")
    pe.mkdir(parents=True)
    for rel in ("bootmgr", "boot"):
        src = builder.ifind(media, rel)
        if src is None:
            raise builder.BuildError(f"{rel} fehlt in der ISO")
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, pe / src.name)
    (pe / "sources").mkdir()
    pe_wim = pe / "sources" / "boot.wim"
    # WinRE aus dem Image verwenden: hat ein vollständiges DISM (DismHost/COM).
    # Das Setup-WinPE (boot.wim) scheitert bei Paket-Operationen mit 0x80004002.
    re_dir = sv / "winre"
    pe_src = boot_wim
    try:
        builder.run(["wimextract", wim, "1", "/Windows/System32/Recovery/Winre.wim",
                     f"--dest-dir={re_dir}", "--no-acls"], log, quiet=True)
        found = builder.ifind(re_dir, "Winre.wim")
        if found:
            pe_src = found
            log("  verwende WinRE aus dem Image als WinPE")
    except builder.BuildError:
        log("  ! Winre.wim nicht im Image – nehme Setup-WinPE (Updates evtl. nicht möglich)")
    builder.run(["wimexport", pe_src, "1", pe_wim, "--boot"], log, quiet=True)
    shutil.rmtree(re_dir, ignore_errors=True)
    (sv / "run.cmd").write_bytes(_run_cmd(password, lcu_main, extra_main,
                                                  reset_base and bool(updates), set_edition).encode("ascii"))
    (sv / "winpeshl.ini").write_bytes(WINPESHL.encode("ascii"))
    builder.run(["wimupdate", pe_wim, "1",
                 f"--command=add '{sv / 'run.cmd'}' '/clawlite/run.cmd'"], log, quiet=True)
    builder.run(["wimupdate", pe_wim, "1",
                 f"--command=add '{sv / 'winpeshl.ini'}' '/Windows/System32/winpeshl.ini'"], log, quiet=True)
    # Bluescreen im WinPE stehen lassen statt Neustart → Fehlercode im Bildschirmfoto
    from . import tweaks
    builder.apply_offline_reg(pe_wim, {"SYSTEM": "Windows Registry Editor Version 5.00\n\n" + tweaks._with_parents(
        "[HKEY_LOCAL_MACHINE\\SYSTEM\\ControlSet001\\Control\\CrashControl]\n"
        "\"AutoReboot\"=dword:00000000\n", "SYSTEM")}, sv, log)
    pe_iso = sv / "winpe.iso"
    builder.run(["xorriso", "-as", "mkisofs", "-iso-level", "3", "-N", "-d", "-J", "-joliet-long",
                 "-volid", "CLAWPE", "-b", etfs.relative_to(media).as_posix(),
                 "-no-emul-boot", "-boot-load-size", "8", "-o", pe_iso, pe], log, quiet=True)
    shutil.rmtree(pe)

    # 2 ─ Dateien auf den Share
    log("  Dateien für WinPE bereitstellen")
    try:
        os.link(wim, share / "install.wim")   # gleiche Platte → kein Kopieren
    except OSError:
        shutil.copy2(wim, share / "install.wim")
    for u in updates:
        dst = share / "updates" / u["name"]
        try:
            os.link(u["path"], dst)
        except OSError:
            shutil.copy2(u["path"], dst)

    disk = sv / "work.qcow2"
    builder.run(["qemu-img", "create", "-f", "qcow2", disk, "80G"], log, quiet=True)

    # 3 ─ Samba
    conf = _smb_conf(sv, share)
    subprocess.run(["smbpasswd", "-c", str(conf), "-s", "-a", SMB_USER],
                   input=f"{password}\n{password}\n", text=True, check=True,
                   capture_output=True)
    smbd = start_smbd(conf)
    time.sleep(2)
    if smbd.poll() is not None:
        raise builder.BuildError("smbd konnte nicht starten (Port 445 belegt?) – "
                                 f"siehe {sv / 'samba' / 'log' / 'smbd.log'}")

    # 4 ─ QEMU
    kvm = kvm_available()
    cpus = max(2, min(8, (os.cpu_count() or 4)))
    cmd = ["qemu-system-x86_64", "-machine", "pc,accel=" + ("kvm" if kvm else "tcg"),
           "-cpu", (os.environ.get("VM_CPU") or
                    ("host,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_time" if kvm else "max")),
           "-smp", str(cpus), "-m", str(memory_mb), "-rtc", "base=localtime",
           "-drive", f"file={disk},format=qcow2,if=ide,index=0,cache=unsafe",
           "-drive", f"file={pe_iso},media=cdrom,if=ide,index=2,readonly=on",
           "-boot", "d", "-netdev", "user,id=n0", "-device", "e1000,netdev=n0",
           "-display", "none", "-vga", "std", "-no-reboot",
           "-monitor", f"unix:{sv / 'mon.sock'},server,nowait",
           "-serial", f"file:{sv / 'serial.log'}"]
    # VNC immer intern (für noVNC in der Oberfläche); mit VM_VNC=true auch von außen
    if os.environ.get("VM_VNC", "").lower() in ("1", "true", "yes"):
        cmd += ["-vnc", f"0.0.0.0:{VNC_DISPLAY}"]
        log(f"  VNC von außen erreichbar: <host>:{5900 + VNC_DISPLAY}")
    else:
        cmd += ["-vnc", f"127.0.0.1:{VNC_DISPLAY}"]
    timeout = (4 if kvm else 30) * 3600
    log(f"  QEMU startet ({'KVM' if kvm else 'ohne KVM – sehr langsam!'}, {cpus} CPUs, {memory_mb} MB)")
    logf = share / "log.txt"
    pos, t0 = 0, time.time()
    # QEMU-Ausgabe in eine Datei – eine nie gelesene Pipe läuft voll und friert QEMU ein
    qlog_path = sv / "qemu.log"
    qlog = open(qlog_path, "wb")
    q = subprocess.Popen([str(c) for c in cmd], stdout=qlog, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    q_pos = ser_pos = 0
    try:
        last_progress = 0.0
        smblog = sv / "samba" / "log" / "smbd.log"
        smb_pos, last_shot, warned = 0, 0.0, False
        while q.poll() is None:
            time.sleep(3)
            if time.time() - last_shot > (4 if time.time() - t0 < 180 else 15):
                last_shot = time.time()
                screenshot(sv / "mon.sock", sv / "screen.ppm")
            serial = sv / "serial.log"
            if serial.exists():
                sd = serial.read_bytes()
                if len(sd) > ser_pos:
                    for raw in sd[ser_pos:].replace(b"\r", b"\n").split(b"\n"):
                        line = raw.decode("cp850", "replace").strip()
                        if line:
                            log("  pe: " + line[:240])
                    ser_pos = len(sd)
            qdata = qlog_path.read_bytes()
            if len(qdata) > q_pos:
                for raw in qdata[q_pos:].splitlines()[:20]:
                    log("  qemu: " + raw.decode("utf-8", "replace")[:240])
                q_pos = len(qdata)
            if smblog.exists():
                sdata = smblog.read_bytes()
                if len(sdata) > smb_pos:
                    for raw in sdata[smb_pos:].splitlines():
                        line = raw.decode("utf-8", "replace").strip()
                        if any(k in line for k in ("NT_STATUS", "Auth:", "connect to service",
                                                   "failed", "denied", "Error", "signing")):
                            log("  smb: " + line[:240])
                    smb_pos = len(sdata)
            if not warned and not logf.exists() and time.time() - t0 > 600:
                warned = True
                log("! Nach 10 Minuten noch keine Meldung aus WinPE – siehe VM-Bildschirm in der Oberfläche")
            if time.time() - t0 > timeout:
                q.kill()
                raise builder.BuildError("Zeitüberschreitung bei der Update-Integration")
            if logf.exists():
                data = logf.read_bytes()
                if len(data) > pos:
                    chunk, pos = data[pos:], len(data)
                    for raw in chunk.replace(b"\r", b"\n").split(b"\n"):
                        line = raw.decode("cp437", "replace").strip()
                        if not line:
                            continue
                        if "%" in line and line.startswith("["):  # DISM-Fortschrittsbalken
                            if time.time() - last_progress < 15:
                                continue
                            last_progress = time.time()
                        log("  │ " + line)
        log(f"  QEMU beendet nach {(time.time() - t0) / 60:.1f} min (Exit-Code {q.returncode})")
    finally:
        qlog.close()
        if q.poll() is None:
            q.kill()
        stop_group(smbd)

    for name in ("dism-edition.log", "dism.log"):
        dl = share / name
        if dl.exists():
            text = dl.read_bytes().decode("utf-8", "replace")
            if "\x00" in text[:200]:
                text = dl.read_bytes().decode("utf-16-le", "replace")
            errs = [l.strip() for l in text.splitlines() if ", Error" in l or "failed" in l.lower()]
            log(f"  {name}: {len(errs)} Fehlerzeilen")
            for l in errs[-25:]:
                log("  dism: " + l[:260])
            if os.environ.get("KEEP_WORK"):
                shutil.copy2(dl, sv / name)
    done = (share / "done.txt").read_text(errors="replace").strip() if (share / "done.txt").exists() else ""
    if done != "OK" or not (share / "out.wim").exists():
        raise builder.BuildError("Update-Integration fehlgeschlagen" +
                                 ("" if done else " (WinPE hat sich nicht gemeldet – Netzwerk/SMB?)"))
    edition = None
    if set_edition:
        ef = share / "edition.txt"
        edition = ef.read_text(errors="replace").strip() if ef.exists() else "SKIP"
    mins = (time.time() - t0) / 60
    (share / "install.wim").unlink(missing_ok=True)
    wim.unlink()
    shutil.move(share / "out.wim", wim)
    if not os.environ.get("KEEP_WORK"):
        shutil.rmtree(sv, ignore_errors=True)
    log(f"  ✓ WinPE-Durchlauf fertig ({mins:.0f} min)")
    return {"edition": edition}
