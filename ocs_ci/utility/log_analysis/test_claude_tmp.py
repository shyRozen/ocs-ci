"""Tests for the Claude Code temp directory and the no-tools fallback call."""

import json
import os
import time
from unittest import mock

from ocs_ci.utility.log_analysis import locations
from ocs_ci.utility.log_analysis.ai.claude_code_backend import ClaudeCodeBackend
from ocs_ci.utility.log_analysis.integrations import scanner

NOW = time.time()
HOUR = 3600


def _file(root, rel, size, age_hours):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)
    mtime = NOW - age_hours * HOUR
    os.utime(path, (mtime, mtime))
    return path


def test_claude_tmp_dir_is_under_the_state_root(tmp_path, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_STATE_ROOT", str(tmp_path))
    assert locations.claude_tmp_dir() == str(tmp_path / "claude_tmp")


def test_cleanup_removes_old_files_and_empty_dirs_only(tmp_path):
    root = str(tmp_path)
    old = _file(root, "claude-1000/p/old/tasks/out", 10, age_hours=30)
    recent = _file(root, "claude-1000/p/new/tasks/out", 10, age_hours=2)
    young = _file(root, "claude-1000/p/live/out", 10, age_hours=0.1)

    removed = scanner.cleanup_claude_tmp(root, now=NOW)

    assert removed == 1
    assert not os.path.exists(old)
    # the directory is still young after the file was removed: removed on a later run
    later = scanner.cleanup_claude_tmp(root, now=NOW + 2 * HOUR)
    assert later == 0
    assert not os.path.exists(os.path.dirname(os.path.dirname(old)))
    assert os.path.exists(recent) and os.path.exists(young)
    assert os.path.isdir(root)


def test_cleanup_over_the_size_cap_removes_oldest_first(tmp_path):
    root = str(tmp_path)
    a = _file(root, "a", 100, age_hours=5)
    b = _file(root, "b", 100, age_hours=4)
    c = _file(root, "c", 100, age_hours=3)
    young = _file(root, "d", 100, age_hours=0.1)

    removed = scanner.cleanup_claude_tmp(root, max_bytes=250, now=NOW)

    assert removed == 2
    assert not os.path.exists(a) and not os.path.exists(b)
    assert os.path.exists(c) and os.path.exists(young)


def test_cleanup_never_removes_young_files_even_over_the_cap(tmp_path):
    root = str(tmp_path)
    young = _file(root, "a", 1000, age_hours=0.1)

    assert scanner.cleanup_claude_tmp(root, max_bytes=1, now=NOW) == 0
    assert os.path.exists(young)


def test_cleanup_of_a_missing_directory_is_a_noop(tmp_path):
    assert scanner.cleanup_claude_tmp(str(tmp_path / "missing"), now=NOW) == 0


def test_fallback_call_has_no_tools():
    backend = ClaudeCodeBackend()
    proc = mock.Mock(
        returncode=0,
        stdout=json.dumps({"structured_output": {"category": "x"}, "usage": {}}),
    )

    with mock.patch(
        "ocs_ci.utility.log_analysis.ai.claude_code_backend.subprocess.run",
        return_value=proc,
    ) as run:
        backend._call_claude("prompt", "{}", context="t")

    cmd = run.call_args[0][0]
    assert cmd[cmd.index("--tools") + 1] == ""
