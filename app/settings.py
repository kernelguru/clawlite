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
PROFILES_FILE = DATA / "profiles.yaml"

# Automatische Prüfung auf neue Versionen (Stunden, 0 = aus)
AUTO_CHECK_HOURS = float(os.environ.get("AUTO_CHECK_HOURS", "0") or 0)
# Bei neuen Versionen automatisch mit den letzten Build-Einstellungen neu bauen
AUTO_BUILD = os.environ.get("AUTO_BUILD", "false").lower() in ("1", "true", "yes")
# Wie viele fertige ISOs behalten werden (0 = alle)
KEEP_OUTPUTS = int(os.environ.get("KEEP_OUTPUTS", "3") or 0)


def init() -> None:
    for d in (ISO_DIR, CACHE, WORK, OUT, STATE):
        d.mkdir(parents=True, exist_ok=True)
    for name in ("sources.yaml", "profiles.yaml"):
        target = DATA / name
        if not target.exists():
            shutil.copy(DEFAULTS / name, target)
