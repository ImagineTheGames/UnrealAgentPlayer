"""scripts/prepush-check stops when the venv's ruff is not the one CI installs (17tm467jxuk).

A venv left at ruff 0.15.17 passed the local check and failed on GitHub, which installs the pin.

python is a stand-in script that answers `-m ruff --version` and records what else it was asked.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("sh") is None, reason="needs git and sh"
)

FAKE_PYTHON = """#!/bin/sh
if [ "$*" = "-m ruff --version" ]; then echo "ruff $FAKE_RUFF_VERSION"; exit 0; fi
echo "$*" >> "$FAKE_PYTHON_LOG"
"""


@pytest.fixture
def run_check(tmp_path: Path):
    log = tmp_path / "python.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "PYTHONPATH"}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
        FAKE_PYTHON_LOG=log.as_posix(),
    )
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "mcp-server").mkdir()
    script = repo / "scripts" / "prepush-check"
    # LF whatever this checkout's autocrlf did: sh on Linux rejects CRLF.
    script.write_bytes((REPO / "scripts/prepush-check").read_bytes().replace(b"\r\n", b"\n"))
    (repo / ".gitignore").write_text(".venv/\n")
    fake = repo / "mcp-server" / ".venv" / "Scripts" / "python.exe"

    def run(pin: str | None, installed: str) -> tuple[subprocess.CompletedProcess[str], str]:
        dep = f'  "ruff=={pin}",\n' if pin else '  "ruff>=0.5",\n'
        (repo / "mcp-server" / "pyproject.toml").write_text(f"dev = [\n{dep}]\n")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "one"]):
            subprocess.run(["git", *args], cwd=repo, env=env, check=True, timeout=120)
        fake.parent.mkdir(parents=True)
        fake.write_bytes(FAKE_PYTHON.encode())
        fake.chmod(0o755)
        done = subprocess.run(
            ["sh", "scripts/prepush-check"],
            cwd=repo,
            env={**env, "FAKE_RUFF_VERSION": installed},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        return done, log.read_text() if log.exists() else ""

    return run


def test_other_ruff_version_stops_before_lint_and_pytest(run_check):
    done, ran = run_check(pin="0.16.5", installed="0.15.17")
    assert done.returncode != 0, done.stdout
    assert "installed ruff is 0.15.17" in done.stdout
    assert "pins 0.16.5" in done.stdout
    assert ran == ""


def test_pinned_ruff_version_runs_the_checks(run_check):
    done, ran = run_check(pin="0.16.5", installed="0.16.5")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "-m ruff check" in ran
    assert "-m pytest" in ran


def test_unreadable_pin_stops(run_check):
    done, ran = run_check(pin=None, installed="0.16.5")
    assert done.returncode != 0, done.stdout
    assert "no ruff== pin" in done.stdout
    assert ran == ""
