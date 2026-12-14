import os

import pytest

from core import fsio


def test_atomic_write_creates_and_replaces(tmp_path):
    target = tmp_path / "a" / "file.txt"
    fsio.atomic_write(target, "one")
    fsio.atomic_write(target, "two")
    assert target.read_text() == "two"
    assert [p.name for p in target.parent.iterdir()] == ["file.txt"]  # no temp files left


def test_atomic_write_preserves_mode(tmp_path):
    target = tmp_path / "secret"
    fsio.atomic_write(target, b"x", mode=0o600)
    fsio.atomic_write(target, b"y")
    assert (os.stat(target).st_mode & 0o777) == 0o600


def _locked(winerror=32):
    err = PermissionError(13, "The process cannot access the file because it is being used by another process")
    err.winerror = winerror
    return err


def test_atomic_write_retries_winerror_32(tmp_path, monkeypatch):
    real_replace = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _locked()
        return real_replace(src, dst)

    monkeypatch.setattr(fsio.os, "replace", flaky)
    sleeps = []
    fsio.atomic_write(tmp_path / "f.txt", "data", sleep=sleeps.append)
    assert (tmp_path / "f.txt").read_text() == "data"
    assert calls["n"] == 3
    assert sleeps == [0.05, 0.1]  # exponential backoff


def test_atomic_write_gives_up_and_cleans_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(fsio.os, "replace", lambda s, d: (_ for _ in ()).throw(_locked()))
    with pytest.raises(PermissionError):
        fsio.atomic_write(tmp_path / "f.txt", "data", sleep=lambda _s: None)
    assert list(tmp_path.iterdir()) == []


def test_non_lock_errors_are_not_retried():
    calls = []

    def boom():
        calls.append(1)
        raise FileNotFoundError(2, "missing")

    with pytest.raises(FileNotFoundError):
        fsio.retry_on_lock(boom, sleep=lambda _s: None)
    assert len(calls) == 1


def test_winerror_classification():
    assert fsio.is_lock_error(_locked(32))
    assert fsio.is_lock_error(_locked(5))
    not_lock = OSError(2, "x")
    not_lock.winerror = 2
    assert not fsio.is_lock_error(not_lock)
