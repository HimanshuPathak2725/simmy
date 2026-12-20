"""~/.openskydive holds the brain's control socket, so it must stay private (0700)."""

import os
import sys

import pytest

import openskydive.server as server
from openskydive.server import socket_path
from openskydive.tasks import TaskStore


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits and groups only")


def mode(path):
    return path.stat().st_mode & 0o777


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_task_store_creates_a_private_data_dir(home):
    TaskStore(home / ".openskydive" / "tasks.sqlite").close()
    assert mode(home / ".openskydive") == 0o700


def test_cli_then_brain_works_on_a_fresh_home(home):
    TaskStore(home / ".openskydive" / "tasks.sqlite").close()
    assert socket_path(8765) == home / ".openskydive" / "control-8765.sock"


def test_brain_tightens_a_dir_others_could_only_read(home):
    (home / ".openskydive").mkdir(mode=0o755)
    (home / ".openskydive").chmod(0o755)
    socket_path(8765)
    assert mode(home / ".openskydive") == 0o700


@pytest.mark.parametrize("unsafe", [0o775, 0o777, 0o757])
def test_brain_still_refuses_a_dir_others_could_write(home, unsafe, monkeypatch):
    monkeypatch.setattr(server, "is_private_group", lambda gid: False)  # a group other people are in
    (home / ".openskydive").mkdir()
    (home / ".openskydive").chmod(unsafe)
    with pytest.raises(PermissionError):
        socket_path(8765)
    assert mode(home / ".openskydive") == unsafe


@posix_only
def test_brain_starts_after_a_command_made_the_dir_under_umask_002(home, monkeypatch):
    """Debian, Ubuntu and Fedora log users in with umask 002 and a group only they are in.
    `speech-model install` then makes ~/.openskydive 0775 as a parent of the models
    folder: group-writable, but by nobody else, so the brain tightens it and starts."""
    monkeypatch.setattr(server, "is_private_group", lambda gid: True)
    old = os.umask(0o002)
    try:
        (home / ".openskydive" / "models" / "whisper-small").mkdir(parents=True)
    finally:
        os.umask(old)
    assert mode(home / ".openskydive") == 0o775
    assert socket_path(8765) == home / ".openskydive" / "control-8765.sock"
    assert mode(home / ".openskydive") == 0o700


@posix_only
def test_brain_refuses_a_world_writable_dir_whatever_its_group(home, monkeypatch):
    monkeypatch.setattr(server, "is_private_group", lambda gid: True)
    (home / ".openskydive").mkdir()
    (home / ".openskydive").chmod(0o777)
    with pytest.raises(PermissionError):
        socket_path(8765)
    assert mode(home / ".openskydive") == 0o777
