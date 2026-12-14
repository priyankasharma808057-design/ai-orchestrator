import asyncio
import os

import pytest

from tests.conftest import auto_broker
from core.tiers import Tier
from workspace.sandbox import PermissionDenied, Quarantine, Sandbox, SandboxError


def make(paths, project, *, answer=True, ask=True, approvals="auto", seen=None):
    audit: list[dict] = []

    async def sink(entry):
        audit.append(entry)

    broker = auto_broker(answer, seen) if approvals == "auto" else approvals
    box = Sandbox(project, quarantine=Quarantine(paths.quarantine), approvals=broker,
                  ask_before_delete=lambda: ask, audit=sink, protected=[paths.data], project_id="p1")
    return box, audit


posix_shell = pytest.mark.skipif(os.name == "nt", reason="uses POSIX shell syntax")


def run(coro):
    return asyncio.run(coro)


def test_green_read_runs_without_logging(paths, project):
    box, audit = make(paths, project, approvals=None)
    res = run(box.read_text("src/main.py"))
    assert res["tier"] == "green" and res["content"] == "print('hi')\n"
    assert audit == []


def test_yellow_write_is_atomic_and_logged(paths, project):
    box, audit = make(paths, project, approvals=None)
    res = run(box.write_text("src/new.py", "x = 1\n"))
    assert res == {"path": "src/new.py", "tier": "yellow", "created": True, "bytes": 6}
    assert (project / "src" / "new.py").read_text() == "x = 1\n"
    assert audit[0]["tier"] == "yellow" and audit[0]["decision"] == "auto"


@pytest.mark.parametrize("raw", ["../outside.txt", "src/../../outside.txt", "/etc/passwd"])
def test_outside_folder_is_red_and_denied_without_approver(paths, project, raw):
    box, audit = make(paths, project, approvals=None)
    with pytest.raises(PermissionDenied):
        run(box.read_text(raw))
    assert audit[-1]["tier"] == "red" and audit[-1]["decision"] == "deny"


def test_symlink_escape_is_caught(paths, project, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    os.symlink(secret, project / "link.txt")
    box, _ = make(paths, project, approvals=None)
    target = box._target("link.txt")
    assert not target.inside and box.classify("read", target)[0] is Tier.RED


def test_outside_read_allowed_after_approval(paths, project, tmp_path):
    (tmp_path / "shared.txt").write_text("shared")
    box, audit = make(paths, project, answer=True)
    assert run(box.read_text(str(tmp_path / "shared.txt")))["content"] == "shared"
    assert audit[-1]["decision"] == "allow"


def test_delete_asks_then_quarantines(paths, project):
    seen: list = []
    box, audit = make(paths, project, answer=True, seen=seen)
    manifest = run(box.delete(["README.md"]))
    request = next(m for m in seen if m["type"] == "approval.request")["approval"]
    assert request["tier"] == "red" and request["title"] == "Delete README.md"
    assert not (project / "README.md").exists()
    assert (paths.quarantine / manifest["id"] / "files" / "README.md").exists()
    assert audit[-1]["decision"] == "allow"
    assert any(m["type"] == "approval.resolved" and m["decision"] == "allow" for m in seen)


def test_denied_delete_keeps_file(paths, project):
    box, audit = make(paths, project, answer=False)
    with pytest.raises(PermissionDenied):
        run(box.delete(["README.md"]))
    assert (project / "README.md").exists()
    assert audit[-1]["decision"] == "deny"


def test_delete_without_ask_is_yellow_but_still_quarantined(paths, project):
    box, audit = make(paths, project, ask=False, approvals=None)
    manifest = run(box.delete(["src"]))
    assert audit[-1]["tier"] == "yellow"
    assert (paths.quarantine / manifest["id"] / "files" / "src" / "main.py").exists()


def test_delete_symlink_removes_link_not_target(paths, project, tmp_path):
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    os.symlink(outside, project / "link.txt")
    box, _ = make(paths, project, answer=True)
    run(box.delete(["link.txt"]))
    assert outside.read_text() == "keep" and not (project / "link.txt").is_symlink()


def test_cannot_delete_project_root(paths, project):
    box, _ = make(paths, project)
    with pytest.raises(SandboxError):
        run(box.delete(["."]))


def test_app_data_is_protected(paths, project, tmp_path):
    box, _ = make(paths, project, approvals=None)
    target = box._target(str(paths.vault))
    assert target.protected and box.classify("write", target)[0] is Tier.RED
    with pytest.raises(SandboxError):
        Sandbox(paths.data, quarantine=Quarantine(paths.quarantine), approvals=None, protected=[paths.data])


def test_deleting_parent_of_app_data_is_protected(paths, tmp_path):
    box = Sandbox(tmp_path, quarantine=Quarantine(paths.quarantine), approvals=None,
                  ask_before_delete=lambda: False, protected=[paths.data])
    target = box._target("app", for_delete=True)
    assert target.protected and box.classify("delete", target)[0] is Tier.RED
    assert box.classify("list", box._target("."))[0] is Tier.GREEN  # browsing the parent is still fine


@posix_shell
def test_yellow_command_runs_in_project(paths, project):
    box, audit = make(paths, project, approvals=None)
    res = run(box.run("echo hello && ls"))
    assert res["exit_code"] == 0 and "hello" in res["output"] and "README.md" in res["output"]
    assert res["scan"]["tier"] == "yellow" and audit[-1]["action"] == "command"


def test_destructive_command_needs_approval(paths, project):
    box, _ = make(paths, project, answer=False)
    with pytest.raises(PermissionDenied):
        run(box.run("rm README.md"))
    assert (project / "README.md").exists()


@posix_shell
def test_command_cannot_read_session_token(paths, project, monkeypatch):
    monkeypatch.setenv("SUTRA_TOKEN", "super-secret")
    box, _ = make(paths, project, approvals=None)
    res = run(box.run("echo token=$SUTRA_TOKEN"))
    assert "super-secret" not in res["output"]


@posix_shell
def test_command_timeout_kills(paths, project):
    box, _ = make(paths, project, approvals=None)
    res = run(box.run("sleep 5", timeout=0.3))
    assert res["timed_out"] and res["duration_ms"] < 3000


def test_approval_times_out_as_deny(paths, project):
    from core.approvals import ApprovalBroker

    async def publish(_msg):
        pass

    box, _ = make(paths, project, approvals=ApprovalBroker(publish, timeout=0.1))
    with pytest.raises(PermissionDenied):
        run(box.delete(["README.md"]))
    assert (project / "README.md").exists()
