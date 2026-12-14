"""Phase 2: providers, worker pool (rotation, budgets, usage), Guide planning and the task runner."""
import asyncio
import json

import httpx
import pytest

from core import providers
from core.guide import Guide, GuideUnavailable, PlanError, route, topological, validate_plan
from core.orchestrator import Orchestrator
from core.vault import FileKeyCipher, Vault
from core.watchdog import Watchdog
from core.worker_pool import AllKeysLimited, BudgetExceeded, Slot, WorkerPool
from db.checkpoint import Checkpoints
from db.database import Database
from tests.conftest import auto_broker
from tests.fakes import ScriptedProvider, fixed, openai_reply
from workspace.sandbox import Quarantine, Sandbox

GUIDE = {"id": "g", "label": "Guide", "provider": "deepseek", "model": "deepseek-chat", "tier": "frontier",
         "key_names": ["DS_KEY"]}
WORKER = {"id": "w", "label": "Worker", "provider": "openrouter", "model": "acme/coder", "tier": "fast",
          "key_names": ["OR_KEY"]}


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "app.db")
    yield d
    d.close()


@pytest.fixture
def vault(tmp_path):
    v = Vault(tmp_path / "vault.enc", FileKeyCipher(tmp_path / "vault.key"))
    for name in ("DS_KEY", "OR_KEY", "K1", "K2"):
        v.set(name, f"secret-{name}")
    return v


# --- providers ---------------------------------------------------------------------
def _call(handler, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await providers.chat(c, messages=[{"role": "system", "content": "S"},
                                                     {"role": "user", "content": "hi"}], **kw)
    return asyncio.run(go())


def test_openai_style_request_and_usage():
    seen = {}

    def handler(req):
        seen["url"], seen["auth"], seen["body"] = str(req.url), req.headers.get("authorization"), json.loads(req.content)
        return openai_reply('{"ok": true}', 12, 3)

    r = _call(handler, provider="openrouter", model="m", api_key="k", json_mode=True)
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions" and seen["auth"] == "Bearer k"
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert (r.text, r.input_tokens, r.output_tokens) == ('{"ok": true}', 12, 3)


def test_anthropic_and_gemini_shapes():
    def anth(req):
        body = json.loads(req.content)
        assert body["system"] == "S" and body["messages"] == [{"role": "user", "content": "hi"}]
        assert req.headers["x-api-key"] == "k" and req.headers["anthropic-version"]
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}],
                                         "usage": {"input_tokens": 5, "output_tokens": 1}})

    def gem(req):
        body = json.loads(req.content)
        assert "models/gemini-x:generateContent" in str(req.url)
        assert body["systemInstruction"]["parts"][0]["text"] == "S"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "yo"}]}}],
                                         "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1}})

    assert _call(anth, provider="anthropic", model="claude-x", api_key="k").text == "hello"
    assert _call(gem, provider="gemini", model="gemini-x", api_key="k").text == "yo"


def test_provider_errors_are_typed():
    with pytest.raises(providers.RateLimited) as rl:
        _call(lambda r: httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"message": "slow"}}),
              provider="openai", model="m", api_key="k")
    assert rl.value.retry_after == 7.0
    with pytest.raises(providers.AuthFailed):
        _call(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}),
              provider="openai", model="m", api_key="k")

    def offline(_req):
        raise httpx.ConnectError("refused")

    with pytest.raises(providers.Offline):
        _call(offline, provider="ollama", model="llama3", api_key=None)
    with pytest.raises(providers.AuthFailed):
        _call(lambda r: openai_reply("x"), provider="openai", model="m", api_key=None)


# --- worker pool ---------------------------------------------------------------------
def _pool(db, vault, handler, sleeps=None, events=None):
    async def fake_sleep(s):
        if sleeps is not None:
            sleeps.append(s)

    async def emit(e):
        if events is not None:
            events.append(e)

    return WorkerPool(db, vault, emit=emit, sleep=fake_sleep,
                      client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_slot_validation(db, vault):
    pool = WorkerPool(db, vault)
    with pytest.raises(ValueError):
        pool.save_slots([{"provider": "nope", "model": "x"}])
    with pytest.raises(ValueError):
        pool.save_slots([{**WORKER}, {**WORKER}])
    assert Slot.from_dict({"provider": "ollama", "model": "qwen"}).tier == "local"


def test_key_rotation_on_rate_limit(db, vault):
    used = []

    def handler(req):
        key = req.headers["authorization"].split()[-1]
        used.append(key)
        if key == "secret-K1":
            return httpx.Response(429, headers={"retry-after": "30"}, json={"error": "slow down"})
        return openai_reply("ok")

    events = []
    pool = _pool(db, vault, handler, events=events)
    pool.save_slots([{**WORKER, "key_names": ["K1", "K2"]}])

    async def go():
        r1 = await pool.call("w", [{"role": "user", "content": "a"}])
        r2 = await pool.call("w", [{"role": "user", "content": "b"}])  # K1 still cooling: goes straight to K2
        await pool.close()
        return r1, r2

    r1, r2 = asyncio.run(go())
    assert r1.text == r2.text == "ok"
    assert used == ["secret-K1", "secret-K2", "secret-K2"]
    assert any(e.get("state") == "cooling" for e in events)
    assert pool.slot_status()[0]["keys"][0]["cooling_for"] > 0


def test_waits_when_every_key_is_cooling(db, vault):
    calls = {"n": 0}

    def handler(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "5"})
        return openai_reply("late ok")

    sleeps = []
    pool = _pool(db, vault, handler, sleeps=sleeps)
    pool.save_slots([WORKER])
    pool.keys.cooldown_until.clear()

    async def go():
        # Make the cooldown expire as soon as the pool "sleeps".
        async def sleep(s):
            sleeps.append(s)
            pool.keys.cooldown_until.clear()
        pool._sleep = sleep
        return await pool.call("w", [{"role": "user", "content": "a"}])

    assert asyncio.run(go()).text == "late ok"
    assert sleeps and 0.5 <= sleeps[0] <= 5.0

    def always_limited(_req):
        return httpx.Response(429, headers={"retry-after": "100"})

    pool2 = _pool(db, vault, always_limited)
    with pytest.raises(AllKeysLimited):
        asyncio.run(pool2.call("w", [{"role": "user", "content": "a"}]))


def test_rejected_key_is_skipped(db, vault):
    def handler(req):
        if req.headers["authorization"].endswith("K1"):
            return httpx.Response(401, json={"error": {"message": "invalid"}})
        return openai_reply("ok")

    pool = _pool(db, vault, handler)
    pool.save_slots([{**WORKER, "key_names": ["K1", "K2"]}])
    assert asyncio.run(pool.call("w", [{"role": "user", "content": "a"}])).text == "ok"
    assert pool.slot_status()[0]["keys"][0]["rejected"]


def test_usage_logging_and_budgets(db, vault):
    db.set_setting("pricing_overrides", {"coder": [10.0, 30.0]})
    pool = _pool(db, vault, lambda r: openai_reply("ok", 100_000, 10_000))
    pool.save_slots([{**WORKER, "budget_usd": 2.5}])

    async def call():
        return await pool.call("w", [{"role": "user", "content": "a"}], project_tag="Client A")

    asyncio.run(call())                    # 100k*10/1M + 10k*30/1M = 1.3 USD
    assert pool.spent_usd() == pytest.approx(1.3)
    assert pool.spent_usd(project_tag="Client A") == pytest.approx(1.3)
    asyncio.run(call())                    # 2.6 -> now over the slot cap
    with pytest.raises(BudgetExceeded, match="cap"):
        asyncio.run(call())
    db.set_setting("budgets", {"total_usd": None, "paused": False, "tags": {"Client A": 1.0}})
    pool.save_slots([WORKER])
    with pytest.raises(BudgetExceeded, match="Client A"):
        asyncio.run(call())
    db.set_setting("budgets", {"total_usd": None, "paused": True, "tags": {}})
    with pytest.raises(BudgetExceeded, match="kill switch"):
        asyncio.run(pool.call("w", [{"role": "user", "content": "a"}]))


def test_offline_queue(db, vault):
    pool = WorkerPool(db, vault)
    qid = pool.enqueue(task_id=None, slot_id="w", payload={"step_id": "s1"}, error="offline")
    assert [q["id"] for q in pool.queued()] == [qid]
    pool.mark_queue(qid, status="done")
    assert pool.queued() == []


# --- guide -----------------------------------------------------------------------------
def _slots():
    return [Slot.from_dict(GUIDE), Slot.from_dict(WORKER),
            Slot.from_dict({"id": "l", "provider": "ollama", "model": "qwen", "tier": "local"})]


def test_routing_by_complexity():
    slots = _slots()
    assert route("high", slots).id == "g"
    assert route("medium", slots).id == "w"
    assert route("low", slots).id == "l"
    assert route("low", slots[:2]).id == "w"


def test_validate_plan_orders_and_assigns():
    data = {"summary": "x", "parallel": True, "steps": [
        {"id": "b", "title": "Tests", "complexity": "low", "depends_on": ["a"], "track": "tests"},
        {"id": "a", "title": "Core", "complexity": "high", "track": "backend", "worker": "not-a-slot"}]}
    summary, steps, parallel = validate_plan(data, _slots())
    assert [s["id"] for s in steps] == ["a", "b"]
    assert steps[0]["worker"] == "g" and steps[1]["worker"] == "l"
    assert parallel is True


@pytest.mark.parametrize("steps, message", [
    ([], "no steps"),
    ([{"id": "a", "title": "A", "depends_on": ["zzz"]}], "unknown"),
    ([{"id": "a", "title": "A", "depends_on": ["b"]}, {"id": "b", "title": "B", "depends_on": ["a"]}], "cycle"),
    ([{"id": "a", "title": ""}], "no title"),
])
def test_validate_plan_rejects(steps, message):
    with pytest.raises(PlanError, match=message):
        validate_plan({"steps": steps}, _slots())


def test_topological_keeps_independent_order():
    steps = [{"id": "x", "depends_on": []}, {"id": "y", "depends_on": []}, {"id": "z", "depends_on": ["x"]}]
    assert [s["id"] for s in topological(steps)] == ["x", "y", "z"]


def _guide(db, vault, handler):
    pool = _pool(db, vault, handler)
    pool.save_slots([GUIDE, WORKER])
    return Guide(pool, db), pool


def test_guide_falls_back_to_secondary(db, vault):
    def handler(req):
        if "deepseek" in str(req.url):
            return httpx.Response(500, json={"error": {"message": "down"}})
        return openai_reply(json.dumps({"summary": "s", "steps": [{"id": "s1", "title": "Do it"}]}))

    guide, _ = _guide(db, vault, handler)
    db.set_setting("guides", {"primary": "g", "secondary": "w"})
    plan = asyncio.run(guide.plan("make a thing"))
    assert plan.guide_slot == "w" and plan.steps[0]["title"] == "Do it"
    db.set_setting("guides", {"primary": None, "secondary": None})
    with pytest.raises(GuideUnavailable):
        asyncio.run(guide.plan("x"))


def test_guide_retries_invalid_plan_once(db, vault):
    replies = [json.dumps({"steps": []}), json.dumps({"steps": [{"title": "Fixed"}]})]
    guide, _ = _guide(db, vault, lambda r: openai_reply(replies.pop(0)))
    db.set_setting("guides", {"primary": "g"})
    assert asyncio.run(guide.plan("x")).steps[0]["title"] == "Fixed"


def test_maker_checker_uses_another_provider(db, vault):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return openai_reply(json.dumps({"approve": False, "issues": ["a.py:3 SQL injection"], "summary": "no"}))

    guide, _ = _guide(db, vault, handler)
    assert guide.reviewer_for("w").id == "g"
    verdict = asyncio.run(guide.maker_checker("diff", maker_slot_id="w", goal="g", task_id=None, project_tag=None))
    assert verdict["approve"] is False and verdict["issues"] == ["a.py:3 SQL injection"]
    assert "deepseek" in seen[0]


def test_council_needs_two_providers_and_synthesizes(db, vault):
    def handler(req):
        body = json.loads(req.content)
        if "expert council" in json.dumps(body):
            return openai_reply("member answer")
        return openai_reply(json.dumps({"answer": "merged", "agreement": "high", "dissent": []}))

    guide, pool = _guide(db, vault, handler)
    db.set_setting("guides", {"primary": "g"})
    out = asyncio.run(guide.council("best db?"))
    assert len(out["members"]) == 2 and out["synthesis"]["answer"] == "merged"
    pool.save_slots([GUIDE])
    with pytest.raises(GuideUnavailable):
        asyncio.run(guide.council("x"))


# --- orchestrator end to end ---------------------------------------------------------------
class Rig:
    def __init__(self, db, vault, paths, project, *, approve=True):
        self.db, self.provider, self.events = db, ScriptedProvider(), []
        self.pool = WorkerPool(db, vault, emit=self.emit, client_factory=self.provider.client_factory())
        self.pool.save_slots([GUIDE, WORKER])
        db.set_setting("guides", {"primary": "g", "secondary": None})
        db.execute("INSERT INTO projects(id, name, root_path) VALUES('p1', 'Demo', ?)", (str(project),))
        self.cp = Checkpoints(db)
        broker = auto_broker(approve)
        self.sandbox = lambda _pid: Sandbox(project, quarantine=Quarantine(paths.quarantine), approvals=broker,
                                            project_id="p1")
        self.orch = Orchestrator(db=db, pool=self.pool, guide=Guide(self.pool, db), watchdog=Watchdog(llm=None),
                                 checkpoints=self.cp, sandbox_for=self.sandbox, emit=self.emit)

    async def emit(self, e):
        self.events.append(e)

    def plan(self, *steps):
        self.provider.guide.append(fixed(json.dumps({"summary": "plan", "steps": list(steps)})))

    def worker(self, *replies):
        for r in replies:
            self.provider.worker.append(fixed(json.dumps(r)))

    async def run(self, **kw):
        task = await self.orch.start(project_id="p1", prompt="Change the greeting", **kw)
        await self.wait(task["id"])
        return self.cp.task(task["id"])

    async def wait(self, task_id):
        for _ in range(500):
            t = self.orch._running.get(task_id)
            if t is None:
                return
            await asyncio.wait({t}, timeout=0.05)


STEP = {"id": "s1", "title": "Change greeting", "kind": "edit", "complexity": "medium", "files": ["src/main.py"]}


def test_task_runs_edit_command_and_logs_usage(db, vault, paths, project):
    rig = Rig(db, vault, paths, project)
    rig.plan(STEP)
    rig.worker({"actions": [{"type": "read", "path": "src/main.py"}], "done": False},
               {"actions": [{"type": "replace", "path": "src/main.py", "find": "print('hi')", "replace": "print('hello')"},
                            {"type": "command", "command": "python3 src/main.py"}],
                "summary": "Greeting changed", "done": True})
    task = asyncio.run(rig.run())
    assert task["status"] == "completed", rig.events[-1]
    assert (project / "src" / "main.py").read_text() == "print('hello')\n"
    step = rig.cp.steps(task["id"])[0]
    assert step["status"] == "completed" and step["worker_slot"] == "w"
    assert "+print('hello')" in step["result"]["diff"]
    roles = [r["role"] for r in db.query("SELECT role FROM api_usage_logs WHERE task_id = ?", (task["id"],))]
    assert roles == ["guide", "worker", "worker"]
    assert task["total_tokens"] > 0
    read_turn = rig.provider.calls[2]["body"]["messages"][-1]["content"]
    assert "1| print('hi')" in read_turn or "print('hi')" in read_turn
    kinds = [e["event"] for e in rig.events if e["type"] == "task.update"]
    assert kinds[0] == "created" and "plan" in kinds and kinds[-1] == "status"
    assert len(rig.cp.checkpoints(task["id"])) == 1


def test_loop_breaker_asks_the_user_then_resumes(db, vault, paths, project):
    rig = Rig(db, vault, paths, project)
    rig.plan(STEP)
    bad = {"actions": [{"type": "replace", "path": "src/main.py", "find": "nope", "replace": "x"}], "done": True}
    rig.worker(*([bad] * 12))
    rig.provider.guide.append(fixed(json.dumps({"give_up": True, "question": "Which greeting do you want?"})))
    task = asyncio.run(rig.run())
    assert task["status"] == "awaiting_input"
    assert rig.cp.steps(task["id"])[0]["status"] == "awaiting_input"
    paused = [e for e in rig.events if e.get("event") == "status"][-1]
    assert paused["question"] == "Which greeting do you want?"

    rig.worker({"actions": [{"type": "write", "path": "src/main.py", "content": "print('hey')\n"}], "done": True})

    async def resume():
        await rig.orch.answer(task["id"], "s1", "Use 'hey'")
        await rig.wait(task["id"])

    asyncio.run(resume())
    assert rig.cp.task(task["id"])["status"] == "completed"
    assert "Use 'hey'" in json.dumps(rig.provider.calls[-1]["body"])
    assert (project / "src" / "main.py").read_text() == "print('hey')\n"


def test_escalation_to_a_new_worker(db, vault, paths, project):
    rig = Rig(db, vault, paths, project)
    rig.plan(STEP)
    bad = {"actions": [{"type": "replace", "path": "src/main.py", "find": "nope", "replace": "x"}], "done": True}
    rig.worker(*([bad] * 12))
    rig.provider.guide.append(fixed(json.dumps({"instructions": "Rewrite the file", "worker": "g", "give_up": False})))
    # The escalated worker is the Guide's slot, so its reply comes from the worker queue (same system prompt).
    rig.worker({"actions": [{"type": "write", "path": "src/main.py", "content": "print('ok')\n"}], "done": True})
    task = asyncio.run(rig.run())
    assert task["status"] == "completed"
    assert any(e.get("status") == "escalated" for e in rig.events)
    assert "deepseek" in rig.provider.calls[-1]["url"]


def test_delete_goes_through_approval(db, vault, paths, project):
    for approve, exists in ((False, True), (True, False)):
        db2 = Database(paths.root / f"db-{approve}.sqlite")
        rig = Rig(db2, vault, paths, project, approve=approve)
        rig.plan({**STEP, "title": "Remove readme"})
        rig.worker({"actions": [{"type": "delete", "paths": ["README.md"], "reason": "unused"}], "done": True})
        task = asyncio.run(rig.run())
        assert task["status"] == "completed"
        assert (project / "README.md").exists() is exists
        db2.close()


def test_maker_checker_rejects_then_accepts(db, vault, paths, project):
    rig = Rig(db, vault, paths, project)
    rig.plan(STEP)
    write = {"actions": [{"type": "write", "path": "src/new.py", "content": "x = 1\n"}], "done": True}
    rig.worker(write, write)
    rig.provider.review += [fixed(json.dumps({"approve": False, "issues": ["new.py:1 name is unclear"]})),
                            fixed(json.dumps({"approve": True, "issues": []}))]
    task = asyncio.run(rig.run(maker_checker=True))
    assert task["status"] == "completed"
    reviews = [e["verdict"]["approve"] for e in rig.events if e.get("event") == "review"]
    assert reviews == [False, True]
    assert "name is unclear" in json.dumps(rig.provider.calls[-2]["body"])


def test_kill_switch_pauses_task(db, vault, paths, project):
    rig = Rig(db, vault, paths, project)
    db.set_setting("budgets", {"total_usd": None, "paused": True, "tags": {}})
    task = asyncio.run(rig.run())
    assert task["status"] == "paused"
    assert any(e["type"] == "budget.paused" for e in rig.events)


def test_offline_worker_pauses_and_queues(db, vault, paths, project):
    rig = Rig(db, vault, paths, project)
    rig.plan(STEP)

    def offline(_body):
        raise httpx.ConnectError("no network")

    rig.provider.worker.append(offline)
    task = asyncio.run(rig.run())
    assert task["status"] == "paused"
    assert rig.pool.queued() and rig.cp.steps(task["id"])[0]["status"] == "pending"
