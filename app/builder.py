"""Build-Pipeline: ISO entpacken → Edition wählen → Offline-Tweaks →
Treiber/Tools laden & einsortieren → autounattend + Skripte → ISO bauen."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import time
import zipfile
from xml.sax.saxutils import escape

import yaml

from . import servicing, settings, sources, tweaks
from .sources import Item

FAT32_LIMIT = 4_000_000_000


class BuildError(RuntimeError):
    pass


# --------------------------------------------------------------- Helfer

def run(cmd: list[str], log, cwd=None, quiet=False) -> str:
    """Führt einen Befehl aus und streamt die Ausgabe ins Log."""
    log("$ " + " ".join(str(c) for c in cmd))
    p = subprocess.Popen([str(c) for c in cmd], cwd=cwd, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    out, buf, last = [], b"", 0.0
    assert p.stdout
    while True:
        chunk = p.stdout.read(4096)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()
        for raw in parts:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            out.append(line)
            # Fortschrittszeilen drosseln
            if not quiet and (time.time() - last > 2 or "%" not in line):
                log("  " + line)
                last = time.time()
    if buf:
        out.append(buf.decode("utf-8", "replace"))
    rc = p.wait()
    if rc != 0:
        tail = "\n".join(out[-15:])
        raise BuildError(f"Befehl fehlgeschlagen (rc={rc}): {cmd[0]}\n{tail}")
    return "\n".join(out)


def ifind(base: pathlib.Path, rel: str) -> pathlib.Path | None:
    """Pfad case-insensitiv auflösen (ISO-Inhalte haben wechselnde Schreibweise)."""
    cur = base
    for part in pathlib.PurePosixPath(rel).parts:
        if not cur.is_dir():
            return None
        nxt = next((c for c in cur.iterdir() if c.name.lower() == part.lower()), None)
        if nxt is None:
            return None
        cur = nxt
    return cur


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")[:40] or "pkg"


def write_windows_text(src: pathlib.Path, dst: pathlib.Path, bom: bool = False):
    """CRLF-Zeilenenden; PowerShell 5.1 braucht UTF-8 mit BOM für Umlaute."""
    text = src.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n")
    dst.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8" if bom else "ascii", "replace"))


def infs_in(d: pathlib.Path) -> list[pathlib.Path]:
    return [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() == ".inf"]


# --------------------------------------------------------------- WIM

def list_editions(wim: pathlib.Path, log) -> list[dict]:
    text = run(["wiminfo", wim], log, quiet=True)
    eds, cur = [], {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z ]+?)\s*:\s*(.*)$", line)
        if not m:
            continue
        k, v = m.group(1).strip(), m.group(2).strip()
        if k == "Index":
            if cur:
                eds.append(cur)
            cur = {"index": int(v)}
        elif cur and k in ("Name", "Edition ID", "Display Name", "Architecture"):
            cur[k] = v
    if cur:
        eds.append(cur)
    return eds


def pick_edition(eds: list[dict], wanted: str | None) -> dict:
    if not eds:
        raise BuildError("Keine Editionen in install.wim gefunden")
    if wanted:
        rx = re.compile(wanted, re.I)
        for e in eds:
            if rx.search(e.get("Name", "")) or rx.search(e.get("Edition ID", "")):
                return e
        raise BuildError(f"Keine Edition passt zu {wanted!r}: "
                         + ", ".join(e.get("Name", "?") for e in eds))
    def score(e):
        n = e.get("Name", "").lower()
        return (("iot" in n) * 4 + ("ltsc" in n) * 2 - ("subscription" in n) * 3)
    return max(eds, key=score)


EDITION_NAMES = {
    "IoTEnterpriseS": "Windows 11 IoT Enterprise LTSC",
    "EnterpriseS": "Windows 11 Enterprise LTSC",
}


def set_wim_edition(wim: pathlib.Path, edition: str, log):
    """WIM-Metadaten an die neue Edition anpassen – Setup prüft den Key gegen EDITIONID."""
    name = EDITION_NAMES.get(edition, f"Windows 11 {edition}")
    run(["wiminfo", wim, "1",
         "--image-property", f"NAME={name}",
         "--image-property", f"DESCRIPTION={name}",
         "--image-property", f"DISPLAYNAME={name}",
         "--image-property", f"DISPLAYDESCRIPTION={name}",
         "--image-property", f"FLAGS={edition}",
         "--image-property", f"WINDOWS/EDITIONID={edition}"], log)


def apply_offline_reg(wim: pathlib.Path, regs: dict[str, str], work: pathlib.Path, log):
    hives = {"SYSTEM": "/Windows/System32/config/SYSTEM",
             "SOFTWARE": "/Windows/System32/config/SOFTWARE"}
    hd = work / "hives"
    hd.mkdir(parents=True, exist_ok=True)
    for hive, text in regs.items():
        src = hives[hive]
        run(["wimextract", wim, "1", src, f"--dest-dir={hd}", "--no-acls"], log, quiet=True)
        reg = hd / f"{hive}.reg"
        reg.write_text(text, encoding="utf-8")
        run(["hivexregedit", "--merge", "--prefix", f"HKEY_LOCAL_MACHINE\\{hive}",
             hd / hive, reg], log)
        run(["wimupdate", wim, "1", f"--command=add '{hd / hive}' '{src}'"], log)


# --------------------------------------------------------------- Pakete

def silent_args(exe: pathlib.Path, log) -> str | None:
    """Erkennt gängige Installer-Typen und liefert passende Silent-Switches."""
    if exe.suffix.lower() == ".msi":
        return "/qn /norestart"
    try:
        subprocess.run(["innoextract", "-i", str(exe)], check=True,
                       capture_output=True, timeout=60)
        return "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-"
    except Exception:  # noqa: BLE001
        pass
    with open(exe, "rb") as f:
        head = f.read(8 << 20)
    if b"Nullsoft" in head or b"NSIS" in head:
        return "/S"
    if b"InstallShield" in head:
        return "/s /v\"/qn /norestart\""
    if b"WiX Toolset" in head or b"WixBundle" in head:
        return "/quiet /norestart"
    return None


def pick_installer(d: pathlib.Path) -> pathlib.Path | None:
    files = [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in (".exe", ".msi")]
    if not files:
        return None
    for pref in ("setup.exe", "installer.exe", "install.exe"):
        for f in files:
            if f.name.lower() == pref:
                return f
    return max(files, key=lambda p: p.stat().st_size)


def unpack(path: pathlib.Path, dest: pathlib.Path, log):
    dest.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() in (".zip", ".7z", ".cab"):
        run(["7z", "x", "-y", f"-o{dest}", path], log, quiet=True)
    else:
        shutil.copy2(path, dest / path.name)


def stage_item(item: Item, path: pathlib.Path, work: pathlib.Path,
               setup_dir: pathlib.Path, winpe_dir: pathlib.Path, log) -> dict:
    """Sortiert ein heruntergeladenes Paket als Treiber, Installer oder winget-Datei ein."""
    name = slug(f"{item.title}-{item.version}")
    tmp = work / "pkg" / name
    if tmp.exists():
        shutil.rmtree(tmp)

    if item.mode == "winget_bootstrap":
        wd = setup_dir / "Winget"
        wd.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".zip":
            unpack(path, wd / "deps", log)
        else:
            shutil.copy2(path, wd / path.name)
        return {"type": "winget", "title": item.title}

    unpack(path, tmp, log)

    if item.mode in ("auto", "driver"):
        found = infs_in(tmp)
        if not found:
            # EXE-Pakete (z. B. Intel-Installer) sind oft 7z/Inno-Archive
            for exe in [p for p in tmp.rglob("*.exe")]:
                x = tmp / f"_x_{slug(exe.stem)}"
                try:
                    run(["7z", "x", "-y", f"-o{x}", exe], log, quiet=True)
                except BuildError:
                    try:
                        run(["innoextract", "-s", "-d", x, exe], log, quiet=True)
                    except BuildError:
                        pass
            found = infs_in(tmp)
        if found:
            target = setup_dir / "Drivers" / name
            shutil.copytree(tmp, target)
            if item.winpe:
                shutil.copytree(tmp, winpe_dir / name)
            log(f"  → Treiber: {item.title} ({len(found)} INF)")
            return {"type": "driver", "title": item.title, "version": item.version,
                    "path": f"Drivers\\{name}", "infs": len(found)}
        if item.mode == "driver":
            raise BuildError(f"{item.title}: keine .inf-Dateien gefunden")
        # sonst: als Installer weiter (ohne die _x_-Extrakte)
        for x in tmp.glob("_x_*"):
            shutil.rmtree(x, ignore_errors=True)

    exe = pick_installer(tmp)
    if exe is None:
        raise BuildError(f"{item.title}: weder Treiber noch Installer im Paket")
    args = item.install_args if item.install_args is not None else silent_args(exe, log)
    target = setup_dir / "Installers" / name
    shutil.copytree(tmp, target)
    rel = exe.relative_to(tmp).as_posix().replace("/", "\\")
    log(f"  → Installer: {item.title} – "
        + (f"silent mit '{args}'" if args is not None else "kein Silent-Switch bekannt → manuell"))
    return {"type": "installer", "title": item.title, "version": item.version,
            "path": f"Installers\\{name}\\{rel}", "args": args}


def collect_packages(cfg, resolved, tw, c, work, stage_dir, winpe_dir, log,
                     want_updates: bool = True):
    """Lädt alle Pakete der aktiven Quellen und sortiert sie ein.
    Windows-Updates (mode=update) werden nur geladen und separat zurückgegeben."""
    staged, failed, updates = [], [], []
    # Quellen mit "replaces" zuerst: gelingen sie, entfällt das ersetzte Paket,
    # sonst bleibt es als Rückfall drin (z. B. Intel-WLAN statt Killer-Suite).
    srcs = sorted(cfg.get("sources", []), key=lambda s: 0 if s.get("replaces") else 1)
    skip: set[str] = set()
    for t in tw:
        skip.update(tweaks.CATALOG[t].get("skip_items", []))
    for src in srcs:
        if not src.get("enabled", True):
            continue
        r = resolved.get(src["id"], {})
        if not r.get("ok"):
            msg = f"{src['id']}: {r.get('error')}"
            log(f"! Quelle fehlgeschlagen – {msg}"
                + (" (Rückfall auf ersetztes Paket)" if src.get("replaces") else ""))
            if not src.get("replaces"):
                failed.append(msg)
            continue
        log(f"• {src.get('name', src['id'])}")
        ok = True
        for d in r["items"]:
            item = Item(**d)
            if item.excluded:
                continue
            if item.title in skip:
                log(f"  – übersprungen: {item.title}")
                continue
            if item.mode == "update":
                if not want_updates:
                    continue
                try:
                    path = sources.download(item, c, log)
                    updates.append({"kind": item.category, "title": item.title,
                                    "name": path.name, "path": path, "version": item.version})
                except Exception as e:  # noqa: BLE001
                    ok = False
                    failed.append(f"{item.title}: {e}")
                    log(f"! {item.title}: {e}")
                continue
            try:
                path = sources.download(item, c, log)
                staged.append(stage_item(item, path, work, stage_dir, winpe_dir, log))
            except Exception as e:  # noqa: BLE001
                ok = False
                msg = f"{item.title}: {e}"
                log(f"! {msg}")
                if not src.get("replaces"):
                    failed.append(msg)
        if ok and src.get("replaces"):
            rep = src["replaces"]
            skip.update(rep if isinstance(rep, list) else [rep])
            log(f"  ersetzt: {rep}")
        elif src.get("replaces"):
            log(f"  Rückfall: {src['replaces']} wird stattdessen verwendet")
    return staged, failed, updates


# --------------------------------------------------------------- Unattend

def render_unattend(opts: dict) -> str:
    tpl = (settings.PAYLOAD / "autounattend.xml").read_text(encoding="utf-8")
    user = opts.get("username") or "Gamer"
    pw = opts.get("password") or ""
    key = (opts.get("product_key") or "").strip()
    pk = (f"<ProductKey><Key>{escape(key)}</Key><WillShowUI>OnError</WillShowUI></ProductKey>"
          if key else "")
    disk = ""
    if opts.get("wipe_disk"):
        disk = (settings.PAYLOAD / "diskconfig.xml").read_text(encoding="utf-8")
    values = {
        "LOCALE": escape(opts.get("locale") or "de-DE"),
        "INPUT": escape(opts.get("input_locale") or "0407:00000407"),
        "TIMEZONE": escape(opts.get("timezone") or "W. Europe Standard Time"),
        "COMPUTERNAME": escape((opts.get("computername") or "CLAW")[:15]),
        "USERNAME": escape(user),
        "PASSWORD": escape(pw),
        "PRODUCTKEY": pk,
        "DISKCONFIG": disk,
        "INSTALLTO": ("<InstallTo><DiskID>0</DiskID><PartitionID>3</PartitionID></InstallTo>"
                      if opts.get("wipe_disk") else ""),
    }
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


_MEM_WARNED = False


def memory_limit_bytes() -> int:
    """Verfügbarer RAM – berücksichtigt MEMORY_LIMIT_GB und das cgroup-Limit (mem_limit).
    Achtung: Docker im LXC sieht in /proc/meminfo die Werte des Hosts, nicht die des LXC."""
    global _MEM_WARNED
    if os.environ.get("MEMORY_LIMIT_GB"):
        return int(float(os.environ["MEMORY_LIMIT_GB"]) * (1 << 30))
    avail = 0
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                avail = int(line.split()[1]) * 1024
    except OSError:
        pass
    for f in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = open(f).read().strip()
            if v.isdigit() and int(v) < 1 << 60:
                used = 0
                for u in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
                    try:
                        used = int(open(u).read().strip())
                        break
                    except (OSError, ValueError):
                        pass
                avail = min(avail or 1 << 62, max(int(v) - used, 0))
                return avail
        except OSError:
            pass
    if not _MEM_WARNED:
        _MEM_WARNED = True
        print("WARNUNG: kein Speicherlimit gefunden – nutze Host-Werte aus /proc/meminfo. "
              "Im LXC bitte mem_limit in der docker-compose.yml setzen.", flush=True)
    return avail


def solid_threads(log) -> int:
    """LZMS solid braucht in der Praxis bis ~2 GiB pro Thread (gemessen: 4 Threads
    sprengen 6 GB) – Threads ans freie RAM anpassen, 1,5 GiB Reserve für den Rest."""
    if os.environ.get("WIM_THREADS"):
        return max(1, int(os.environ["WIM_THREADS"]))
    free_gib = memory_limit_bytes() / (1 << 30)
    if _MEM_WARNED and not os.environ.get("MEMORY_LIMIT_GB"):
        log("! Kein Speicherlimit erkannt – Wert kommt evtl. vom Proxmox-Host statt vom LXC. "
            "mem_limit in der docker-compose.yml setzen!")
    n = max(1, min(os.cpu_count() or 1, int((free_gib - 1.5) / 2)))
    log(f"  {free_gib:.1f} GiB RAM frei → {n} Thread(s) für LZMS")
    return n


# --------------------------------------------------------------- Zwischenstand

def save_checkpoint(work: pathlib.Path, data: dict) -> None:
    (work / "checkpoint.json").write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                          encoding="utf-8")


def load_checkpoint(work: pathlib.Path) -> dict | None:
    """Zwischenstand nach dem WinPE-Durchlauf laden. Erkennt auch Arbeitsordner aus
    älteren Versionen (ohne checkpoint.json), wenn WinPE fertig gemeldet hat."""
    f = work / "checkpoint.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
    share = work / "servicing" / "share"
    done = share / "done.txt"
    if not ((work / "install.wim").exists() and (work / "media").is_dir()
            and done.exists() and done.read_text(errors="replace").strip() == "OK"):
        return None
    try:
        opts = json.loads((settings.STATE / "last_build.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ed_file = share / "edition.txt"
    ed_ok = ed_file.exists() and ed_file.read_text(errors="replace").strip() == "OK"
    conv = opts.get("convert_edition", "auto")
    if ed_ok:
        edition = "IoTEnterpriseS" if conv in ("auto", "", None) else conv
    else:
        info = subprocess.run(["wiminfo", str(work / "install.wim"), "1"],
                              capture_output=True, text=True).stdout
        m = re.search(r"Edition ID:\s*(\S+)", info)
        edition = m.group(1) if m else ""
    kbs = sorted({m.group(0).upper() for p in (share / "updates").glob("*")
                  if (m := re.search(r"kb\d+", p.name, re.I))})
    cp = {"stage": "serviced", "edition_result": edition,
          "edition_name": EDITION_NAMES.get(edition, ""),
          "integrated": kbs, "failed": [], "opts": opts,
          "set_edition_pending": ed_ok, "legacy": True}
    save_checkpoint(work, cp)
    return cp


# --------------------------------------------------------------- Pipeline

def build(job, opts: dict) -> pathlib.Path:
    log = job.log
    iso = settings.ISO_DIR / pathlib.Path(opts["iso"]).name
    if not iso.is_file():
        raise BuildError(f"ISO nicht gefunden: {iso.name}")
    prof_cfg = yaml.safe_load(settings.PROFILES_FILE.read_text(encoding="utf-8"))
    profile_id = opts.get("profile", "safe")
    profile = prof_cfg["profiles"].get(profile_id)
    if not profile:
        raise BuildError(f"Unbekanntes Profil {profile_id}")
    tw = opts.get("tweaks") or profile["tweaks"]
    unknown = [t for t in tw if t not in tweaks.CATALOG]
    if unknown:
        raise BuildError(f"Unbekannte Tweaks: {unknown}")

    free = shutil.disk_usage(settings.DATA).free
    need = 60e9 if opts.get("integrate_updates", True) else 25e9
    if free < need:
        log(f"! Achtung: nur {free / 1e9:.0f} GB frei, empfohlen sind ≥ {need / 1e9:.0f} GB")

    resume = opts.get("resume_dir")
    if resume:
        work = settings.WORK / pathlib.Path(resume).name
        cp = load_checkpoint(work)
        if not cp:
            raise BuildError(f"Kein fortsetzbarer Zwischenstand in {work.name}")
    else:
        work = settings.WORK / job.id
    media = work / "media"
    tmp_wim = work / "install.wim"
    media.mkdir(parents=True, exist_ok=bool(resume))
    ok = False

    try:
        if resume:
            job.step("Fortsetzen nach WinPE-Durchlauf")
            log(f"  Zwischenstand aus {work.name}: Edition {cp['edition_result']}, "
                f"Updates: {', '.join(cp['integrated']) or 'keine'}")
            # Reste eines halb fertigen Laufs entfernen
            for leftover in (media / "sources" / "$OEM$", media / "$WinPEDriver$",
                             work / "stage", work / "pkg", work / "hives"):
                shutil.rmtree(leftover, ignore_errors=True)
            for f in ("install.esd", "install.swm", "install2.swm"):
                (media / "sources" / f).unlink(missing_ok=True)
            if cp.get("set_edition_pending"):
                set_wim_edition(tmp_wim, cp["edition_result"], log)
            ed = {"Name": cp.get("edition_name") or EDITION_NAMES.get(cp["edition_result"], ""),
                  "Edition ID": cp["edition_result"]}
            cfg = sources.load_config()
            resolved = sources.resolve_all(only_enabled=True)
            setup_dir = media / "sources" / "$OEM$" / "$1" / "ClawSetup"
            stage_dir = work / "stage"
            winpe_dir = media / "$WinPEDriver$"
            setup_dir.mkdir(parents=True)
            stage_dir.mkdir()
            winpe_dir.mkdir()
            job.step("Treiber & Tools laden")
            with sources._client() as c:
                staged, failed, _ = collect_packages(
                    cfg, resolved, tw, c, work, stage_dir, winpe_dir, log, want_updates=False)
            failed = cp.get("failed", []) + failed
            integrated = cp["integrated"]
            edition_result = cp["edition_result"]
        else:
            # 1 ─ ISO entpacken
            job.step("ISO entpacken")
            run(["7z", "x", "-y", f"-o{media}", iso], log, quiet=True)
            src_wim = ifind(media, "sources/install.wim") or ifind(media, "sources/install.esd")
            if src_wim is None:
                raise BuildError("sources/install.wim bzw. install.esd fehlt – ist das eine Windows-ISO?")

            # 2 ─ Edition
            job.step("Edition auswählen")
            eds = list_editions(src_wim, log)
            for e in eds:
                log(f"  [{e['index']}] {e.get('Name')} ({e.get('Architecture', '?')})")
            ed = pick_edition(eds, opts.get("edition"))
            log(f"  → verwende Index {ed['index']}: {ed.get('Name')}")

            job.step("Edition exportieren")
            run(["wimexport", src_wim, str(ed["index"]), tmp_wim, "--compress=LZX"], log)
            src_wim.unlink()

            # 4 ─ Treiber & Tools
            job.step("Quellen prüfen")
            cfg = sources.load_config()
            resolved = sources.resolve_all(only_enabled=True)
            setup_dir = media / "sources" / "$OEM$" / "$1" / "ClawSetup"
            stage_dir = work / "stage"          # wird als payload.zip auf die ISO gepackt
            winpe_dir = media / "$WinPEDriver$"
            setup_dir.mkdir(parents=True)
            stage_dir.mkdir()
            winpe_dir.mkdir()
            job.step("Treiber & Tools laden")
            with sources._client() as c:
                staged, failed, updates = collect_packages(
                    cfg, resolved, tw, c, work, stage_dir, winpe_dir, log,
                    want_updates=bool(opts.get("integrate_updates", True)))
            # Windows-Updates per QEMU/WinPE fest einbauen
            # Edition umstellen? (Standard: Enterprise LTSC → IoT Enterprise LTSC)
            conv = opts.get("convert_edition", "auto")
            src_ed = ed.get("Edition ID", "")
            target = None
            if conv == "auto" and src_ed == "EnterpriseS":
                target = "IoTEnterpriseS"
            elif conv not in ("auto", "none", "", None) and conv != src_ed:
                target = conv
            if target:
                log(f"  Edition: {src_ed} → {target}")

            # Windows-Updates einbauen / Edition umstellen per QEMU/WinPE
            integrated = []
            edition_result = src_ed
            if updates or target:
                job.step("WinPE: " + " & ".join(x for x in (
                    "Windows-Updates einbauen" if updates else "",
                    f"Edition → {target}" if target else "") if x))
                try:
                    res = servicing.integrate(tmp_wim, media, updates, work, log,
                                              reset_base=opts.get("reset_base", True),
                                              set_edition=target)
                    integrated = sorted({u["title"] for u in updates
                                         if not u["title"].startswith("Voraussetzung")})
                    if target and res.get("edition") == "OK":
                        edition_result = target
                        set_wim_edition(tmp_wim, target, log)
                    elif target:
                        msg = f"Edition {target} wurde von DISM nicht angeboten – bleibt {src_ed}"
                        log("! " + msg)
                        failed.append(msg)
                except Exception as e:  # noqa: BLE001
                    msg = f"WinPE-Durchlauf: {e}"
                    log(f"! {msg} – Image bleibt ohne Updates/Umstellung")
                    failed.append(msg)
                    if not tmp_wim.exists():
                        raise
            elif opts.get("integrate_updates", True):
                log("  (keine Windows-Updates gefunden/aktiviert)")
            save_checkpoint(work, {
                "stage": "serviced", "edition_result": edition_result,
                "edition_name": EDITION_NAMES.get(edition_result, ed.get("Name")),
                "integrated": integrated, "failed": failed, "opts": opts,
            })

        # 4b ─ Offline-Registry
        regs = tweaks.offline_reg_for(tw)
        if regs:
            job.step("Offline-Registry anpassen")
            apply_offline_reg(tmp_wim, regs, work, log)

        if failed and opts.get("strict"):
            raise BuildError("Abbruch wegen fehlgeschlagener Quellen (strict):\n" + "\n".join(failed))
        if not any(winpe_dir.iterdir()):
            winpe_dir.rmdir()
        # Als ZIP verpacken: umgeht Pfadlängen-/Namensgrenzen von ISO9660/Joliet.
        # Windows entpackt es in SetupComplete mit dem eingebauten tar.exe.
        job.step("Paket packen")
        zpath = setup_dir / "payload.zip"
        # Deflate: Treiber schrumpfen deutlich; tar.exe unter Windows entpackt das nativ
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6,
                             allowZip64=True) as z:
            for f in sorted(stage_dir.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(stage_dir).as_posix())
        shutil.rmtree(stage_dir)
        log(f"  payload.zip: {zpath.stat().st_size / 1e9:.2f} GB")

        # 5 ─ Skripte & Konfiguration
        job.step("Setup-Skripte schreiben")
        for f in ("setup-system.ps1", "setup-user.ps1"):
            write_windows_text(settings.PAYLOAD / f, setup_dir / f, bom=True)
        sc = media / "sources" / "$OEM$" / "$$" / "Setup" / "Scripts"
        sc.mkdir(parents=True)
        write_windows_text(settings.PAYLOAD / "SetupComplete.cmd", sc / "SetupComplete.cmd")
        winget_ids = [{"id": p["id"], "name": p.get("name", p["id"]),
                       "source": p.get("source", "winget"), "stage": p.get("stage", "post")}
                      for p in cfg.get("winget_packages", []) or [] if p.get("enabled", True)]
        conf = {
            "profile": profile_id,
            "tweaks": tw,
            "drivers": [s for s in staged if s["type"] == "driver"],
            "installers": [s for s in staged if s["type"] == "installer"],
            "winget": winget_ids if any(s["type"] == "winget" for s in staged) else [],
            "built": time.strftime("%Y-%m-%d %H:%M"),
            "failed": failed,
            "updates": integrated,
            "edition_id": edition_result,
        }
        (setup_dir / "config.json").write_text(json.dumps(conf, indent=2, ensure_ascii=False),
                                               encoding="utf-8")
        (media / "autounattend.xml").write_text(render_unattend(opts), encoding="utf-8")

        # 6 ─ WIM final komprimieren
        job.step("install.wim komprimieren")
        comp = opts.get("compression", "esd")
        if comp == "esd":
            final = media / "sources" / "install.esd"
            n = solid_threads(log)
            run(["wimexport", tmp_wim, "1", final, "--solid", f"--threads={n}"], log)
        else:
            final = media / "sources" / "install.wim"
            run(["wimexport", tmp_wim, "1", final, "--compress=LZX"], log)
        (work / "checkpoint.json").unlink(missing_ok=True)   # ab hier nicht mehr fortsetzbar
        tmp_wim.unlink()
        if final.stat().st_size > FAT32_LIMIT and not opts.get("fat32"):
            log(f"  {final.name} ist {final.stat().st_size / 1e9:.2f} GB – USB-Stick mit Rufus (NTFS) "
                "oder Ventoy (exFAT) erstellen; für FAT32 die Option „FAT32-kompatibel“ wählen")
        elif final.stat().st_size > FAT32_LIMIT:
            log("  Datei > 4 GB → wird für FAT32-USB-Sticks gesplittet (install.swm)")
            if final.suffix == ".esd":
                wim = media / "sources" / "install.wim"
                run(["wimexport", final, "1", wim, "--compress=LZX"], log)
                final.unlink()
                final = wim
            run(["wimsplit", final, media / "sources" / "install.swm", "3800"], log)
            final.unlink()
        log(f"  Image: {sum(p.stat().st_size for p in (media / 'sources').glob('install.*')) / 1e9:.2f} GB")

        # 7 ─ ISO bauen
        job.step("ISO erstellen")
        efi = (ifind(media, "efi/microsoft/boot/efisys_noprompt.bin")
               if opts.get("no_prompt", True) else None) \
            or ifind(media, "efi/microsoft/boot/efisys.bin")
        bios = ifind(media, "boot/etfsboot.com")
        if efi is None:
            raise BuildError("efisys.bin fehlt – ISO nicht UEFI-bootfähig")
        stamp = time.strftime("%Y%m%d-%H%M")
        out = settings.OUT / f"clawlite-{profile_id}-{stamp}.iso"
        cmd = ["xorriso", "-compliance", "joliet_long_paths:joliet_long_names",
               "-as", "mkisofs", "-iso-level", "3", "-N", "-d", "-full-iso9660-filenames",
               "-J", "-joliet-long", "-volid", "CLAWLITE"]
        if bios:
            cmd += ["-b", bios.relative_to(media).as_posix(), "-no-emul-boot",
                    "-boot-load-size", "8", "-eltorito-alt-boot"]
        cmd += ["-e", efi.relative_to(media).as_posix(), "-no-emul-boot",
                "-o", out, media]
        run(cmd, log)
        (out.with_suffix(".json")).write_text(json.dumps({
            **conf, "iso": iso.name,
            "edition": EDITION_NAMES.get(edition_result, ed.get("Name")),
            "fingerprint": sources.fingerprint(resolved, cfg),
            "size": out.stat().st_size,
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"✓ Fertig: {out.name} ({out.stat().st_size / 1e9:.2f} GB)")
        if failed:
            log(f"! {len(failed)} Paket(e) fehlen – siehe oben")
        prune_outputs(log)
        ok = True
        return out
    finally:
        resumable = (work / "checkpoint.json").exists()
        if not os.environ.get("KEEP_WORK") and (ok or not resumable):
            shutil.rmtree(work, ignore_errors=True)
        elif resumable and not ok:
            log("  Zwischenstand bleibt erhalten – der Build kann fortgesetzt werden")


def prune_outputs(log):
    if settings.KEEP_OUTPUTS <= 0:
        return
    isos = sorted(settings.OUT.glob("clawlite-*.iso"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in isos[settings.KEEP_OUTPUTS:]:
        log(f"  alte ISO gelöscht: {old.name}")
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)
