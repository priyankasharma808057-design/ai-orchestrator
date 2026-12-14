import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { parseUnifiedDiff, reuseShare } from "../../lib/diff";
import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { ModelArena } from "../Arena/ModelArena";
import { Dashboard } from "../Dashboard/Dashboard";
import { MCPHub } from "../Hub/MCPHub";
import { AgentTree, buildTree } from "../Playground/AgentTree";
import { CodePanel } from "../Playground/CodePanel";
import { DiffView } from "../Playground/DiffView";
import { localUrl } from "../Playground/PreviewPane";
import { TheBand } from "../Playground/TheBand";
import { useFocusTask } from "../Playground/useFocusTask";

vi.mock("../Playground/MonacoDiff", () => ({
  default: () => {
    throw new Error("no monaco in tests");
  },
}));

afterEach(() => vi.unstubAllGlobals());

const DIFF = `diff --git a/app.py b/app.py
index 111..222 100644
--- a/app.py
+++ b/app.py
@@ -1,3 +1,3 @@
 import os
-print("hi")
+print("hello")
 x = 1
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,3 @@
+a = 1
+b = 2
+c = 3
`;

const PROJECT = { id: "p1", name: "Demo", root_path: "C:/code/demo", created_at: "", ponytail_mode: "full" };

const TASK = {
  id: "t1",
  project_id: "p1",
  project_tag: "demo",
  prompt: "Change the greeting",
  status: "running",
  primary_guide: "claude",
  secondary_guide: null,
  total_tokens: 1500,
  total_cost_usd: 0.012,
  created_at: "2026-12-14 10:00:00",
  updated_at: "2026-12-14 10:00:30",
};

const DETAIL = {
  task: TASK,
  plan: null,
  checkpoints: [],
  steps: [
    { task_id: "t1", step_id: "s1", step_index: 0, title: "Edit greeting", kind: "code", complexity: "low", depends_on: [], worker_slot: "groq", status: "completed", attempts: 1, result: { diff: DIFF, commit: "a".repeat(40) } },
    { task_id: "t1", step_id: "s2", step_index: 1, title: "Write tests", kind: "test", complexity: "low", depends_on: ["s1"], worker_slot: "gemini", status: "running", attempts: 1, result: null },
  ],
};

describe("diff parsing", () => {
  it("pairs removed and added lines and marks new files", () => {
    const files = parseUnifiedDiff(DIFF);
    expect(files.map((f) => f.path)).toEqual(["app.py", "new.py"]);
    expect(files[0].added).toBe(1);
    expect(files[0].removed).toBe(1);
    const change = files[0].rows.find((r) => r.kind === "change");
    expect(change?.left?.text).toBe('print("hi")');
    expect(change?.right?.text).toBe('print("hello")');
    expect(files[1].isNew).toBe(true);
    expect(files[1].modified).toContain("b = 2");
  });

  it("measures reuse as lines written into files that already existed", () => {
    expect(reuseShare([DIFF])).toBeCloseTo(1 / 4);
    expect(reuseShare([])).toBeNull();
  });

  it("falls back to the built-in side-by-side view when Monaco can't start", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    render(<DiffView diff={DIFF} />);
    const table = await screen.findByTestId("diff-table");
    expect(within(table).getByText('print("hello")')).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /new\.py/ }));
    expect(await screen.findByText("b = 2")).toBeTruthy();
  });
});

describe("live preview", () => {
  it("only opens addresses on this computer", () => {
    expect(localUrl("localhost:5173")).toBe("http://localhost:5173/");
    expect(localUrl("http://127.0.0.1:3000/app")).toBe("http://127.0.0.1:3000/app");
    expect(localUrl("https://example.com")).toBeNull();
    expect(localUrl("file:///C:/x")).toBeNull();
  });
});

function Band() {
  return <TheBand focus={useFocusTask()} />;
}

describe("The Band", () => {
  it("shows the newest task's cost, tokens, reuse and test results live", async () => {
    mockEngine({
      "GET /api/projects": [PROJECT],
      "GET /api/settings": { currency: "USD", usd_to_inr: 84 },
      "GET /api/tasks": [TASK],
      "GET /api/tasks/t1": DETAIL,
    });
    render(withEngine(<Band />));
    const band = await screen.findByTestId("the-band");
    await waitFor(() => expect(within(band).getByText("Change the greeting")).toBeTruthy());
    expect(within(band).getByText("$0.0120")).toBeTruthy();
    expect(within(band).getByText("25%")).toBeTruthy();
    expect(within(band).getByText("not run")).toBeTruthy();
    await act(async () => {
      FakeSocket.last?.emit({ type: "task.update", task_id: "t1", event: "tests", step_id: "s2", tests: { passed: 12, failed: 1 } });
      FakeSocket.last?.emit({ type: "usage", task_id: "t1", cost_usd: 0.01, input_tokens: 400, output_tokens: 100 });
    });
    expect(await within(band).findByText("12 passed")).toBeTruthy();
    expect(within(band).getByText("1 failed")).toBeTruthy();
    expect(within(band).getByText("$0.0220")).toBeTruthy();
  });
});

describe("agent tree", () => {
  it("links the Guiding AI to the Watchdog and one node per worker", () => {
    const { nodes, edges } = buildTree({ detail: DETAIL as never, live: { s2: "completed" }, tests: {}, diffs: {} });
    expect(nodes.map((n) => n.id)).toEqual(["guide", "watchdog", "w-groq", "w-gemini"]);
    expect(edges.map((e) => `${e.source}>${e.target}`)).toEqual(["guide>watchdog", "watchdog>w-groq", "watchdog>w-gemini"]);
    expect(nodes.find((n) => n.id === "w-gemini")?.data.state).toBe("done");
    expect(buildTree({ detail: null, live: {}, tests: {}, diffs: {} }).nodes).toEqual([]);
  });
});

function Tree() {
  return <AgentTree focus={useFocusTask()} />;
}

describe("timeline fork", () => {
  const routes = (extra = {}) => ({
    "GET /api/projects": [PROJECT],
    "GET /api/settings": { currency: "USD", usd_to_inr: 84 },
    "GET /api/tasks": [TASK],
    "GET /api/tasks/t1": DETAIL,
    "GET /api/projects/p1/ponytail": { mode: "full", rules: "" },
    "GET /api/projects/p1/history": {
      git: true,
      commits: [{ commit: "a".repeat(40), short: "aaaaaaa", time: Date.now() / 1000, subject: "[sutra] Edit greeting", by_sutra: true, stat: "" }],
    },
    "POST /api/projects/p1/fork": {
      project: { ...PROJECT, id: "p2", name: "Demo (after Edit greeting)", root_path: "C:/code/demo-fork-after-edit-greeting" },
      branch: "sutra/fork-after-edit-greeting",
      path: "C:/code/demo-fork-after-edit-greeting",
    },
    ...extra,
  });

  it("forks from a saved step in the agent tree's timeline", async () => {
    const calls = mockEngine(routes());
    render(withEngine(<Tree />));
    expect(await screen.findByTestId("agent-tree")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "Fork from Edit greeting" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/api/projects/p1/fork")?.body).toEqual({ commit: "a".repeat(40), name: "after Edit greeting" }));
    expect(await screen.findByText(/Forked into C:\/code\/demo-fork-after-edit-greeting/)).toBeTruthy();
  });

  it("forks from any snapshot in the code history", async () => {
    const calls = mockEngine(routes());
    render(withEngine(<CodePanel />));
    fireEvent.click(await screen.findByRole("button", { name: "Fork from aaaaaaa" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/api/projects/p1/fork")?.body).toEqual({ commit: "a".repeat(40), name: "Edit greeting" }));
    expect(await screen.findByText(/branch sutra\/fork-after-edit-greeting/)).toBeTruthy();
  });
});

const DASH = {
  days: 30,
  totals: { input_tokens: 1000, output_tokens: 500, cost_usd: 1.5, calls: 10 },
  today_usd: 0.2,
  by_model: [],
  by_tag: [{ tag: "demo", cost_usd: 1.5, tokens: 1500, tasks: 2 }],
  slots: [],
  budgets: { total_usd: 10, paused: false, tags: {} },
  currency: "USD",
  usd_to_inr: 84,
};

describe("Token Dashboard", () => {
  it("pauses all spending with the kill switch", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/settings": { currency: "USD", usd_to_inr: 84 },
      "GET /api/dashboard": DASH,
      "PUT /api/budgets": (b: unknown) => b,
    });
    render(withEngine(<Dashboard />));
    fireEvent.click(await screen.findByRole("button", { name: /Pause all spending/ }));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && c.path === "/api/budgets")).toBe(true));
    expect(calls.find((c) => c.path === "/api/budgets")?.body).toMatchObject({ paused: true, total_usd: 10 });
  });
});

describe("Model Arena", () => {
  it("compares models and saves a star rating", async () => {
    const run = {
      id: "r1",
      prompt: "Say hi",
      results: [
        { slot: "local", label: "Qwen3-4B on this PC", ok: true, text: "Hi from local", latency_ms: 900, cost_usd: 0, input_tokens: 5, output_tokens: 4 },
        { slot: "groq", label: "Groq", ok: true, text: "Hello from Groq", latency_ms: 300, cost_usd: 0.0001, input_tokens: 5, output_tokens: 4 },
      ],
    };
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/settings": { currency: "USD", usd_to_inr: 84 },
      "GET /api/workers": { slots: [{ id: "groq", label: "Groq", provider: "groq", model: "llama", enabled: true, keys: [], key_names: [] }], guides: {}, budgets: {}, queue: [] },
      "GET /api/arena/runs": [],
      "POST /api/arena": run,
      "POST /api/arena/runs/r1/rate": { ok: true },
    });
    render(withEngine(<ModelArena />));
    fireEvent.change(await screen.findByLabelText("Prompt"), { target: { value: "Say hi" } });
    const compare = await screen.findByRole("button", { name: /Compare 2/ });
    fireEvent.click(compare);
    const results = await screen.findByTestId("arena-results");
    expect(within(results).getByText("Hello from Groq")).toBeTruthy();
    expect(calls.find((c) => c.path === "/api/arena")?.body).toMatchObject({ prompt: "Say hi", slots: ["local", "groq"] });
    fireEvent.click(within(results).getAllByRole("radio", { name: "4 stars" })[1]);
    await waitFor(() => expect(calls.find((c) => c.path === "/api/arena/runs/r1/rate")?.body).toEqual({ slot: "groq", score: 4 }));
  });
});

describe("MCP Hub", () => {
  it("adds the Telegram bot preset after its token is stored", async () => {
    let installed = false;
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/settings": { currency: "USD", usd_to_inr: 84 },
      "GET /api/mcp/catalog": [],
      "GET /api/mcp/servers": [],
      "GET /api/connectors/presets": () => [
        { name: "telegram", label: "Telegram bot", description: "Read and send messages as your bot.", installed, needs: ["TELEGRAM_BOT_TOKEN"], missing: [] },
      ],
      "POST /api/connectors/presets/telegram": () => {
        installed = true;
        return { name: "telegram" };
      },
    });
    render(withEngine(<MCPHub />));
    fireEvent.click(await screen.findByRole("button", { name: /Add Telegram bot/ }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/connectors/presets/telegram")).toBe(true));
    expect(await screen.findByText("Added")).toBeTruthy();
  });

  it("searches the offline vault", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/settings": { currency: "USD", usd_to_inr: 84 },
      "GET /api/mcp/catalog": [],
      "GET /api/mcp/servers": [],
      "GET /api/connectors/presets": [],
      "GET /api/rag": { sources: [], stats: { docs: 3, chunks: 9, needs_review: 0, fts5: true, indexing: null } },
      "POST /api/rag/search": [{ id: 1, page: null, text: "the launch is in March", path: "C:/docs/plan.md", name: "plan.md", method: "text", score: 1, snippet: "the launch is in March" }],
    });
    render(withEngine(<MCPHub />));
    fireEvent.click(await screen.findByRole("tab", { name: /Vault/ }));
    fireEvent.change(await screen.findByPlaceholderText(/lease/), { target: { value: "launch" } });
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    const hits = await screen.findByTestId("vault-hits");
    expect(within(hits).getByText("the launch is in March")).toBeTruthy();
    expect(calls.find((c) => c.path === "/api/rag/search")?.body).toMatchObject({ query: "launch" });
  });
});
