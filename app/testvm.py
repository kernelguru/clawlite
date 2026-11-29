"""Test-VM: fertige ISO in QEMU installieren (UEFI + Secure Boot + TPM 2.0), Anzeige per noVNC."""
from __future__ import annotations

import os
import pathlib
import shutil
import socket
import subprocess
import threading
import time

from . import servicing, settings

VM_DIR = settings.DATA / "testvm"
OVMF_CODE = ["/usr/share/OVMF/OVMF_CODE_4M.secboot.fd", "/usr/share/OVMF/OVMF_CODE_4M.ms.fd"]
OVMF_VARS = ["/usr/share/OVMF/OVMF_VARS_4M.ms.fd"]

_state: dict = {"proc": None, "tpm": None, "iso": None, "started": None, "error": None}
_lock = threading.Lock()


def _first(paths):
    return next((p for p in paths if os.path.exists(p)), None)


def tools_missing() -> list[str]:
    miss = [t for t in ("qemu-system-x86_64", "qemu-img", "swtpm") if not shutil.which(t)]
    if not _first(OVMF_CODE) or not _first(OVMF_VARS):
        miss.append("ovmf")
    return miss


def _dir(iso_name: str) -> pathlib.Path:
    return VM_DIR / pathlib.Path(iso_name).stem


def running() -> bool:
    p = _state["proc"]
    return p is not None and p.poll() is None


def status() -> dict:
    disks = []
    if VM_DIR.exists():
        for d in sorted(VM_DIR.iterdir()):
            disk = d / "disk.qcow2"
            if disk.exists():
                disks.append({"iso": d.name + ".iso", "size": disk.stat().st_size,
                              "mtime": disk.stat().st_mtime})
    return {"running": running(), "iso": _state["iso"], "started": _state["started"],
            "error": _state["error"], "disks": disks, "missing": tools_missing(),
            "kvm": servicing.kvm_available()}


def start(iso_name: str, memory_mb: int = 4096) -> None:
    from . import jobs
    with _lock:
        if running():
            raise RuntimeError("Es läuft bereits eine Test-VM")
        if jobs.busy():
            raise RuntimeError("Es läuft gerade ein Build – Test-VM erst danach")
        miss = tools_missing()
        if miss:
            raise RuntimeError("Für die Test-VM fehlt: " + ", ".join(miss))
        iso = settings.OUT / pathlib.Path(iso_name).name
        if not iso.is_file():
            raise RuntimeError("ISO nicht gefunden")
        d = _dir(iso.name)
        d.mkdir(parents=True, exist_ok=True)
        disk, vars_fd, tpm_dir = d / "disk.qcow2", d / "OVMF_VARS.fd", d / "tpm"
        if not disk.exists():
            subprocess.run(["qemu-img", "create", "-f", "qcow2", str(disk), "64G"],
                           check=True, capture_output=True)
        if not vars_fd.exists():
            shutil.copy(_first(OVMF_VARS), vars_fd)
        tpm_dir.mkdir(exist_ok=True)
        sock = d / "tpm.sock"
        sock.unlink(missing_ok=True)
        tpm = subprocess.Popen(["swtpm", "socket", "--tpm2", "--tpmstate", f"dir={tpm_dir}",
                                "--ctrl", f"type=unixio,path={sock}"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                               start_new_session=True)
        for _ in range(50):
            if sock.exists():
                break
            time.sleep(0.1)
        kvm = servicing.kvm_available()
        mon = d / "mon.sock"
        mon.unlink(missing_ok=True)
        cmd = [
            "qemu-system-x86_64",
            "-machine", f"q35,smm=on,accel={'kvm' if kvm else 'tcg'}",
            "-global", "driver=cfi.pflash01,property=secure,value=on",
            "-cpu", os.environ.get("VM_CPU") or
                    ("host,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_time" if kvm else "max"),
            "-smp", str(max(2, min(4, os.cpu_count() or 2))), "-m", str(memory_mb),
            "-rtc", "base=localtime",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={_first(OVMF_CODE)}",
            "-drive", f"if=pflash,format=raw,unit=1,file={vars_fd}",
            "-chardev", f"socket,id=chrtpm,path={sock}",
            "-tpmdev", "emulator,id=tpm0,chardev=chrtpm", "-device", "tpm-tis,tpmdev=tpm0",
            # Platte vor ISO: leer → Firmware fällt auf die ISO zurück; nach der Installation
            # bootet die Platte (die ISO startet ohne „Press any key“ sonst immer wieder Setup)
            "-drive", f"file={disk},if=none,id=d0,format=qcow2,cache=unsafe",
            "-device", "ide-hd,drive=d0,bus=ide.0,bootindex=0",
            "-drive", f"file={iso},if=none,id=cd0,media=cdrom,readonly=on",
            "-device", "ide-cd,drive=cd0,bus=ide.1,bootindex=1",
            "-netdev", "user,id=n0", "-device", "e1000e,netdev=n0",
            "-device", "qemu-xhci", "-device", "usb-tablet",
            "-vga", "std", "-display", "none",
            "-vnc", f"127.0.0.1:{servicing.VNC_DISPLAY}",
            "-monitor", f"unix:{mon},server,nowait", "-serial", "none",
        ]
        log = open(d / "qemu.log", "wb")
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        _state.update(proc=proc, tpm=tpm, iso=iso.name, started=time.time(), error=None)
        (settings.STATE / "vm-screen.png").unlink(missing_ok=True)
        threading.Thread(target=_watch, args=(proc, tpm, mon, d, log), daemon=True).start()


def _watch(proc, tpm, mon, d, log):
    while proc.poll() is None:
        servicing.screenshot(mon, d / "screen.ppm")
        time.sleep(5)
    log.close()
    servicing.stop_group(tpm)
    if proc.returncode not in (0, None):
        tail = (d / "qemu.log").read_text(errors="replace")[-400:]
        _state["error"] = f"QEMU beendet (Exit-Code {proc.returncode}): {tail}"
    _state["proc"] = None


def _monitor(cmd: str) -> None:
    d = _dir(_state["iso"] or "")
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(3)
        s.connect(str(d / "mon.sock"))
        s.sendall((cmd + "\n").encode())
        time.sleep(0.5)


def stop(force: bool = False) -> None:
    if not running():
        return
    if force:
        servicing.stop_group(_state["proc"], timeout=5)
    else:
        _monitor("system_powerdown")      # wie Ein/Aus-Taste – Windows fährt sauber herunter


def delete(iso_name: str) -> None:
    if running() and _state["iso"] == pathlib.Path(iso_name).name:
        raise RuntimeError("VM läuft noch")
    shutil.rmtree(_dir(iso_name), ignore_errors=True)
