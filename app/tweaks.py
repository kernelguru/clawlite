"""Katalog aller Tweaks.

phase:
  offline – wird beim Build per hivex direkt in die Registry der WIM geschrieben
  system  – läuft in SetupComplete.cmd (als SYSTEM, vor dem ersten Login)
  user    – läuft beim ersten Login (setup-user.ps1)
Die eigentliche Umsetzung für system/user steht in payload/setup-*.ps1.
"""

CATALOG = {
    "telemetry_off": {
        "name": "Telemetrie minimal",
        "desc": "AllowTelemetry=0 (Security-Level, nur Enterprise/LTSC), DiagTrack und dmwappushservice aus.",
        "phase": ["system"],
        "risk": "low",
    },
    "consumer_features_off": {
        "name": "Keine Vorschläge/Werbung",
        "desc": "Consumer Features, Tipps und stille App-Installationen aus.",
        "phase": ["system", "user"],
        "risk": "low",
    },
    "gamedvr_off": {
        "name": "Game DVR aus",
        "desc": "Hintergrundaufnahme der Game Bar aus – spart CPU/GPU. Die Game Bar selbst bleibt nutzbar "
                "(MSI Center M braucht sie für die Quick Settings).",
        "phase": ["user"],
        "risk": "low",
    },
    "hibernate_off": {
        "name": "Ruhezustand aus",
        "desc": "Entfernt hiberfil.sys (spart mehrere GB). Standby funktioniert weiter.",
        "phase": ["system"],
        "risk": "low",
    },
    "reserved_storage_off": {
        "name": "Reservierter Speicher aus",
        "desc": "Gibt ca. 7 GB für Update-Reserve frei.",
        "phase": ["system"],
        "risk": "low",
    },
    "compact_os": {
        "name": "CompactOS",
        "desc": "Systemdateien komprimiert – spart ca. 2 GB, kaum CPU-Kosten.",
        "phase": ["system"],
        "risk": "low",
    },
    "services_trim": {
        "name": "Unnötige Dienste",
        "desc": "Maps, Standort, RetailDemo, RemoteRegistry, Fehlerberichte u. a. aus bzw. manuell.",
        "phase": ["system"],
        "risk": "low",
    },
    "vbs_off": {
        "name": "VBS / Speicher-Integrität aus",
        "desc": "Virtualisierungsbasierte Sicherheit und HVCI aus – bringt auf Meteor Lake spürbar FPS.",
        "phase": ["system"],
        "risk": "medium",
    },
    "search_index_off": {
        "name": "Suchindexierung aus",
        "desc": "Dienst WSearch deaktiviert – weniger RAM und Hintergrund-I/O. Startmenü-Suche wird langsamer.",
        "phase": ["system"],
        "risk": "low",
    },
    "sysmain_off": {
        "name": "SysMain aus",
        "desc": "Superfetch/Prefetch-Dienst aus – weniger RAM-Belegung.",
        "phase": ["system"],
        "risk": "low",
    },
    "updates_manual": {
        "name": "Updates nur manuell",
        "desc": "Windows Update lädt nichts automatisch und überschreibt keine Treiber (z. B. den Intel-GPU-Treiber).",
        "phase": ["system"],
        "risk": "medium",
    },
    "ram_trim": {
        "name": "RAM sparen",
        "desc": "Edge ohne Startup Boost/Hintergrundmodus; Druckwarteschlange, Diagnose­dienste, "
                "Übermittlungsoptimierung und Connected Devices aus bzw. manuell. Touch-Tastatur bleibt.",
        "phase": ["system"],
        "risk": "low",
    },
    "bg_apps_off": {
        "name": "Hintergrund-Apps aus",
        "desc": "Intel Energy Server und Autostart der Intel-Grafiksoftware aus, kein Sperrbildschirm, "
                "keine Websuche im Startmenü. Spart ca. 0,8–1 GB RAM. Xbox-App bleibt unangetastet.",
        "phase": ["system", "user"],
        "risk": "low",
    },
    "nahimic_off": {
        "name": "Ohne Nahimic",
        "desc": "Nahimic-Audioeffekte (eigener Hintergrunddienst) nicht installieren. "
                "Lautsprecher klingen evtl. etwas flacher.",
        "phase": ["build"],
        "risk": "low",
        "skip_items": ["Nahimic Driver"],
    },
    "defender_off": {
        "name": "Defender aus",
        "desc": "Defender-Dienste und SmartScreen offline in der WIM deaktiviert. Kein Virenschutz mehr!",
        "phase": ["offline"],
        "risk": "high",
    },
}

# Offline-Registry für Tweaks mit phase "offline": {tweak: {hive: reg-text}}
_DEFENDER_SERVICES = [
    "WinDefend", "WdNisSvc", "WdNisDrv", "WdFilter", "WdBoot",
    "Sense", "SecurityHealthService",
]

OFFLINE_REG = {
    "defender_off": {
        "SYSTEM": "".join(
            f"[HKEY_LOCAL_MACHINE\\SYSTEM\\ControlSet001\\Services\\{svc}]\n"
            f"\"Start\"=dword:00000004\n\n"
            for svc in _DEFENDER_SERVICES
        ),
        "SOFTWARE": (
            "[HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows Defender]\n"
            "\"DisableAntiSpyware\"=dword:00000001\n\n"
            "[HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows\\System]\n"
            "\"EnableSmartScreen\"=dword:00000000\n\n"
            "[HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows Defender Security Center\\Notifications]\n"
            "\"DisableNotifications\"=dword:00000001\n\n"
        ),
    },
}


def _with_parents(text: str, hive: str) -> str:
    """hivexregedit legt fehlende Zwischenschlüssel nicht an – daher jeden
    Elternschlüssel vorher als leeren Abschnitt einfügen."""
    root = f"HKEY_LOCAL_MACHINE\\{hive}"
    seen: set[str] = set()
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("[") and line.endswith("]"):
            key = line[1:-1]
            parts = key[len(root):].strip("\\").split("\\")
            for i in range(1, len(parts)):
                parent = root + "\\" + "\\".join(parts[:i])
                if parent.lower() not in seen:
                    seen.add(parent.lower())
                    out += [f"[{parent}]", ""]
            seen.add(key.lower())
        out.append(line)
    return "\n".join(out) + "\n"


def offline_reg_for(tweaks: list[str]) -> dict[str, str]:
    """Fasst alle Offline-Registry-Änderungen pro Hive zusammen."""
    out: dict[str, str] = {}
    for t in tweaks:
        for hive, text in OFFLINE_REG.get(t, {}).items():
            out[hive] = out.get(hive, "") + text
    return {h: "Windows Registry Editor Version 5.00\n\n" + _with_parents(t, h)
            for h, t in out.items()}
