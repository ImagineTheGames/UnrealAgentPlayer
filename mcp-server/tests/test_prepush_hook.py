"""The pre-push hook, run the way git runs it: by a real `git push` from a linked worktree.

git exports GIT_DIR to the hook there. A `git status` run from mcp-server/ then took that folder
for the work tree, a clean checkout read as dirty, and the whole suite ran again (17tm467jb56).

python is a stand-in script that records what the hook asked it to run, in the MAIN checkout's
.venv only -- a linked worktree has none of its own.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

FAKE_PYTHON = """#!/bin/sh
echo "$PYTHONPATH|$GIT_DIR|$*" >> "$FAKE_PYTHON_LOG"
"""


def _env(log: Path) -> dict[str, str]:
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
    return env


@pytest.fixture
def pushed_worktree(tmp_path: Path):
    log = tmp_path / "python.log"
    env = _env(log)

    def git(cwd: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=120
        )
        assert done.returncode == 0, f"git {args}: {done.stdout}{done.stderr}"
        return done.stdout.strip()

    main = tmp_path / "main"
    (main / ".githooks").mkdir(parents=True)
    (main / "mcp-server" / "src").mkdir(parents=True)
    hook = main / ".githooks" / "pre-push"
    # LF whatever this checkout's autocrlf did: sh on Linux rejects CRLF.
    hook.write_bytes((REPO / ".githooks/pre-push").read_bytes().replace(b"\r\n", b"\n"))
    hook.chmod(0o755)
    (main / "mcp-server" / "src" / "keep.py").write_text("x = 1\n")
    (main / "top.txt").write_text("outside mcp-server\n")
    (main / ".gitignore").write_text(".venv/\n")

    git(tmp_path, "init", "-q", "--bare", "remote.git")
    git(main, "init", "-q")
    git(main, "config", "core.hooksPath", ".githooks")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "one")
    git(main, "remote", "add", "origin", (tmp_path / "remote.git").as_posix())

    fake = main / "mcp-server" / ".venv" / "Scripts" / "python.exe"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(FAKE_PYTHON.encode())
    fake.chmod(0o755)

    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", "-b", "work", str(linked))
    gitdir = Path(git(linked, "rev-parse", "--absolute-git-dir"))
    # LF bytes, as scripts/prepush-check writes it; write_text would add a CR on Windows.
    (gitdir / "uap-prepush-ok").write_bytes(f"{git(linked, 'rev-parse', 'HEAD')}\n".encode())

    def push() -> list[list[str]]:
        git(linked, "push", "-q", "origin", "work")
        return [line.split("|", 2) for line in log.read_text().splitlines()]

    return linked, push


def test_passed_record_skips_pytest_in_a_clean_worktree(pushed_worktree):
    _, push = pushed_worktree
    ran = [args for _, _, args in push()]
    assert any(a.startswith("-m ruff") for a in ran), ran
    assert not any(a.startswith("-m pytest") for a in ran), ran


@pytest.mark.parametrize("dirty", ["top.txt", "mcp-server/src/keep.py", "untracked.txt"])
def test_dirty_worktree_still_runs_pytest(pushed_worktree, dirty):
    linked, push = pushed_worktree
    (linked / dirty).write_text("changed\n")
    ran = [args for _, _, args in push()]
    assert any(a.startswith("-m pytest") for a in ran), ran


def test_worktree_without_venv_tests_its_own_package_and_leaks_no_git_dir(pushed_worktree):
    linked, push = pushed_worktree
    for pythonpath, git_dir, _ in push():
        assert Path(pythonpath) == linked / "mcp-server" / "src"
        # A test that runs `git init` in a temp dir must not be aimed at this repository.
        assert git_dir == ""
