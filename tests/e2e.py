"""End-to-End-Test des Builds (ohne Treiber-Quellen) – für GitHub Actions mit KVM."""
import os
import shutil
import sys
import threading
import time

os.environ.setdefault("DATA_DIR", "/data")
from app import settings  # noqa: E402

settings.init()
settings.SOURCES_FILE.write_text("sources: []\nwinget_packages: []\n")
from app import builder, jobs  # noqa: E402


class Job(jobs.Job):
    def log(self, msg):
        print(time.strftime("%H:%M:%S ") + msg, flush=True)


def shots():
    """Bildschirmfotos der VM fortlaufend sichern."""
    d = settings.DATA / "shots"
    d.mkdir(exist_ok=True)
    last, n = 0.0, 0
    while True:
        p = settings.STATE / "vm-screen.png"
        if p.exists() and p.stat().st_mtime != last:
            last = p.stat().st_mtime
            n += 1
            shutil.copy(p, d / f"{n:03d}.png")
        time.sleep(2)


threading.Thread(target=shots, daemon=True).start()
iso = sys.argv[1]
opts = {"iso": iso, "profile": "safe", "integrate_updates": False,
        "convert_edition": os.environ.get("E2E_EDITION", "IoTEnterpriseS"), "compression": "wim"}
job = Job(opts)
out = builder.build(job, opts)
print("ISO:", out, out.stat().st_size)
