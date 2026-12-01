"""What this PC knows about an instrument's USB connection: not plugged in, no driver, another program's driver.

A vendor library that cannot open a USB instrument usually just lists nothing, so "not found" hides which of these it
is. A package says what it needs in `usb.json`:

    {"vendor_ids": ["24aa"], "windows_drivers": ["libusb0"], "library": "libusb0",
     "fix": "Install ENLIGHTEN, which brings the driver."}

`windows_drivers` are the Windows driver services its library can use; `library` is a DLL that has to load. Packages
without usb.json still hear about any USB device Windows has no driver for (a USB-serial adapter, for example).
Nothing here installs a driver: that needs an administrator, and replacing one can stop the vendor's own program.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

NO_DRIVER = (1, 28)             # Windows: not configured, drivers not installed


def spec(folder: Path) -> dict | None:
    try:
        d = json.loads((Path(folder) / "usb.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def spec_problems(folder: Path) -> list[str]:
    """What `mhp validate` says about a usb.json."""
    if not (Path(folder) / "usb.json").is_file():
        return []
    s = spec(folder)
    if s is None:
        return ["usb.json: not a JSON object"]
    out = []
    ids = s.get("vendor_ids")
    if not (isinstance(ids, list) and ids and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{4}", v) for v in ids)):
        out.append('usb.json: vendor_ids must be a list of four-digit lower-case hex ids, such as ["24aa"]')
    d = s.get("windows_drivers", [])
    if not (isinstance(d, list) and all(isinstance(x, str) for x in d)):
        out.append("usb.json: windows_drivers must be a list of driver service names")
    if not (isinstance(s.get("fix"), str) and s["fix"].strip()):
        out.append("usb.json: fix must say what the person at the PC does")
    return out


def windows_devices() -> list[dict] | None:
    """Every USB device Windows sees: id, name, driver service, error code. None when it cannot be asked."""
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; @(Get-CimInstance Win32_PnPEntity | "
          "Where-Object { $_.DeviceID -like 'USB\\VID_*' } | "
          "Select-Object DeviceID,Name,Service,ConfigManagerErrorCode) | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=30)
        if r.returncode != 0:
            return None
        rows = json.loads(r.stdout.decode("utf-8", "replace").strip() or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return [{"id": str(x.get("DeviceID") or ""), "name": x.get("Name") or "unnamed device",
             "service": x.get("Service") or "", "error": x.get("ConfigManagerErrorCode") or 0}
            for x in (rows if isinstance(rows, list) else [rows]) if isinstance(x, dict)]


def linux_devices(root: Path = Path("/sys/bus/usb/devices")) -> list[dict]:
    out = []
    for d in root.glob("*"):
        try:
            vid = (d / "idVendor").read_text().strip().lower()
            node = Path(f"/dev/bus/usb/{int((d / 'busnum').read_text()):03d}/{int((d / 'devnum').read_text()):03d}")
        except (OSError, ValueError):
            continue
        out.append({"vid": vid, "open": os.access(node, os.R_OK | os.W_OK)})
    return out


def _loads(library: str) -> bool:
    import ctypes
    try:
        ctypes.CDLL(library)
        return True
    except OSError:
        return False


def diagnose(folder: Path, *, platform: str | None = None, devices: list[dict] | None = None, loads=_loads) -> list[str]:
    """Lines for the person at the PC; [] when nothing is wrong, or nothing can be told."""
    platform, s = platform or sys.platform, spec(folder)
    if platform == "win32":
        devices = windows_devices() if devices is None else devices
        if devices is None:
            return []
        if s is None:
            return [f"Windows has no driver for a USB device: {d['name']} ({_ids(d['id'])}). If that is this instrument or "
                    "its cable, install the driver its maker supplies." for d in devices if d["error"] in NO_DRIVER]
        out, mine = [], [d for d in devices if _vid(d["id"]) in s["vendor_ids"]]
        # a composite device has a parent entry (usbccgp) and one per function: the functions carry the driver
        mine = [d for d in mine if d["service"].lower() != "usbccgp"] or mine
        ok = {x.lower() for x in s.get("windows_drivers", [])}
        if not mine:
            return [f"Windows sees no USB device from this maker (vendor id {', '.join(s['vendor_ids'])}). Check the cable "
                    "and that the instrument is switched on."]
        if not any(d["service"].lower() in ok and not d["error"] for d in mine) if ok else all(d["error"] for d in mine):
            for d in mine:
                if d["error"] in NO_DRIVER or not d["service"]:
                    out.append(f"Windows sees {d['name']} ({_ids(d['id'])}) but has no driver for it.")
                elif d["error"]:
                    out.append(f"Windows reports a problem with {d['name']} ({_ids(d['id'])}): code {d['error']} in Device Manager.")
                else:
                    out.append(f"{d['name']} ({_ids(d['id'])}) uses the {d['service']} driver; this package needs "
                               f"{' or '.join(s['windows_drivers'])}.")
        lib = s.get("library")
        if lib and not loads(lib):
            out.append(f"{lib}.dll, which the vendor library uses, is missing or does not match this Python "
                       f"({'64' if sys.maxsize > 2**32 else '32'}-bit).")
        return out + [s["fix"]] if out else []
    if platform.startswith("linux") and s:
        mine = [d for d in (linux_devices() if devices is None else devices) if d["vid"] in s["vendor_ids"]]
        if not mine:
            return [f"no USB device from this maker is plugged in (vendor id {', '.join(s['vendor_ids'])})."]
        if not any(d["open"] for d in mine):
            return ["this user may not open the USB device. Add a udev rule, then unplug it and plug it in again:  "
                    + "  ".join(f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{v}", MODE="0660", TAG+="uaccess"' for v in s["vendor_ids"])]
    return []


def _vid(device_id: str) -> str:
    m = re.search(r"VID_([0-9A-Fa-f]{4})", device_id)
    return m.group(1).lower() if m else ""


def _ids(device_id: str) -> str:
    m = re.search(r"VID_[0-9A-Fa-f]{4}&PID_[0-9A-Fa-f]{4}", device_id)
    return m.group(0) if m else device_id
