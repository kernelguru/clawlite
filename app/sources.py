"""Quellen auflösen (neueste Versionen finden) und herunterladen."""
from __future__ import annotations

import hashlib
import pathlib
import json
import re
import time
import urllib.parse
from dataclasses import asdict, dataclass

import httpx
import yaml

from . import settings

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) clawlite/1.0",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
}
MSI_API = "https://www.msi.com/api/v1/product/support/panel"
RESOLVED_FILE = settings.STATE / "resolved.json"


@dataclass
class Item:
    source_id: str
    title: str
    version: str
    url: str
    filename: str
    category: str = ""
    sha256: str | None = None
    size: int | None = None
    release: str = ""
    mode: str = "auto"
    install_args: str | None = None
    winpe: bool = False
    excluded: bool = False          # per exclude abgewählt – wird angezeigt, aber nicht gebaut


# --------------------------------------------------------------- YAML

def load_config() -> dict:
    return yaml.safe_load(settings.SOURCES_FILE.read_text(encoding="utf-8")) or {}


def validate_config_text(text: str) -> dict:
    cfg = yaml.safe_load(text) or {}
    if not isinstance(cfg.get("sources"), list):
        raise ValueError("'sources' muss eine Liste sein")
    ids = set()
    for s in cfg["sources"]:
        if not isinstance(s, dict) or not s.get("id") or not s.get("type"):
            raise ValueError("Jede Quelle braucht 'id' und 'type'")
        if s["id"] in ids:
            raise ValueError(f"Doppelte id: {s['id']}")
        if s["type"] not in RESOLVERS:
            raise ValueError(f"Unbekannter Typ '{s['type']}' bei {s['id']}")
        ids.add(s["id"])
    for p in cfg.get("winget_packages", []) or []:
        if not isinstance(p, dict) or not p.get("id"):
            raise ValueError("winget_packages: jeder Eintrag braucht 'id'")
    return cfg


def save_config_text(text: str) -> None:
    validate_config_text(text)
    settings.SOURCES_FILE.write_text(text, encoding="utf-8")


def set_item_excluded(source_id: str, title: str, excluded: bool) -> None:
    """Einzelnes Paket einer Quelle ab-/anwählen (exclude-Liste), Kommentare bleiben erhalten."""
    import json as _json
    text = settings.SOURCES_FILE.read_text(encoding="utf-8")
    lines = text.splitlines()
    cfg = yaml.safe_load(text) or {}
    src = next((x for x in cfg.get("sources", []) if x.get("id") == source_id), None)
    if src is None:
        raise KeyError(source_id)
    current = list(src.get("exclude") or [])
    if excluded and title not in current:
        current.append(title)
    if not excluded:
        current = [t for t in current if t != title]
    new_line = "exclude: " + _json.dumps(current, ensure_ascii=False)
    start = end = None
    for i, line in enumerate(lines):
        m = re.match(r"^\s*-\s*id:\s*(\S+)", line)
        if m:
            if start is not None:
                end = i
                break
            if m.group(1).strip("'\"") == source_id:
                start = i
        elif start is not None and re.match(r"^\S", line):   # nächster Top-Level-Abschnitt
            end = i
            break
    if start is None:
        raise KeyError(source_id)
    end = end if end is not None else len(lines)
    indent = None
    for i in range(start + 1, end):
        m = re.match(r"^(\s+)exclude:", lines[i])
        if m:
            # mehrzeilige Liste darunter entfernen
            j = i + 1
            while j < end and re.match(r"^\s+-\s", lines[j]) and \
                    len(lines[j]) - len(lines[j].lstrip()) > len(m.group(1)):
                j += 1
            lines[i:j] = [m.group(1) + new_line]
            break
        if indent is None and re.match(r"^\s+\w+:", lines[i]):
            indent = re.match(r"^(\s+)", lines[i]).group(1)
    else:
        lines.insert(start + 1, (indent or "    ") + new_line)
    save_config_text("\n".join(lines) + "\n")
    # zwischengespeicherten Status anpassen, damit die Oberfläche es sofort zeigt
    res = load_resolved()
    for it in res.get(source_id, {}).get("items", []):
        if it.get("title") == title:
            it["excluded"] = excluded
    RESOLVED_FILE.write_text(json.dumps(res, indent=2), encoding="utf-8")


def set_enabled(source_id: str, enabled: bool) -> None:
    """Schaltet eine Quelle an/aus, ohne Kommentare in der YAML zu zerstören."""
    text = settings.SOURCES_FILE.read_text(encoding="utf-8")
    lines = text.splitlines()
    in_block = False
    for i, line in enumerate(lines):
        m = re.match(r"^\s*-\s*id:\s*(\S+)", line)
        if m:
            in_block = m.group(1).strip("'\"") == source_id
            continue
        if in_block and re.match(r"^\s+enabled:", line):
            indent = line[: len(line) - len(line.lstrip())]
            rest = line.split("#", 1)
            comment = ("   #" + rest[1]) if len(rest) > 1 else ""
            lines[i] = f"{indent}enabled: {'true' if enabled else 'false'}{comment}"
            save_config_text("\n".join(lines) + "\n")
            return
    raise KeyError(source_id)


# --------------------------------------------------------------- Resolver

def _client() -> httpx.Client:
    return httpx.Client(headers=UA, timeout=httpx.Timeout(60, read=300),
                        follow_redirects=True)


def _args_for(src: dict, title: str) -> str | None:
    a = src.get("install_args")
    if isinstance(a, dict):
        return a.get(title)
    return a


def resolve_msi(src: dict, c: httpx.Client) -> list[Item]:
    r = c.get(MSI_API, params={"product": src["product"],
                               "type": src.get("category", "driver")})
    r.raise_for_status()
    data = r.json()
    if data.get("status", {}).get("code") not in (200, "200", None):
        raise RuntimeError(f"MSI-API meldet {data.get('status')}")
    dl = data["result"]["downloads"]
    include = set(src.get("include") or [])
    exclude = set(src.get("exclude") or [])
    os_filter = src.get("os")
    newest: dict[str, dict] = {}
    for cat in dl.get("type_title", []) or []:
        for e in dl.get(cat) or []:
            title = (e.get("download_title") or "").strip()
            if not title or (include and title not in include):
                continue
            if os_filter and e.get("os") and e["os"] != os_filter:
                continue
            url = e.get("download_url") or ""
            if not url.startswith("https://download.msi.com/"):
                continue  # Store-Links (UWP) etc. überspringen
            old = newest.get(title)
            if old is None or (e.get("download_release") or "") > (old.get("download_release") or ""):
                newest[title] = e
    if include and not newest:
        raise RuntimeError(f"Keine der Einträge {sorted(include)} gefunden")
    items = []
    winpe_cats = set(src.get("winpe_categories") or [])
    for title, e in sorted(newest.items()):
        # MSI liefert z. B. "SHA-256:<hash><br>" – nur den Hex-Wert nehmen
        m = re.search(r"[0-9a-fA-F]{64}", e.get("download_sha256") or "")
        sha = m.group(0).lower() if m else None
        try:
            size = int(e.get("download_size") or 0) or None
        except (TypeError, ValueError):
            size = None
        cat = e.get("type_title") or ""
        items.append(Item(
            source_id=src["id"], title=title,
            version=str(e.get("download_version") or ""),
            url=e["download_url"], filename=e["download_url"].rsplit("/", 1)[-1],
            category=cat, sha256=sha, size=size,
            release=e.get("download_release") or "",
            mode=src.get("mode", "auto"), install_args=_args_for(src, title),
            winpe=cat in winpe_cats, excluded=title in exclude,
        ))
    return items


def resolve_github(src: dict, c: httpx.Client) -> list[Item]:
    r = c.get(f"https://api.github.com/repos/{src['repo']}/releases/latest",
              headers={"Accept": "application/vnd.github+json"})
    r.raise_for_status()
    rel = r.json()
    items = []
    for pattern in src.get("assets") or []:
        rx = re.compile(pattern)
        match = next((a for a in rel.get("assets", []) if rx.search(a["name"])), None)
        if match is None:
            raise RuntimeError(f"Kein Asset passt zu {pattern!r} in {rel.get('tag_name')}")
        digest = match.get("digest") or ""
        items.append(Item(
            source_id=src["id"], title=match["name"], version=rel.get("tag_name", ""),
            url=match["browser_download_url"], filename=match["name"],
            category="tool", size=match.get("size"),
            sha256=digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None,
            release=(rel.get("published_at") or "")[:10],
            mode=src.get("mode", "auto"), install_args=_args_for(src, match["name"]),
        ))
    return items


def _vkey(s: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", s))


def resolve_intel(src: dict, c: httpx.Client) -> list[Item]:
    r = c.get(src["page"])
    r.raise_for_status()
    links = sorted(set(re.findall(src["pattern"], r.text)),
                   key=lambda u: _vkey(u.rsplit("/", 1)[-1]))
    if not links:
        raise RuntimeError("Kein Download-Link auf der Intel-Seite gefunden "
                           "(Layout geändert oder Bot-Schutz)")
    url = links[-1]
    name = url.rsplit("/", 1)[-1]
    ver = ".".join(re.findall(r"\d+", name))
    return [Item(source_id=src["id"], title=src.get("name", name), version=ver,
                 url=url, filename=name, category=src.get("category", ""),
                 mode=src.get("mode", "installer"),
                 install_args=_args_for(src, src.get("name", name)))]


def resolve_url(src: dict, c: httpx.Client) -> list[Item]:
    url = src["url"]
    name = src.get("filename") or url.rsplit("/", 1)[-1].split("?")[0]
    return [Item(source_id=src["id"], title=src.get("name", name),
                 version=str(src.get("version", "fest")), url=url, filename=name,
                 sha256=(src.get("sha256") or None), mode=src.get("mode", "auto"),
                 install_args=_args_for(src, src.get("name", name)),
                 winpe=bool(src.get("winpe")))]


CATALOG = "https://www.catalog.update.microsoft.com"


def _catalog_search(c: httpx.Client, query: str) -> list[dict]:
    r = c.get(f"{CATALOG}/Search.aspx", params={"q": query})
    r.raise_for_status()
    html = r.text
    rows = []
    # Titel-Links: <a id='GUID_link' ... >Titel</a>  (Anführungszeichen ' oder ")
    for m in re.finditer(r"""id=["']([0-9a-fA-F-]{36})_link["'][^>]*>(.*?)</a>""", html, re.S):
        uid = m.group(1)
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(2))).strip()
        # Spalte 4 = "Last Updated" (m/d/yyyy)
        d = re.search(rf"""id=["']{uid}_C4_R\d+["'][^>]*>\s*(\d{{1,2}})/(\d{{1,2}})/(\d{{4}})""", html)
        date = f"{d.group(3)}-{int(d.group(1)):02d}-{int(d.group(2)):02d}" if d else ""
        rows.append({"id": uid, "title": title, "date": date})
    if not rows and "No results found" not in html:
        raise RuntimeError("Catalog-Antwort nicht lesbar (Seitenaufbau geändert?)")
    return rows


def _catalog_files(c: httpx.Client, uid: str) -> list[str]:
    payload = json.dumps([{"size": 0, "languages": "", "uidInfo": uid, "updateID": uid}])
    r = c.post(f"{CATALOG}/DownloadDialog.aspx", data={"updateIDs": payload})
    r.raise_for_status()
    urls = re.findall(r"downloadInformation\[\d+\]\.files\[\d+\]\.url\s*=\s*'([^']+)'", r.text)
    if not urls:
        raise RuntimeError("Keine Download-Links im Catalog-Dialog gefunden")
    return list(dict.fromkeys(urls))


def resolve_catalog(src: dict, c: httpx.Client) -> list[Item]:
    """Neuestes passendes Update aus dem Microsoft Update Catalog (inkl. Checkpoint-MSUs)."""
    include = [re.compile(p, re.I) for p in src.get("include", [])]
    exclude = [re.compile(p, re.I) for p in src.get("exclude", [])]
    rows = [r for r in _catalog_search(c, src["query"])
            if all(p.search(r["title"]) for p in include)
            and not any(p.search(r["title"]) for p in exclude)]
    if not rows:
        raise RuntimeError("Kein passendes Update im Catalog gefunden")
    best = max(rows, key=lambda r: (r["date"], r["title"]))
    kb = re.search(r"KB\d+", best["title"])
    items = []
    for url in _catalog_files(c, best["id"]):
        name = url.rsplit("/", 1)[-1]
        if not name.lower().endswith((".msu", ".cab")):
            continue
        m = re.search(r"_([0-9a-f]{40})\.", name)  # Catalog-Dateinamen enthalten SHA-1
        items.append(Item(
            source_id=src["id"], title=best["title"] if kb and kb.group(0).lower() in name.lower()
            else f"Voraussetzung für {kb.group(0) if kb else best['title']}: {name}",
            version=kb.group(0) if kb else best["date"], url=url, filename=name,
            category=src.get("kind", "update"), release=best["date"], mode="update",
            install_args=("sha1:" + m.group(1)) if m else None,
        ))
    if not items:
        raise RuntimeError(f"{best['title']}: keine .msu-Dateien")
    return items


RESOLVERS = {
    "ms_catalog": resolve_catalog,
    "msi_api": resolve_msi,
    "github_release": resolve_github,
    "intel_scrape": resolve_intel,
    "url": resolve_url,
}


def resolve_source(src: dict, c: httpx.Client | None = None) -> dict:
    own = c is None
    c = c or _client()
    try:
        items = RESOLVERS[src["type"]](src, c)
        return {"ok": True, "items": [asdict(i) for i in items], "error": None,
                "checked": time.time()}
    except Exception as e:  # noqa: BLE001 – Fehler soll in der UI landen
        return {"ok": False, "items": [], "error": f"{type(e).__name__}: {e}",
                "checked": time.time()}
    finally:
        if own:
            c.close()


def resolve_all(only_enabled: bool = False) -> dict:
    cfg = load_config()
    result = {}
    with _client() as c:
        for src in cfg.get("sources", []):
            if only_enabled and not src.get("enabled", True):
                continue
            result[src["id"]] = resolve_source(src, c)
    old = load_resolved()
    old.update(result)
    RESOLVED_FILE.write_text(json.dumps(old, indent=2), encoding="utf-8")
    return old


def load_resolved() -> dict:
    try:
        return json.loads(RESOLVED_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def fingerprint(resolved: dict, cfg: dict) -> str:
    """Kennung der aktuell aktiven Versionen – zum Erkennen von Updates."""
    enabled = {s["id"] for s in cfg.get("sources", []) if s.get("enabled", True)}
    parts = sorted(
        f"{sid}:{i['title']}:{i['version']}"
        for sid, r in resolved.items() if sid in enabled
        for i in r.get("items", [])
    )
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


# --------------------------------------------------------------- Download

def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.\-+ ]", "_", urllib.parse.unquote(name)).strip() or "download"


def download(item: Item, c: httpx.Client, log) -> pathlib.Path:
    d = settings.CACHE / item.source_id
    d.mkdir(parents=True, exist_ok=True)
    dest = d / _safe_name(item.filename)
    if dest.exists():
        if not item.sha256 or _sha256(dest) == item.sha256:
            log(f"  ✓ Cache: {dest.name}")
            return dest
        log(f"  ! Prüfsumme im Cache passt nicht mehr, lade neu: {dest.name}")
    url = urllib.parse.quote(item.url, safe=":/?&=%#+~")
    tmp = dest.with_name(dest.name + ".part")
    log(f"  ↓ {item.title} {item.version} ({(item.size or 0) / 1e6:.0f} MB)")
    with c.stream("GET", url) as r:
        r.raise_for_status()
        done, next_mark = 0, 100_000_000
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
                done += len(chunk)
                if done >= next_mark:
                    log(f"    … {done / 1e6:.0f} MB")
                    next_mark += 100_000_000
    if item.mode == "update" and (item.install_args or "").startswith("sha1:"):
        h = hashlib.sha1()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != item.install_args[5:]:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-1 stimmt nicht für {item.filename}")
        log("    SHA-1 ok")
    if item.sha256:
        got = _sha256(tmp)
        if got != item.sha256:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 stimmt nicht für {item.filename}: {got} != {item.sha256}")
        log("    SHA-256 ok")
    tmp.replace(dest)
    return dest
