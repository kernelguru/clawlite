"""clawlite – Web-Oberfläche & API."""
from __future__ import annotations

import json
import pathlib
import shutil
import threading

import yaml
import asyncio

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import isofetch, jobs, servicing, settings, sources, testvm, tweaks

settings.init()
app = FastAPI(title="clawlite")
jobs.restore()
threading.Thread(target=jobs.scheduler, daemon=True).start()

TOOLS = ["7z", "wimlib-imagex", "hivexregedit", "xorriso", "innoextract",
         "qemu-system-x86_64", "smbd"]


def _safe(dirp: pathlib.Path, name: str) -> pathlib.Path:
    p = dirp / pathlib.Path(name).name
    if not p.is_file():
        raise HTTPException(404, "Datei nicht gefunden")
    return p


@app.get("/")
def index():
    return FileResponse(settings.APP_DIR / "static" / "index.html")


@app.get("/api/status")
def status():
    du = shutil.disk_usage(settings.DATA)
    return {
        "tools": {t: bool(shutil.which(t)) for t in TOOLS},
        "free_gb": round(du.free / 1e9, 1),
        "busy": jobs.busy(),
        "kvm": servicing.kvm_available(),
        "novnc": pathlib.Path("/usr/share/novnc/vnc.html").exists(),
        "auto_check_hours": settings.AUTO_CHECK_HOURS,
        "auto_build": settings.AUTO_BUILD,
    }


# ------------------------------------------------------------ ISOs

@app.get("/api/isos")
def list_isos():
    return [{"name": p.name, "size": p.stat().st_size}
            for p in sorted(settings.ISO_DIR.glob("*")) if p.suffix.lower() == ".iso"]


@app.post("/api/isos/upload")
async def upload_iso(request: Request):
    name = pathlib.Path(request.headers.get("x-filename", "")).name
    if not name.lower().endswith(".iso"):
        raise HTTPException(400, "Nur .iso-Dateien")
    dest = settings.ISO_DIR / name
    tmp = dest.with_name(name + ".part")
    with open(tmp, "wb") as f:
        async for chunk in request.stream():
            f.write(chunk)
    tmp.replace(dest)
    return {"name": name, "size": dest.stat().st_size}


@app.post("/api/isos/fetch")
async def fetch_iso(request: Request):
    body = await request.json()
    try:
        return isofetch.start(body.get("url"), body.get("sha256"), body.get("filename"))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e


@app.get("/api/isos/downloads")
def iso_downloads():
    return isofetch.all_downloads()


@app.post("/api/isos/downloads/{did}/cancel")
def cancel_iso_download(did: str):
    return {"ok": isofetch.cancel(did)}


@app.delete("/api/isos/{name}")
def delete_iso(name: str):
    _safe(settings.ISO_DIR, name).unlink()
    return {"ok": True}


# ------------------------------------------------------------ Profile

@app.get("/api/profiles")
def profiles():
    cfg = yaml.safe_load(settings.PROFILES_FILE.read_text(encoding="utf-8"))
    return {"profiles": cfg["profiles"], "catalog": tweaks.CATALOG}


# ------------------------------------------------------------ Quellen

@app.get("/api/sources")
def get_sources():
    return {"yaml": settings.SOURCES_FILE.read_text(encoding="utf-8"),
            "config": sources.load_config(), "resolved": sources.load_resolved()}


@app.put("/api/sources")
async def put_sources(request: Request):
    text = (await request.body()).decode("utf-8")
    try:
        sources.save_config_text(text)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Ungültige YAML: {e}") from e
    return {"ok": True}


@app.post("/api/sources/check")
def check_sources():
    return sources.resolve_all()


@app.post("/api/sources/{sid}/check")
def check_source(sid: str):
    cfg = sources.load_config()
    src = next((s for s in cfg.get("sources", []) if s["id"] == sid), None)
    if not src:
        raise HTTPException(404, "Quelle unbekannt")
    res = sources.resolve_source(src)
    allr = sources.load_resolved()
    allr[sid] = res
    sources.RESOLVED_FILE.write_text(json.dumps(allr, indent=2), encoding="utf-8")
    return res


@app.post("/api/sources/{sid}/enabled")
def toggle_source(sid: str, enabled: bool):
    try:
        sources.set_enabled(sid, enabled)
    except KeyError as e:
        raise HTTPException(404, "Quelle unbekannt (oder ohne 'enabled:'-Zeile)") from e
    return {"ok": True}


@app.post("/api/sources/{sid}/item")
async def toggle_item(sid: str, request: Request):
    body = await request.json()
    try:
        sources.set_item_excluded(sid, body["title"], not body.get("enabled", True))
    except KeyError as e:
        raise HTTPException(404, "Quelle unbekannt") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@app.get("/api/defaults/sources", response_class=PlainTextResponse)
def default_sources():
    return (settings.DEFAULTS / "sources.yaml").read_text(encoding="utf-8")


# ------------------------------------------------------------ Builds

@app.post("/api/builds")
async def start_build(request: Request):
    opts = await request.json()
    if not opts.get("iso"):
        raise HTTPException(400, "Keine ISO gewählt")
    try:
        job = jobs.start(opts)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"id": job.id}


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str):
    try:
        job = jobs.resume(job_id)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"id": job.id}


@app.get("/api/jobs")
def list_jobs():
    return [j.to_dict(since=10**9) for j in jobs.all_jobs()]


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, since: int = 0):
    j = jobs.get(job_id)
    if not j:
        raise HTTPException(404, "Job unbekannt")
    return j.to_dict(since)


@app.get("/api/vm-screen")
def vm_screen():
    p = settings.STATE / "vm-screen.png"
    if not p.exists():
        raise HTTPException(404, "Noch kein Bildschirmfoto")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------ Test-VM

@app.get("/api/testvm")
def testvm_status():
    return testvm.status()


@app.post("/api/testvm/start")
async def testvm_start(request: Request):
    body = await request.json()
    try:
        testvm.start(body["iso"], int(body.get("memory_mb") or 4096))
    except (RuntimeError, KeyError) as e:
        raise HTTPException(409, str(e)) from e
    return testvm.status()


@app.post("/api/testvm/stop")
def testvm_stop(force: bool = False):
    try:
        testvm.stop(force)
    except OSError as e:
        raise HTTPException(500, f"VM nicht erreichbar: {e}") from e
    return testvm.status()


@app.delete("/api/testvm/{iso}")
def testvm_delete(iso: str):
    try:
        testvm.delete(iso)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return testvm.status()


@app.get("/api/outputs")
def outputs():
    out = []
    for p in sorted(settings.OUT.glob("*.iso"), key=lambda p: p.stat().st_mtime, reverse=True):
        meta = p.with_suffix(".json")
        out.append({"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime,
                    "meta": json.loads(meta.read_text(encoding="utf-8"))
                    if meta.exists() else None})
    return out


@app.get("/api/outputs/{name}")
def download_output(name: str):
    p = _safe(settings.OUT, name)
    return FileResponse(p, filename=p.name, media_type="application/octet-stream")


@app.delete("/api/outputs/{name}")
def delete_output(name: str):
    p = _safe(settings.OUT, name)
    p.unlink()
    p.with_suffix(".json").unlink(missing_ok=True)
    return {"ok": True}


# ------------------------------------------------------------ noVNC

@app.websocket("/api/vnc/ws")
async def vnc_ws(ws: WebSocket):
    """WebSocket ↔ QEMU-VNC (127.0.0.1:5900) – nur solange die WinPE-VM läuft."""
    offered = ws.scope.get("subprotocols") or []
    await ws.accept(subprotocol="binary" if "binary" in offered else None)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", 5900 + servicing.VNC_DISPLAY)
    except OSError:
        await ws.close(code=1011, reason="VM läuft gerade nicht")
        return

    async def ws_to_vnc():
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("bytes") or (msg.get("text") or "").encode()
                writer.write(data)
                await writer.drain()
        except (WebSocketDisconnect, ConnectionError):
            pass

    async def vnc_to_ws():
        try:
            while data := await reader.read(65536):
                await ws.send_bytes(data)
        except (WebSocketDisconnect, ConnectionError, RuntimeError):
            pass

    tasks = [asyncio.create_task(ws_to_vnc()), asyncio.create_task(vnc_to_ws())]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in tasks:
        t.cancel()
    writer.close()
    try:
        await ws.close()
    except RuntimeError:
        pass


NOVNC_DIR = pathlib.Path("/usr/share/novnc")
if NOVNC_DIR.is_dir():
    app.mount("/novnc", StaticFiles(directory=NOVNC_DIR, html=True), name="novnc")

app.mount("/static", StaticFiles(directory=settings.APP_DIR / "static"), name="static")
