"""Pfade und Grundeinstellungen."""
import os
import pathlib
import shutil

APP_DIR = pathlib.Path(__file__).resolve().parent
DEFAULTS = APP_DIR / "defaults"
PAYLOAD = APP_DIR / "payload"

DATA = pathlib.Path(os.environ.get("DATA_DIR", "/data"))
ISO_DIR = DATA / "iso"        # Original-ISOs (Upload oder direkt hineinkopieren)
CACHE = DATA / "cache"        # heruntergeladene Treiber/Tools
WORK = DATA / "work"          # temporäre Build-Verzeichnisse
OUT = DATA / "output"         # fertige ISOs
STATE = DATA / "state"        # Job-Logs, aufgelöste Versionen

SOURCES_FILE = DATA / "sources.yaml"
# Profile kommen aus dem Image; eigene Profile per /data/profiles.yaml überschreiben.
# Eine unveränderte Kopie aus Version 1 wird entfernt, damit neue Tweaks greifen.
_OLD_PROFILE_HASHES = {"38d8dff09dda5c86526de2a962c6be1be7d1c93b18bd226757d30a4fbda5fb31"}
_user_profiles = DATA / "profiles.yaml"
if _user_profiles.exists():
    import hashlib as _h
    if _h.sha256(_user_profiles.read_bytes()).hexdigest() in _OLD_PROFILE_HASHES:
        _user_profiles.rename(_user_profiles.with_name("profiles.yaml.alt"))
PROFILES_FILE = _user_profiles if _user_profiles.exists() else DEFAULTS / "profiles.yaml"

# Automatische Prüfung auf neue Versionen (Stunden, 0 = aus)
AUTO_CHECK_HOURS = float(os.environ.get("AUTO_CHECK_HOURS", "0") or 0)
# Bei neuen Versionen automatisch mit den letzten Build-Einstellungen neu bauen
AUTO_BUILD = os.environ.get("AUTO_BUILD", "false").lower() in ("1", "true", "yes")
# Wie viele fertige ISOs behalten werden (0 = alle)
KEEP_OUTPUTS = int(os.environ.get("KEEP_OUTPUTS", "3") or 0)


def init() -> None:
    for d in (ISO_DIR, CACHE, WORK, OUT, STATE):
        d.mkdir(parents=True, exist_ok=True)
    if not SOURCES_FILE.exists():
        shutil.copy(DEFAULTS / "sources.yaml", SOURCES_FILE)
    merge_new_default_sources()


def merge_new_default_sources() -> None:
    """Hängt Quellen, die in einem Update neu dazugekommen sind, an /data/sources.yaml an.
    Quellen, die der Nutzer selbst gelöscht hat, kommen nicht zurück."""
    import json
    import re

    import yaml

    known_file = STATE / "known_default_sources.json"
    default_text = (DEFAULTS / "sources.yaml").read_text(encoding="utf-8")
    default_ids = [s["id"] for s in yaml.safe_load(default_text)["sources"]]
    user_text = SOURCES_FILE.read_text(encoding="utf-8")
    user_ids = {s.get("id") for s in (yaml.safe_load(user_text) or {}).get("sources", [])}
    try:
        known = set(json.loads(known_file.read_text()))
    except (FileNotFoundError, json.JSONDecodeError):
        known = user_ids  # Erststart nach Update: alles Vorhandene gilt als bekannt
    new = [i for i in default_ids if i not in known and i not in user_ids]
    if new:
        # Blöcke "  - id: xyz" … bis zum nächsten Eintrag/Abschnitt aus der Default-Datei kopieren
        blocks = re.split(r"(?m)^(?=  - id: |\S)", default_text)
        add = [b.rstrip() for b in blocks if (m := re.match(r"  - id: (\S+)", b)) and m.group(1) in new]
        m = re.search(r"(?m)^\S.*:\s*$", user_text[user_text.find("sources:") + 8:])
        insert_at = (user_text.find("sources:") + 8 + m.start()) if m else len(user_text)
        # vor zugehörige Kommentarzeilen des nächsten Abschnitts setzen
        while True:
            prev = user_text.rfind("\n", 0, max(insert_at - 1, 0))
            if prev < 0 or not user_text[prev + 1:insert_at].startswith("#"):
                break
            insert_at = prev + 1
        block = "\n  # ── neu durch Update ──\n" + "\n\n".join(add) + "\n\n"
        SOURCES_FILE.write_text(user_text[:insert_at].rstrip("\n") + "\n" + block
                                + user_text[insert_at:], encoding="utf-8")
    known_file.write_text(json.dumps(sorted(known | set(default_ids))))
