"""Build-Jobs im Hintergrund (immer nur einer gleichzeitig) + Zeitplan."""
from __future__ import annotations

import json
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

    def to_dict(self, since: int = 0) -> dict:
        return {
            "id": self.id, "status": self.status, "step": self.current,
            "trigger": self.trigger, "started": self.started, "finished": self.finished,
            "output": self.output, "error": self.error,
            "profile": self.opts.get("profile"), "iso": self.opts.get("iso"),
            "lines": self.lines[since:], "total": len(self.lines),
        }


def _run(job: Job):
    with _lock:
        job.status = "läuft"
        try:
            out = builder.build(job, job.opts)
            job.output = out.name
            job.status = "fertig"
        except Exception as e:  # noqa: BLE001
            job.error = str(e)
            job.status = "fehler"
            job.log("✗ " + str(e))
            job.log(traceback.format_exc())
        finally:
            job.finished = time.time()


def busy() -> bool:
    return any(j.status in ("wartet", "läuft") for j in _jobs.values())


def start(opts: dict, trigger: str = "manuell") -> Job:
    if busy():
        raise RuntimeError("Es läuft bereits ein Build")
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
