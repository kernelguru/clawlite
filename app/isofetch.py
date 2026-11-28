"""ISO per URL in /data/iso laden (Hintergrund, mit Fortschritt und optionaler SHA-256-Prüfung)."""
from __future__ import annotations

import hashlib
import re
import threading
import time
import urllib.parse
import uuid

import httpx

from . import settings

_downloads: dict[str, dict] = {}


def _filename(resp: httpx.Response, url: str, wanted: str | None) -> str:
    if wanted:
        name = wanted
    else:
        cd = resp.headers.get("content-disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
        name = urllib.parse.unquote(m.group(1)) if m else \
            urllib.parse.unquote(urllib.parse.urlparse(str(resp.url)).path.rsplit("/", 1)[-1])
    name = re.sub(r"[^\w.\-+]", "_", name.split("/")[-1].split("\\")[-1]).strip("._") or "windows.iso"
    if not name.lower().endswith(".iso"):
        name += ".iso"
    return name


def _run(d: dict):
    tmp = None
    try:
        with httpx.Client(timeout=httpx.Timeout(60, read=600), follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 clawlite/1.0"}) as c:
            with c.stream("GET", d["url"]) as r:
                r.raise_for_status()
                ctype = r.headers.get("content-type", "").lower()
                if "text/html" in ctype:
                    raise RuntimeError("Der Link liefert eine Webseite statt einer Datei – "
                                       "bitte den direkten Download-Link verwenden")
                d["name"] = _filename(r, d["url"], d.get("filename"))
                dest = settings.ISO_DIR / d["name"]
                if dest.exists():
                    raise RuntimeError(f"{d['name']} existiert bereits")
                d["total"] = int(r.headers.get("content-length") or 0) or None
                tmp = dest.with_name(dest.name + ".part")
                h = hashlib.sha256()
                t0, done = time.time(), 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        if d.get("cancel"):
                            raise RuntimeError("abgebrochen")
                        f.write(chunk)
                        h.update(chunk)
                        done += len(chunk)
                        d["done"] = done
                        d["speed"] = done / max(time.time() - t0, 0.1)
        if d["total"] and done != d["total"]:
            raise RuntimeError(f"Download unvollständig ({done} von {d['total']} Bytes)")
        if done < 1_000_000_000:
            raise RuntimeError(f"Datei ist nur {done / 1e6:.0f} MB groß – keine Windows-ISO")
        d["sha256"] = h.hexdigest()
        if d.get("expect") and d["sha256"] != d["expect"]:
            raise RuntimeError(f"SHA-256 stimmt nicht: {d['sha256']}")
        tmp.replace(dest)
        tmp = None
        d["status"] = "fertig"
    except Exception as e:  # noqa: BLE001
        d["status"] = "fehler"
        d["error"] = str(e)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        d["finished"] = time.time()


def start(url: str, sha256: str | None = None, filename: str | None = None) -> dict:
    url = (url or "").strip()
    if not re.match(r"^https?://", url):
        raise ValueError("Bitte eine http(s)-URL angeben")
    expect = (sha256 or "").strip().lower() or None
    if expect and not re.fullmatch(r"[0-9a-f]{64}", expect):
        raise ValueError("SHA-256 muss aus 64 Hex-Zeichen bestehen")
    if any(x["status"] == "läuft" for x in _downloads.values()):
        raise RuntimeError("Es läuft bereits ein ISO-Download")
    d = {"id": uuid.uuid4().hex[:8], "url": url, "expect": expect, "filename": filename or None,
         "status": "läuft", "name": None, "done": 0, "total": None, "speed": 0,
         "sha256": None, "error": None, "started": time.time(), "finished": None}
    _downloads[d["id"]] = d
    threading.Thread(target=_run, args=(d,), daemon=True).start()
    return d


def cancel(did: str) -> bool:
    d = _downloads.get(did)
    if d and d["status"] == "läuft":
        d["cancel"] = True
        return True
    return False


def all_downloads() -> list[dict]:
    return sorted(_downloads.values(), key=lambda d: d["started"], reverse=True)[:5]
