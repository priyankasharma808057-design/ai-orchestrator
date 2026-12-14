"""Phase 3: AST repo map, Ponytail rules/review/audit, git snapshots, rollback and parallel worktrees."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.guide import Guide
from core.orchestrator import Orchestrator
from core.watchdog import Watchdog
from tests.conftest import auto_broker
from tests.fakes import openai_reply
from tests.test_ai import Rig, db, vault  # noqa: F401  (pytest fixtures)
from workspace import ast_map, ponytail
from workspace.ast_map import RepoMap, outline_file
from workspace.git_worktree import Git, GitError
from workspace.parallel import ParallelRunner, group_tracks
from workspace.sandbox import Quarantine, Sandbox

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git not installed")


def run(coro):
    return asyncio.run(coro)


# --- AST repo map ----------------------------------------------------------------------------
@pytest.fixture
def code_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / "web").mkdir()
    (root / "node_modules" / "junk").mkdir(parents=True)
    (root / "app" / "utils.py").write_text(
        "import re\n\n\ndef slugify(text):\n    return re.sub('x', '-', text)\n\n\n"
        "class Cache:\n    def get(self, key):\n        return None\n")
    (root / "app" / "views.py").write_text(
        "from app.utils import slugify, Cache\n\n\ndef page(title):\n    return slugify(title)\n")
    (root / "app" / "cli.py").write_text("from app.utils import slugify\n\n\ndef main():\n    print(slugify('a'))\n")
    (root / "web" / "api.ts").write_text(
        "export interface User { id: number }\nexport const fetchUser = async (id: number) => ({ id });\n"
        "export class Client {\n  get(path: string) { return path; }\n}\n")
    (root / "web" / "main.js").write_text("function boot() { return 1; }\nconst render = () => boot();\n")
    (root / "lib.rs").write_text("pub struct Engine;\nimpl Engine {\n    pub fn start(&self) {}\n}\nfn helper() {}\n")
    (root / "node_modules" / "junk" / "index.js").write_text("function ignored() {}\n")
    return root


def test_tree_sitter_grammars_are_bundled():
    available = ast_map.tree_sitter_available()
    for lang in ("python", "javascript", "typescript", "rust", "go"):
        assert available.get(lang), f"{lang} grammar missing"


def test_python_and_typescript_outlines(code_repo):
    py = outline_file(code_repo / "app" / "utils.py", "app/utils.py")
    names = [s.name for s in py.symbols]
    assert "slugify" in names and "Cache" in names and "get" in names
    ts = outline_file(code_repo / "web" / "api.ts", "web/api.ts")
    ts_names = [s.name for s in ts.symbols]
    assert {"User", "fetchUser", "Client"} <= set(ts_names)
    rs = outline_file(code_repo / "lib.rs", "lib.rs")
    assert {"Engine", "helper"} <= {s.name for s in rs.symbols}


def test_regex_fallback_when_grammar_missing(code_repo, monkeypatch):
    monkeypatch.setattr(ast_map, "parser_for", lambda lang: None)
    py = outline_file(code_repo / "app" / "utils.py", "app/utils.py")
    assert {"slugify", "Cache"} <= {s.name for s in py.symbols}


def test_repo_map_ranks_skips_vendor_and_respects_budget(code_repo):
    maps = RepoMap()
    text = maps.repo_map(str(code_repo))
    assert "node_modules" not in text and "ignored" not in text
    assert text.index("app/utils.py") < text.index("app/cli.py")        # most referenced file first
    tiny = maps.repo_map(str(code_repo), budget=200)
    assert len(tiny) <= 400 and "more files not shown" in tiny


def test_repo_map_slice_includes_related_files(code_repo):
    sliced = RepoMap().repo_map(str(code_repo), files=["app/views.py"])
    assert "app/views.py" in sliced and "app/utils.py" in sliced and "lib.rs" not in sliced


def test_repo_map_cache_sees_edits(code_repo):
    maps = RepoMap()
    assert "brand_new" not in maps.repo_map(str(code_repo))
    target = code_repo / "app" / "cli.py"
    target.write_text(target.read_text() + "\n\ndef brand_new():\n    return 2\n")
    maps.invalidate(str(code_repo))
    assert "brand_new" in maps.repo_map(str(code_repo))
    hits = maps.symbols(str(code_repo), "slug")
    assert hits and hits[0]["name"] == "slugify" and hits[0]["path"] == "app/utils.py"


# --- Ponytail ---------------------------------------------------------------------------------
def diff_of(path: str, *added: str) -> str:
    body = "".join(f"+{line}\n" for line in added)
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,0 +1,{len(added)} @@\n{body}"


def test_worker_rules_grow_with_level():
    assert ponytail.worker_rules("off") == ""
    lite, full, ultra = (ponytail.worker_rules(x) for x in ("lite", "full", "ultra"))
    assert lite in full and full in ultra and "smallest change" in lite and "dependency" in lite
    assert "Do not add new packages" in ultra and ponytail.normalize("weird") == "full"


def test_review_flags_and_blocks_by_level():
    risky = diff_of("app/x.py", "try:", "    run()", "except:", "    pass", "result = eval(user_input)",
                    "print('debug value', x)")
    full = ponytail.review_diff(risky, "full")
    checks = {f["check"] for f in full["findings"]}
    assert {"bare_except", "eval"} <= checks and full["approve"] is False
    assert ponytail.review_diff(risky, "lite")["approve"] is True      # lite only adds notes
    assert ponytail.review_diff(risky, "off") == {"approve": True, "issues": [], "findings": [], "level": "off"}


def test_review_secret_and_dependency():
    secret = diff_of("config.py", 'API_KEY = "sk-abcdefghijklmnopqrstuvwxyz123456"')
    r = ponytail.review_diff(secret, "full")
    assert r["findings"][0]["severity"] == "critical" and not r["approve"]
    dep = diff_of("package.json", '    "left-pad": "^1.3.0",')
    assert ponytail.review_diff(dep, "full")["approve"] is True             # a new dependency is a note...
    assert ponytail.review_diff(dep, "ultra")["approve"] is False           # ...and blocked in ultra
    assert "adds dependency 'left-pad'" in ponytail.review_diff(dep, "full")["issues"][0]


def test_review_ignores_debug_in_tests_and_limits_size():
    test_diff = diff_of("tests/test_x.py", "print('debug here')")
    assert ponytail.review_diff(test_diff, "full")["findings"] == []
    big = diff_of("app/big.py", *[f"x{i} = {i}" for i in range(320)])
    assert ponytail.review_diff(big, "ultra")["approve"] is False
    assert ponytail.review_diff(big, "full")["approve"] is True


def test_audit_reports_risks_and_missing_tests(code_repo):
    (code_repo / "app" / "danger.py").write_text("import os\n\ndef go(cmd):\n    os.system(cmd)\n    return eval(cmd)\n")
    report = ponytail.audit(code_repo)
    checks = {f["check"] for f in report["findings"]}
    assert {"shell_true", "eval", "no_tests"} <= checks
    assert 0 <= report["score"] < 100 and report["files"] >= 5 and report["test_files"] == 0


# --- git safety net --------------------------------------------------------------------------
def git_out(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def git(tmp_path):
    return Git(lambda: GIT, worktree_root=tmp_path / "data" / "worktrees")


@needs_git
def test_ensure_repo_snapshot_and_before_task(git, project):
    info = run(git.ensure_repo(project))
    assert info["created"] and info["baseline"] and (project / ".gitignore").exists()
    assert run(git.snapshot(str(project), "[sutra] nothing")) is None
    (project / "README.md").write_text("# mine\n")
    run(git.before_task(str(project), "Add a feature"))
    (project / "src" / "main.py").write_text("print('ai')\n")
    commit = run(git.snapshot(str(project), "[sutra] change greeting"))
    log = run(git.history(project))
    assert log[0]["commit"] == commit and log[0]["by_sutra"]
    assert log[1]["subject"] == "[sutra] your changes before: Add a feature"
    assert "README.md" in git_out(project, "show", "--name-only", "--format=", log[1]["commit"])
    assert git_out(project, "show", "--name-only", "--format=", commit).split() == ["src/main.py"]


@needs_git
def test_rollback_restores_and_can_be_undone(git, project):
    base = run(git.ensure_repo(project))["baseline"]
    (project / "src" / "main.py").write_text("print('changed')\n")
    (project / "src" / "new.py").write_text("x = 1\n")
    (project / "README.md").unlink()
    run(git.snapshot(str(project), "[sutra] edits"))
    result = run(git.rollback(project, base))
    assert result["changed"] and result["saved"] is None       # the edits were already committed
    assert (project / "src" / "main.py").read_text() == "print('hi')\n"
    assert (project / "README.md").exists() and not (project / "src" / "new.py").exists()
    edits_commit = run(git.history(project))[1]["commit"]
    run(git.rollback(project, edits_commit))                   # undo the rollback
    assert (project / "src" / "new.py").exists()
    with pytest.raises(GitError):
        run(git.rollback(project, "HEAD~1; rm -rf /"))


@needs_git
def test_worktree_merge_clean_and_conflicts(git, project):
    run(git.ensure_repo(project))
    path_a, branch_a = run(git.create_worktree(project, "p1", "t-front"))
    path_b, branch_b = run(git.create_worktree(project, "p1", "t-back"))
    assert path_a.is_dir() and branch_a == "sutra/t-front"
    (path_a / "web.js").write_text("ui()\n")
    (path_b / "src" / "main.py").write_text("print('backend')\n")
    run(git.snapshot(str(path_a), "[sutra] front"))
    run(git.snapshot(str(path_b), "[sutra] back"))
    assert run(git.merge_worktree(project, branch_a)).merged
    assert run(git.merge_worktree(project, branch_b)).merged
    assert (project / "web.js").exists() and "backend" in (project / "src" / "main.py").read_text()
    assert len(run(git.worktrees(project))) == 2
    for p, b in ((path_a, branch_a), (path_b, branch_b)):
        run(git.remove_worktree(project, p, b))
    assert run(git.worktrees(project)) == [] and "sutra/" not in git_out(project, "branch")

    # Two strands edit the same line: without a resolver the merge is aborted cleanly ...
    p1, b1 = run(git.create_worktree(project, "p1", "c1"))
    p2, b2 = run(git.create_worktree(project, "p1", "c2"))
    (p1 / "src" / "main.py").write_text("print('one')\n")
    (p2 / "src" / "main.py").write_text("print('two')\n")
    run(git.snapshot(str(p1), "[sutra] one"))
    run(git.snapshot(str(p2), "[sutra] two"))
    assert run(git.merge_worktree(project, b1)).merged
    failed = run(git.merge_worktree(project, b2))
    assert not failed.merged and failed.conflicts == ["src/main.py"]
    assert git_out(project, "status", "--porcelain") == "" and "one" in (project / "src" / "main.py").read_text()

    # ... and with a resolver (the Secondary Guide) it is merged.
    seen = []

    async def resolver(path, text):
        seen.append(text)
        return "print('one and two')\n"

    merged = run(git.merge_worktree(project, b2, resolver=resolver))
    assert merged.merged and merged.resolved == ["src/main.py"] and "<<<<<<<" in seen[0]
    assert (project / "src" / "main.py").read_text() == "print('one and two')\n"


def test_group_tracks_detects_cross_track_dependencies():
    plan = {"a": {"track": "frontend"}, "b": {"track": "backend"}, "c": {"track": "backend"}}
    rows = [{"step_id": "a", "depends_on": []}, {"step_id": "b", "depends_on": []}, {"step_id": "c", "depends_on": ["b"]}]
    tracks, crossing = group_tracks(rows, plan)
    assert list(tracks) == ["frontend", "backend"] and not crossing
    rows[2]["depends_on"] = ["a"]
    assert group_tracks(rows, plan)[1] is True


# --- orchestrator with Phase 3 hooks ------------------------------------------------------------
def routed_worker(replies: dict[str, dict]):
    """A worker reply chosen by the step id in the prompt, so parallel tracks get their own replies."""
    def reply(body):
        text = json.dumps(body)
        for step_id, payload in replies.items():
            if f"Your step ({step_id})" in text:
                return openai_reply(json.dumps(payload))
        return openai_reply(json.dumps({"actions": [], "done": True, "summary": "nothing"}))
    return reply


@needs_git
def test_parallel_tracks_run_in_worktrees_and_merge(db, vault, paths, project):  # noqa: F811
    rig = Rig(db, vault, paths, project)
    git = Git(lambda: GIT, worktree_root=paths.worktrees)
    broker = auto_broker(True)
    runner = ParallelRunner(git, sandbox_at=lambda pid, folder: Sandbox(
        folder, quarantine=Quarantine(paths.quarantine), approvals=broker, project_id=pid))

    class Vcs:
        before_task = staticmethod(git.before_task)
        snapshot = staticmethod(git.snapshot)

    maps = RepoMap()
    rig.orch = Orchestrator(db=db, pool=rig.pool, guide=Guide(rig.pool, db), watchdog=Watchdog(llm=None),
                            checkpoints=rig.cp, sandbox_for=rig.sandbox, emit=rig.emit, context=maps, vcs=Vcs(),
                            worker_rules=lambda _pid: ponytail.worker_rules("full"), parallel_runner=runner,
                            review_diff=lambda _pid, diff: asyncio.sleep(0, ponytail.review_diff(diff, "full")))
    steps = [
        {"id": "fe", "title": "Add web page", "kind": "edit", "complexity": "low", "track": "frontend", "files": ["web/index.html"]},
        {"id": "be", "title": "Change greeting", "kind": "edit", "complexity": "medium", "track": "backend", "files": ["src/main.py"]},
    ]
    rig.provider.guide.append(lambda _b: openai_reply(json.dumps({"summary": "two tracks", "parallel": True, "steps": steps})))
    router = routed_worker({
        "fe": {"actions": [{"type": "write", "path": "web/index.html", "content": "<h1>hi</h1>\n"}], "done": True, "summary": "page"},
        "be": {"actions": [{"type": "replace", "path": "src/main.py", "find": "print('hi')", "replace": "print('hello')"}],
               "done": True, "summary": "greeting"},
    })
    rig.provider.worker.extend([router] * 4)
    task = run(rig.run())
    assert task["status"] == "completed", rig.events[-3:]
    assert (project / "web" / "index.html").read_text() == "<h1>hi</h1>\n"
    assert (project / "src" / "main.py").read_text() == "print('hello')\n"
    events = [e for e in rig.events if e.get("event") in ("strands", "merge")]
    assert events[0]["event"] == "strands" and sum(e["event"] == "merge" and e["merged"] for e in events) == 2
    subjects = [c["subject"] for c in run(git.history(project))]
    assert any(s.startswith("[sutra] merge frontend") for s in subjects)
    assert any(s == "[sutra] Change greeting" for s in subjects)
    assert run(git.worktrees(project)) == []
    worker_prompt = json.dumps([c["body"] for c in rig.provider.calls if "coding Worker" in json.dumps(c["body"])][0])
    assert "Engineering rules (Ponytail)" in worker_prompt and "Repo-Map slice" in worker_prompt


def test_review_blocks_risky_edit_then_worker_fixes_it(db, vault, paths, project):  # noqa: F811
    rig = Rig(db, vault, paths, project)
    rig.orch.review_diff = lambda _pid, diff: asyncio.sleep(0, ponytail.review_diff(diff, "full"))
    rig.plan({"id": "s1", "title": "Change greeting", "kind": "edit", "complexity": "medium", "files": ["src/main.py"]})
    rig.worker(
        {"actions": [{"type": "write", "path": "src/main.py", "content": "print(eval('1+1'))\n"}], "done": True},
        {"actions": [{"type": "write", "path": "src/main.py", "content": "print(2)\n"}], "done": True, "summary": "ok"},
    )
    task = run(rig.run())
    assert task["status"] == "completed"
    assert (project / "src" / "main.py").read_text() == "print(2)\n"
    assert "eval/exec of dynamic code" in json.dumps(rig.provider.calls[-1]["body"])


@needs_git
def test_timeline_fork_starts_a_sibling_folder_from_a_checkpoint(git, project):
    base = run(git.ensure_repo(project))["baseline"]
    (project / "src" / "main.py").write_text("print('later')\n")
    run(git.snapshot(str(project), "[sutra] later edit"))
    path, branch = run(git.fork(project, base, "try again"))
    assert branch == "sutra/fork-try-again" and path.parent == project.parent
    assert (path / "src" / "main.py").read_text() == "print('hi')\n"            # the checkpoint's files
    assert (project / "src" / "main.py").read_text() == "print('later')\n"      # original untouched
    path2, branch2 = run(git.fork(project, base, "try again"))
    assert branch2 == "sutra/fork-try-again-2" and path2 != path
    with pytest.raises(GitError):
        run(git.fork(project, "zzz; rm", "x"))
