"""Build-Jobs im Hintergrund (immer nur einer gleichzeitig) + Zeitplan."""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
import uuid

from . import builder, settings, sources

_lock = threading.Lock()
_jobs: dict[str, "Job"] = {}
LAST_OPTS = settings.STATE / "last_build.json"


class Job:
    def __init__(self, opts: dict, trigger: str = "manuell"):
        self.id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self.opts = opts
        self.trigger = trigger
        self.status = "wartet"
        self.current = ""
        self.lines: list[str] = []
        self.started = time.time()
        self.finished: float | None = None
        self.output: str | None = None
        self.error: str | None = None
        self.resumable: str | None = None     # Name des Arbeitsordners, wenn fortsetzbar
        self._logfile = settings.STATE / f"job-{self.id}.log"

    def log(self, msg: str):
        line = time.strftime("%H:%M:%S ") + msg
        self.lines.append(line)
        if len(self.lines) > 5000:
            del self.lines[:1000]
        with open(self._logfile, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def step(self, name: str):
        self.current = name
        self.log(f"── {name}")
        self.save()

    def save(self):
        """Status auf Platte, damit ein Neustart des Containers ihn nicht verliert."""
        meta = {k: v for k, v in self.to_dict(since=10**9).items() if k != "lines"}
        meta["opts"] = {k: v for k, v in self.opts.items() if k not in ("password", "product_key")}
        (settings.STATE / f"job-{self.id}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def to_dict(self, since: int = 0) -> dict:
        return {
            "id": self.id, "status": self.status, "step": self.current,
            "trigger": self.trigger, "started": self.started, "finished": self.finished,
            "output": self.output, "error": self.error, "resumable": self.resumable,
            "profile": self.opts.get("profile"), "iso": self.opts.get("iso"),
            "lines": self.lines[since:], "total": len(self.lines),
        }


def _run(job: Job):
    with _lock:
        job.status = "läuft"
        job.save()
        try:
            out = builder.build(job, job.opts)
            job.output = out.name
            job.status = "fertig"
        except Exception as e:  # noqa: BLE001
            job.error = str(e)
            job.status = "fehler"
            job.log("✗ " + str(e))
            job.log(traceback.format_exc())
            work = job.opts.get("resume_dir") or job.id
            if builder.load_checkpoint(settings.WORK / work):
                job.resumable = work
        finally:
            job.finished = time.time()
            job.save()


def restore() -> None:
    """Beim Start: frühere Jobs laden; was noch als 'läuft' markiert war, ist abgebrochen."""
    import shutil
    for meta_file in sorted(settings.STATE.glob("job-*.json"))[-20:]:
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        job = Job.__new__(Job)
        job.id = meta["id"]
        job.opts = meta.get("opts", {})
        job.trigger = meta.get("trigger", "")
        job.current = meta.get("step", "")
        job.started = meta.get("started", 0)
        job.finished = meta.get("finished")
        job.output = meta.get("output")
        job.error = meta.get("error")
        job.status = meta.get("status", "fehler")
        job.resumable = meta.get("resumable")
        job._logfile = settings.STATE / f"job-{job.id}.log"
        try:
            job.lines = job._logfile.read_text(encoding="utf-8").splitlines()[-4000:]
        except OSError:
            job.lines = []
        if job.status in ("läuft", "wartet"):
            job.status = "abgebrochen"
            job.error = "Container wurde während des Builds neu gestartet"
            job.finished = job.finished or time.time()
            job.log("✗ abgebrochen – Container wurde während des Builds neu gestartet")
            job.save()
        _jobs[job.id] = job
    # liegengebliebene Arbeitsordner aufräumen (es läuft nach einem Start nie ein Build)
    # Arbeitsordner: fortsetzbare behalten, Rest aufräumen (nach dem Start läuft kein Build)
    for d in settings.WORK.glob("*"):
        if not d.is_dir():
            continue
        if builder.load_checkpoint(d):
            job = next((j for j in _jobs.values()
                        if j.id == d.name or j.opts.get("resume_dir") == d.name), None)
            if job is None:                       # Ordner aus älterer Version ohne Job-Datei
                job = Job.__new__(Job)
                job.id, job.trigger, job.current = d.name, "", "WinPE-Durchlauf"
                job.opts = builder.load_checkpoint(d).get("opts", {})
                job.started = d.stat().st_mtime
                job.output = None
                job._logfile = settings.STATE / f"job-{job.id}.log"
                try:
                    job.lines = job._logfile.read_text(encoding="utf-8").splitlines()[-4000:]
                except OSError:
                    job.lines = []
                job.status = "abgebrochen"
                job.error = "Container wurde während des Builds neu gestartet"
                job.finished = time.time()
                _jobs[job.id] = job
            job.resumable = d.name
            job.save()
        elif not os.environ.get("KEEP_WORK"):
            shutil.rmtree(d, ignore_errors=True)


def resume(job_id: str) -> "Job":
    job = _jobs.get(job_id)
    if not job or not job.resumable:
        raise RuntimeError("Dieser Build ist nicht fortsetzbar")
    cp = builder.load_checkpoint(settings.WORK / job.resumable)
    if not cp:
        raise RuntimeError("Zwischenstand nicht mehr vorhanden")
    opts = dict(cp.get("opts") or job.opts)
    opts["resume_dir"] = job.resumable
    job.resumable = None
    job.save()
    return start(opts, trigger=f"fortgesetzt ({job_id})")


def busy() -> bool:
    return any(j.status in ("wartet", "läuft") for j in _jobs.values())


def start(opts: dict, trigger: str = "manuell") -> Job:
    if busy():
        raise RuntimeError("Es läuft bereits ein Build")
    from . import testvm
    if testvm.running():
        raise RuntimeError("Die Test-VM läuft noch – bitte erst herunterfahren")
    job = Job(opts, trigger)
    _jobs[job.id] = job
    LAST_OPTS.write_text(json.dumps(opts, indent=2), encoding="utf-8")
    threading.Thread(target=_run, args=(job,), daemon=True).start()
    return job


def get(job_id: str) -> Job | None:
    return _jobs.get(job_id)


def all_jobs() -> list[Job]:
    return sorted(_jobs.values(), key=lambda j: j.started, reverse=True)


# --------------------------------------------------------------- Zeitplan

def _last_fingerprint() -> str | None:
    metas = sorted(settings.OUT.glob("clawlite-*.json"), key=lambda p: p.stat().st_mtime)
    if not metas:
        return None
    try:
        return json.loads(metas[-1].read_text(encoding="utf-8")).get("fingerprint")
    except json.JSONDecodeError:
        return None


def scheduler():
    if settings.AUTO_CHECK_HOURS <= 0:
        return
    interval = settings.AUTO_CHECK_HOURS * 3600
    while True:
        time.sleep(interval)
        try:
            cfg = sources.load_config()
            resolved = sources.resolve_all(only_enabled=True)
            fp = sources.fingerprint(resolved, cfg)
            if settings.AUTO_BUILD and fp != _last_fingerprint() and LAST_OPTS.exists() and not busy():
                opts = json.loads(LAST_OPTS.read_text(encoding="utf-8"))
                start(opts, trigger="automatisch (neue Versionen)")
        except Exception:  # noqa: BLE001
            traceback.print_exc()
