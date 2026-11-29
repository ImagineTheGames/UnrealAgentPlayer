"""Device screenshots with provenance: Quest over adb, Steam Frame over ssh.

A report PASS needs a screenshot whose origin uap itself verified. For a headset build there is
no editor, so the origin is the device: uap runs the capture itself, checks the device answers
as the serial/host the caller named, and stamps `source` (kind=device, platform, id, foreground
app, time). A hand-typed source is never accepted: the only way to get a device stamp is to
let uap capture.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any

PNG_SIG = b"\x89PNG\r\n\x1a\n"
# Frame is SteamOS (gamescope, wayland). grim captures a wayland output; override with
# $UAP_FRAME_SHOT_CMD (a command that writes a PNG to stdout) when the box needs something else.
DEFAULT_FRAME_CMD = "grim -t png -"
_SPEC_RE = re.compile(r"^device:(quest|frame):(\S+)$")


class DeviceError(RuntimeError):
    pass


def parse_source(spec: str) -> tuple[str, str]:
    """`device:quest:<serial>` / `device:frame:<host>` -> (platform, id). Anything else raises."""
    m = _SPEC_RE.match((spec or "").strip())
    if not m:
        raise DeviceError(f"--source must look like device:quest:<serial> or device:frame:<host>, "
                          f"got {spec!r}")
    return m.group(1), m.group(2)


def _run(cmd: list[str], timeout: float = 30.0) -> bytes:
    exe = shutil.which(cmd[0])
    if not exe:
        raise DeviceError(f"`{cmd[0]}` not found on PATH")
    try:
        p = subprocess.run([exe] + cmd[1:], capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeviceError(f"`{' '.join(cmd[:4])}...` timed out after {timeout:.0f}s") from exc
    if p.returncode != 0:
        err = (p.stderr or b"").decode("utf-8", "replace").strip()[:300]
        raise DeviceError(f"`{' '.join(cmd[:5])}` exited {p.returncode}: {err}")
    return p.stdout


def parse_foreground(dumpsys_text: str) -> dict[str, str | None]:
    """Resumed activity from `dumpsys activity activities`: package + activity, or Nones."""
    for line in (dumpsys_text or "").splitlines():
        if "ResumedActivity" in line or "topResumedActivity" in line:
            m = re.search(r"([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", line)
            if m:
                return {"package": m.group(1), "activity": m.group(2)}
    return {"package": None, "activity": None}


def capture_quest(serial: str) -> tuple[bytes, dict[str, Any]]:
    """Screencap a Quest over adb. Verifies the device answers as `serial` first."""
    if not serial:
        raise DeviceError("--quest needs the adb serial")
    state = _run(["adb", "-s", serial, "get-state"], 15).decode().strip()
    if state != "device":
        raise DeviceError(f"adb device {serial!r} state is {state!r}, not 'device'")
    got = _run(["adb", "-s", serial, "get-serialno"], 15).decode().strip()
    if got != serial:
        raise DeviceError(f"asked for adb serial {serial!r} but the device answered {got!r}")
    png = _run(["adb", "-s", serial, "exec-out", "screencap", "-p"], 40)
    if not png.startswith(PNG_SIG):
        raise DeviceError("adb screencap did not return a PNG (screen off or secure window?)")
    fg: dict[str, str | None] = {"package": None, "activity": None}
    try:
        fg = parse_foreground(_run(["adb", "-s", serial, "shell", "dumpsys", "activity",
                                    "activities"], 30).decode("utf-8", "replace"))
    except DeviceError:
        pass
    return png, {"kind": "device", "platform": "quest", "id": serial, "verified": True,
                 "foreground_package": fg["package"], "foreground_activity": fg["activity"],
                 "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")}


def capture_frame(host: str) -> tuple[bytes, dict[str, Any]]:
    """Screenshot the Steam Frame over ssh (BatchMode: never prompts, never touches the box)."""
    if not host:
        raise DeviceError("--frame needs the ssh host")
    cmd = os.environ.get("UAP_FRAME_SHOT_CMD") or DEFAULT_FRAME_CMD
    base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]
    png = _run(base + [cmd], 45)
    if not png.startswith(PNG_SIG):
        raise DeviceError(f"`{cmd}` on {host} did not return a PNG (set $UAP_FRAME_SHOT_CMD)")
    name = _run(base + ["hostname"], 20).decode().strip()
    return png, {"kind": "device", "platform": "frame", "id": host, "verified": True,
                 "device_hostname": name, "foreground_package": None, "foreground_activity": None,
                 "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")}


def capture(platform: str, ident: str) -> tuple[bytes, dict[str, Any]]:
    return capture_quest(ident) if platform == "quest" else capture_frame(ident)


def provenance(stamp: dict[str, Any]) -> str:
    return f"device:{stamp['platform']}:{stamp['id']}"


def describe(src: dict[str, Any]) -> str:
    parts = [f"device {src.get('platform')}", str(src.get("id"))]
    if src.get("foreground_package"):
        parts.append(f"foreground {src['foreground_package']}/{src.get('foreground_activity')}")
    if src.get("captured_at"):
        parts.append(str(src["captured_at"]).replace("T", " "))
    return " | ".join(parts)
