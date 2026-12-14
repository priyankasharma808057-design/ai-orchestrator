import json

import pytest

from core import fsio
from workspace import sandbox as sb
from workspace.sandbox import Quarantine, SandboxError


class Clock:
    def __init__(self, t=1_700_000_000):
        self.t = t

    def __call__(self):
        return self.t


def test_put_and_restore_round_trip(paths, project):
    clock = Clock()
    q = Quarantine(paths.quarantine, clock=clock)
    manifest = q.put([project / "README.md", project / "src"], sandbox_root=project, reason="test")

    entry = paths.quarantine / manifest["id"]
    assert manifest["id"] == str(clock.t)
    assert not (project / "README.md").exists() and not (project / "src").exists()
    saved = json.loads((entry / "manifest.json").read_text())
    assert saved["expires_at"] == clock.t + 7 * 24 * 3600
    readme, src = saved["items"]
    assert readme["stored_path"] == "README.md" and readme["type"] == "file" and len(readme["sha256"]) == 64
    assert src["type"] == "dir" and src["file_count"] == 1 and all(i["moved"] for i in saved["items"])
    assert (entry / "files" / "src" / "main.py").read_text() == "print('hi')\n"

    results = q.restore(manifest["id"])
    assert {r["integrity"] for r in results} == {"ok", "unchecked"}
    assert (project / "README.md").read_text() == "# demo\n"
    assert (project / "src" / "main.py").exists()
    assert not entry.exists() and q.list() == []


def test_restore_never_overwrites(paths, project):
    q = Quarantine(paths.quarantine, clock=Clock())
    m = q.put([project / "README.md"], sandbox_root=project, reason="t")
    (project / "README.md").write_text("new version")
    [result] = q.restore(m["id"])
    assert (project / "README.md").read_text() == "new version"
    assert result["restored_to"].endswith("README.restored-1700000000.md")


def test_same_second_entries_get_unique_ids(paths, project):
    q = Quarantine(paths.quarantine, clock=Clock())
    a = q.put([project / "README.md"], sandbox_root=project, reason="t")
    b = q.put([project / "src"], sandbox_root=project, reason="t")
    assert a["id"] == "1700000000" and b["id"] == "1700000000_1"


def test_partial_restore_keeps_entry(paths, project):
    q = Quarantine(paths.quarantine, clock=Clock())
    m = q.put([project / "README.md", project / "src"], sandbox_root=project, reason="t")
    q.restore(m["id"], indexes=[0])
    [left] = q.list()
    assert [i["restored"] for i in left["items"]] == [True, False]


def test_purge_after_seven_days(paths, project):
    clock = Clock()
    q = Quarantine(paths.quarantine, clock=clock)
    m = q.put([project / "README.md"], sandbox_root=project, reason="t")
    clock.t += 7 * 24 * 3600 - 1
    assert q.purge_expired() == []
    clock.t += 1
    assert q.purge_expired() == [m["id"]]
    assert not (paths.quarantine / m["id"]).exists()


def test_failed_move_rolls_back(paths, project, monkeypatch):
    real_move = fsio.move_with_retry
    calls = {"n": 0}

    def flaky(src, dst, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PermissionError(13, "locked", str(src))
        return real_move(src, dst, **kw)

    monkeypatch.setattr(sb, "move_with_retry", flaky)
    q = Quarantine(paths.quarantine, clock=Clock())
    with pytest.raises(SandboxError):
        q.put([project / "README.md", project / "src"], sandbox_root=project, reason="t")
    assert (project / "README.md").exists() and (project / "src" / "main.py").exists()
    assert q.list() == []


@pytest.mark.parametrize("bad", ["../../etc", "..", "abc", "1700000000/../x"])
def test_entry_ids_cannot_traverse(paths, bad):
    with pytest.raises(SandboxError):
        Quarantine(paths.quarantine).restore(bad)
