import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { EngineClient } from "../../lib/api";
import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { TaskCard, formatCost } from "../Playground/TaskCard";
import { SettingsPage, nextKeyName } from "../Settings/SettingsPage";
import { RequirementRow, SetupWizard, percentOf } from "../Setup/SetupWizard";

afterEach(() => vi.unstubAllGlobals());

const HW = { physical_cores: 8, logical_cores: 16, total_ram_mb: 16384, available_ram_mb: 8000, gpus: [], free_vram_mb: 0 };

function setupState(overrides = {}) {
  return {
    requirements: [
      { id: "webview2", label: "WebView2 runtime", status: "ok", detail: "121.0", required: true },
      { id: "model", label: "Local Watchdog model", status: "missing", detail: "2.0 GB to download", required: true },
    ],
    ready: false,
    missing: ["model"],
    installing: false,
    setup_complete: false,
    llm_url: "https://huggingface.co/x/resolve/main/m.gguf",
    hardware: HW,
    platform: "windows",
    ...overrides,
  };
}

describe("helpers", () => {
  it("formats costs in USD and INR", () => {
    expect(formatCost(1.5, "USD", 83)).toBe("$1.50");
    expect(formatCost(0.0012, "USD", 83)).toBe("$0.0012");
    expect(formatCost(2, "INR", 80)).toBe("₹160.00");
  });

  it("names new keys without clashing", () => {
    expect(nextKeyName("openai", [])).toBe("OPENAI_KEY_1");
    expect(nextKeyName("openai", ["OPENAI_KEY_1", "OPENAI_KEY_2"])).toBe("OPENAI_KEY_3");
  });

  it("reads download percent", () => {
    expect(percentOf(undefined)).toBeNull();
    expect(percentOf({ id: "m", status: "downloading", message: "", download: { percent: 140 } as never })).toBe(100);
  });

  it("sends the token on every request and in the socket subprotocol", async () => {
    const calls = mockEngine({ "GET /api/system": { version: "x" } });
    const client = new EngineClient(5555, "tok");
    await client.system();
    const init = (fetch as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls[0][1];
    expect((init.headers as Record<string, string>)["X-Sutra-Token"]).toBe("tok");
    expect(client.wsProtocols).toEqual(["sutra.v1", "token.tok"]);
    expect(calls[0].path).toBe("/api/system");
  });
});

describe("SetupWizard", () => {
  it("lists requirements and installs the missing ones", async () => {
    let installing = false;
    const calls = mockEngine({
      "GET /api/setup": () => setupState({ installing }),
      "POST /api/setup/install": () => {
        installing = true;
        return { started: ["model"] };
      },
      "POST /api/setup/complete": setupState({ setup_complete: true }),
    });
    const onClose = vi.fn();
    render(withEngine(<SetupWizard onClose={onClose} />));
    expect(await screen.findByText("Local Watchdog model")).toBeTruthy();
    expect(screen.getByText("8 cores")).toBeTruthy();
    // The looping Sutra emblem sits directly above the model's row (and its download bar).
    const loader = screen.getByTestId("sutra-loader");
    const modelRow = screen.getByTestId("req-model");
    expect(loader.closest("li")?.nextElementSibling).toBe(modelRow);
    expect(screen.getByRole("dialog").className).toContain("sutra-obsidian");
    fireEvent.click(screen.getByText("Install 1 missing"));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/setup/install")).toBe(true));
    expect(await screen.findByText("Cancel")).toBeTruthy();
  });

  it("shows live download progress from engine events", async () => {
    mockEngine({ "GET /api/setup": setupState() });
    render(withEngine(<SetupWizard onClose={() => {}} />));
    await screen.findByText("Local Watchdog model");
    await waitFor(() => expect(FakeSocket.last).toBeTruthy());
    act(() =>
      FakeSocket.last!.emit({
        type: "setup.progress",
        id: "model",
        status: "downloading",
        message: "Downloading m.gguf",
        download: { id: "model", downloaded: 512 * 1024 * 1024, total: 2048 * 1024 * 1024, percent: 25, speed_mbps: 12.5, status: "downloading", resumed_from: 0, error: null },
      }),
    );
    expect(await screen.findByText("Downloading m.gguf")).toBeTruthy();
    expect(screen.getByText(/25.0%/)).toBeTruthy();
    expect(screen.getByText("12.5 MB/s")).toBeTruthy();
  });

  it("can be skipped, which marks setup complete", async () => {
    const calls = mockEngine({ "GET /api/setup": setupState(), "POST /api/setup/complete": setupState() });
    const onClose = vi.fn();
    render(withEngine(<SetupWizard onClose={onClose} />));
    fireEvent.click(await screen.findByText("Skip for now"));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(calls.some((c) => c.path === "/api/setup/complete")).toBe(true);
  });

  it("renders a failed row", () => {
    render(<RequirementRow req={{ id: "git", label: "Git", status: "error", detail: "bad", required: true }} progress={{ id: "git", status: "error", message: "Download failed" }} />);
    expect(screen.getByText("failed")).toBeTruthy();
    expect(screen.getByText("Download failed")).toBeTruthy();
  });
});

const WORKERS = {
  slots: [
    {
      id: "g", label: "Claude", provider: "anthropic", model: "claude-x", base_url: null, key_names: ["ANTHROPIC_KEY_1"],
      tier: "frontier", budget_usd: 5, enabled: true, spent_usd: 1.25,
      keys: [{ name: "ANTHROPIC_KEY_1", stored: true, cooling_for: 0, rejected: null }],
    },
  ],
  guides: { primary: "g", secondary: null },
  budgets: { total_usd: null, paused: false, tags: {} },
  queue: [],
};

describe("SettingsPage", () => {
  function routes(extra = {}) {
    return {
      "GET /api/workers": WORKERS,
      "GET /api/providers": { anthropic: { label: "Anthropic Claude", base_url: "", needs_key: true }, ollama: { label: "Ollama (local)", base_url: "", needs_key: false } },
      "GET /api/vault": { backend: "dpapi", names: ["ANTHROPIC_KEY_1"] },
      "GET /api/llm": { available: false, reason: "Sutra AI Core is not downloaded yet", running: false },
      "PUT /api/budgets": (b: unknown) => b,
      "PUT /api/workers": WORKERS,
      "PUT /api/vault/ANTHROPIC_KEY_2": { ok: true },
      ...extra,
    };
  }

  it("shows workers with spend and the guide choice", async () => {
    mockEngine(routes());
    render(withEngine(<SettingsPage onRepair={() => {}} initial="workers" />));
    expect(await screen.findByTestId("slot-g")).toBeTruthy();
    expect(screen.getByText(/\$1\.2500 of \$5/)).toBeTruthy();
    expect((screen.getByLabelText("Primary Guide") as HTMLSelectElement).value).toBe("g");
    fireEvent.click(screen.getByRole("tab", { name: /Sutra AI Engine/ }));
    expect(await screen.findByText("Sutra AI Core is not downloaded yet")).toBeTruthy();
  });

  it("flips the spending kill switch", async () => {
    const calls = mockEngine(routes());
    render(withEngine(<SettingsPage onRepair={() => {}} initial="workers" />));
    fireEvent.click(await screen.findByText("Pause all spending"));
    await waitFor(() => expect(calls.find((c) => c.path === "/api/budgets")?.body).toMatchObject({ paused: true }));
  });

  it("stores a new key in the vault before saving the slot", async () => {
    const calls = mockEngine(routes());
    render(withEngine(<SettingsPage onRepair={() => {}} initial="workers" />));
    fireEvent.click(await screen.findByText("Edit"));
    fireEvent.change(screen.getByLabelText(/Add another API key/), { target: { value: "sk-new" } });
    fireEvent.click(screen.getByText("Save worker"));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && c.path === "/api/workers")).toBe(true));
    const vaultCall = calls.findIndex((c) => c.path === "/api/vault/ANTHROPIC_KEY_2");
    const saveCall = calls.findIndex((c) => c.method === "PUT" && c.path === "/api/workers");
    expect(vaultCall).toBeGreaterThan(-1);
    expect(vaultCall).toBeLessThan(saveCall);
    expect((calls[saveCall].body as { slots: { key_names: string[] }[] }).slots[0].key_names).toEqual(["ANTHROPIC_KEY_1", "ANTHROPIC_KEY_2"]);
  });
});

describe("TaskCard", () => {
  const detail = (status: string, stepStatus: string) => ({
    task: { id: "t1", project_id: "p", project_tag: "Client A", prompt: "x", status, primary_guide: "g", secondary_guide: null, total_tokens: 1200, total_cost_usd: 0.5, created_at: "", updated_at: "" },
    plan: { summary: "Add a dark mode toggle", steps: [], parallel: false, guide_slot: "g" },
    steps: [
      { task_id: "t1", step_id: "s1", step_index: 0, title: "Add toggle", kind: "edit", complexity: "low", depends_on: [], worker_slot: "w", status: stepStatus, attempts: 2, result: stepStatus === "completed" ? { summary: "Toggle added", diff: "+x" } : null },
    ],
    checkpoints: [],
  });

  it("follows the task live and asks for input when stuck", async () => {
    let current = detail("running", "running");
    const calls = mockEngine({
      "GET /api/tasks/t1": () => current,
      "POST /api/tasks/t1/answer": { resumed: true },
    });
    render(withEngine(<TaskCard taskId="t1" onOpenDiff={() => {}} />));
    expect(await screen.findByText("Add a dark mode toggle")).toBeTruthy();
    expect(screen.getByText("Working")).toBeTruthy();
    expect(screen.getByText(/Client A · 1,200 tokens · \$0\.50/)).toBeTruthy();

    await waitFor(() => expect(FakeSocket.last).toBeTruthy());
    act(() => FakeSocket.last!.emit({ type: "usage", task_id: "t1", slot: "w", role: "worker", provider: "x", model: "y", input_tokens: 100, output_tokens: 0, cost_usd: 0.25, latency_ms: 5 }));
    expect(await screen.findByText(/1,300 tokens · \$0\.75/)).toBeTruthy();

    current = detail("awaiting_input", "awaiting_input");
    act(() => FakeSocket.last!.emit({ type: "task.update", task_id: "t1", event: "status", status: "awaiting_input", question: "Which colour?" }));
    expect(await screen.findByText("Which colour?")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Your answer"), { target: { value: "Indigo" } });
    fireEvent.click(screen.getByText("Continue"));
    await waitFor(() => expect(calls.find((c) => c.path === "/api/tasks/t1/answer")?.body).toEqual({ step_id: "s1", text: "Indigo" }));
  });

  it("opens a finished step's diff", async () => {
    mockEngine({ "GET /api/tasks/t1": detail("completed", "completed") });
    const open = vi.fn();
    render(withEngine(<TaskCard taskId="t1" onOpenDiff={open} />));
    fireEvent.click(await screen.findByText("diff"));
    expect(open).toHaveBeenCalledWith("Add toggle.diff", "+x");
    expect(screen.getByText("Done")).toBeTruthy();
  });
});
