"""Find a PACKAGED game client by scanning OS processes (ticket 17tm467d432).

Why this exists: uap finds editors and `-game` clients through Python remote-exec UDP discovery,
and that needs PythonScriptPlugin, which is editor-only. A packaged build (Steam, Development
config) never answers discovery, so `uap instances` showed only the editor and `--instance pid:N`
said INSTANCE_NOT_FOUND even though the client was up and serving Remote Control. The way in is
the RC HTTP port, which is on the process command line. This module reads that command line from
the OS (a read-only process query: no input, no window focus) and returns the port.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

_UAPRCPORT = re.compile(r"-UAPRCPort=(\d+)", re.IGNORECASE)
# The engine-native override: -ini:Engine:[Section]:Key=Value. Honoured by a packaged build, where
# -UAPRCPort is not applied (the plugin applies it under WITH_EDITOR only).
_INI_PORT = re.compile(r"RemoteControlHttpServerPort=(\d+)", re.IGNORECASE)

_PS = ("Get-CimInstance Win32_Process | "
       "Where-Object { $_.CommandLine -match 'UAPRCPort=|RemoteControlHttpServerPort=' } | "
       "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")


def port_from_cmdline(cmdline: str) -> int | None:
    """The RC HTTP port a client was told to bind, or None. -UAPRCPort wins over the ini override."""
    for rx in (_UAPRCPORT, _INI_PORT):
        m = rx.search(cmdline or "")
        if m:
            return int(m.group(1))
    return None


def _query_processes() -> list[dict[str, Any]]:
    """[{pid, name, cmdline}] for processes whose command line names an RC port. [] off Windows."""
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS],
                             capture_output=True, text=True, timeout=20, check=False).stdout.strip()
        data = json.loads(out) if out else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    if isinstance(data, dict):
        data = [data]
    return [{"pid": d.get("ProcessId"), "name": d.get("Name"), "cmdline": d.get("CommandLine") or ""}
            for d in data]


def scan_packaged_clients() -> list[dict[str, Any]]:
    """Game processes that carry an RC port, shaped like list_nodes() rows plus `port`.

    The editor is excluded (it is found by discovery). role is 'packaged'.
    """
    rows = []
    for p in _query_processes():
        name = str(p.get("name") or "").lower()
        port = port_from_cmdline(p["cmdline"])
        if port is None or name.startswith("unrealeditor") or name in ("steam.exe", "powershell.exe"):
            continue
        rows.append({"pid": p["pid"], "role": "packaged", "project": None, "name": p.get("name"),
                     "cmdline": p["cmdline"], "port": port, "discovery": "os-process-scan"})
    return rows


def select_packaged(rows: list[dict[str, Any]], selector: str) -> list[dict[str, Any]]:
    """Rows matching `pid:<n>`, `port:<n>` or an exact -DevAuthToolName= name."""
    sel = (selector or "").strip()
    low = sel.lower()
    if low.startswith("pid:"):
        return [r for r in rows if str(r["pid"]) == low[4:].strip()]
    if low.startswith("port:"):
        return [r for r in rows if str(r["port"]) == low[5:].strip()]
    # A name is the exact -DevAuthToolName=, never a substring [17tm466zeq0].
    from unreal_agent_player import instance_scope
    return [r for r in rows if instance_scope.name_matches(sel, r["cmdline"])]
