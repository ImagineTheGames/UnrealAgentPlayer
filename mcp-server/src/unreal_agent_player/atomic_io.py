"""Atomic text-file replacement shared by the lease state and the report session.

`Path.write_text` truncates the target and then writes, so a reader (or a second writer) can see
an empty, half-written or tail-junk file. Writing a sibling temp file and `os.replace`-ing it is
atomic on Windows and POSIX: readers see the previous content or the new, never a partial one.
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

# Windows sharing violations on the target are transient (another process has it open for a few
# milliseconds). Ride them out for up to ~2s before calling it an error.
SHARING_RETRIES = 100
SHARING_RETRY_SLEEP = 0.02


def atomic_write_text(path, text: str, encoding: str = "utf-8") -> None:
    p = Path(path)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding=encoding)
        for attempt in range(SHARING_RETRIES):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                # WinError 5: a reader has the target open without FILE_SHARE_DELETE. Retry
                # briefly; only a reader that never lets go surfaces as an error.
                if attempt == SHARING_RETRIES - 1:
                    raise
                time.sleep(SHARING_RETRY_SLEEP)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass                     # already renamed into place, or never created
