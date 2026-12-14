import tempfile

import pytest

from core import config
from core.config import AlreadyRunning, InstanceLock, Paths


def test_explicit_dirs_win(tmp_path):
    assert config.resolve_app_dir({"SUTRA_APP_DIR": str(tmp_path)}) == tmp_path.resolve()
    assert config.resolve_data_dir({"SUTRA_DATA_DIR": str(tmp_path)}) == tmp_path.resolve()


def test_data_dir_defaults_to_localappdata():
    env = {"LOCALAPPDATA": "C:\\Users\\rishi\\AppData\\Local"}
    assert config.resolve_data_dir(env, platform="win32") == config.Path(env["LOCALAPPDATA"]) / "Sutra"
    assert config.resolve_data_dir({"XDG_DATA_HOME": "/xdg"}, platform="linux") == config.Path("/xdg/Sutra")


def test_data_layout(tmp_path):
    paths = Paths(tmp_path / "Sutra")
    paths.ensure()
    assert paths.db.name == "sutra.db" and paths.db.parent == paths.root
    for name in ("models", "quarantine", "macros", "bin", "worktrees", "logs"):
        assert (paths.root / name).is_dir()


def test_compiled_engine_in_bin_uses_parent(tmp_path, monkeypatch):
    exe = tmp_path / "Portable" / "bin" / "engine.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(config.sys, "argv", [str(exe)])
    assert config.resolve_app_dir({}, compiled=True) == (tmp_path / "Portable").resolve()


def test_source_checkout_uses_repo_root():
    root = config.resolve_app_dir({}, compiled=False)
    assert (root / "engine" / "main.py").is_file()


def test_clean_location_has_no_warnings(tmp_path):
    report = config.startup_report(Paths(tmp_path), env={})
    assert report["writable"] and not report["fatal"] and report["warnings"] == []


def test_long_path_warning(tmp_path):
    deep = tmp_path / ("x" * 90)
    report = config.startup_report(Paths(deep), env={})
    assert [w["code"] for w in report["warnings"]] == ["path_too_long"]


def test_program_files_warning(tmp_path):
    fake = Paths(tmp_path)
    env = {"ProgramFiles": str(tmp_path.parent).replace("/", "\\").upper()}
    report = config.startup_report(fake, env=env)
    assert "restricted_location" in [w["code"] for w in report["warnings"]]


def test_unwritable_root_is_fatal(tmp_path, monkeypatch):
    def deny(*_a, **_k):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", deny)
    report = config.startup_report(Paths(tmp_path), env={})
    assert report["fatal"] and not report["writable"] and "Access is denied" in report["error"]


def test_instance_lock_is_exclusive(tmp_path):
    first = InstanceLock(tmp_path / "engine.lock").acquire()
    with pytest.raises(AlreadyRunning):
        InstanceLock(tmp_path / "engine.lock").acquire()
    first.release()
    InstanceLock(tmp_path / "engine.lock").acquire().release()
