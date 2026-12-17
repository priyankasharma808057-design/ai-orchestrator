import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AuroraPayload, Report } from "../../lib/aurora";
import { looksHinglish } from "../../lib/aurora";
import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { AuroraHUD, speechGate } from "../Aurora/AuroraHUD";
import { AuroraSettings, MemorySection } from "../Aurora/AuroraSettings";
import { ReportCard } from "../Aurora/ReportCard";
import { AssetsStep } from "../Setup/SetupWizard";

afterEach(() => vi.unstubAllGlobals());

function hello(settings: Record<string, unknown> = {}) {
  act(() => {
    FakeSocket.last?.emit({ type: "hello", version: "1", approvals: [], settings });
  });
}

const base: AuroraPayload = {
  session: "s1", state: "idle", title: "", tier: 0, chips: [], banner: null, input: false,
  pill: null, listen_ms: null, actions: [], result: null,
};

const REPORT: Report = {
  id: "r1",
  kind: "dispatch",
  status: "done",
  badge: { text: "Done", tone: "success" },
  title: "Added a dark mode toggle",
  bullets: ["Header has a toggle now", "Saved the choice in localStorage"],
  spoken_brief: "Dark mode toggle added.",
  chips: [],
  details: {
    sections: [
      { type: "diff", revert: true, files: [{ path: "src/Header.tsx", patch: "@@ -1 +1 @@\n-old\n+new", added: 1, removed: 1 }] },
      { type: "citations", items: [{ title: "MDN", url: "https://developer.mozilla.org/", snippet: "prefers-color-scheme" }] },
    ],
  },
  created: 0,
};

describe("speech gate", () => {
  it("ends an utterance after a pause and gives up when nothing is said", () => {
    let t = 0;
    let lvl = 0;
    const gate = speechGate(() => lvl, 2500, () => t);
    expect(gate()).toBe("wait");
    t = 500;
    lvl = 0.5;
    expect(gate()).toBe("wait");
    t = 900;
    lvl = 0;
    expect(gate()).toBe("wait");
    t = 2100;
    expect(gate()).toBe("speech_done");

    const quiet = speechGate(() => 0, 2500, () => t);
    t += 2600;
    expect(quiet()).toBe("no_speech");
  });

  it("spots Hinglish so lane chips can answer in the same style", () => {
    expect(looksHinglish("aaj ka mail dikhao")).toBe(true);
    expect(looksHinglish("show today's mail")).toBe(false);
    expect(looksHinglish("मेरा कैलेंडर")).toBe(true);
  });
});

describe("Aurora HUD", () => {
  it("asks which person with numbered chips, then holds a Send/Cancel pill", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "POST /api/aurora/route": {
        ...base,
        state: "choose",
        title: "Which Rahul?",
        input: true,
        chips: [
          { id: "1", label: "Rahul Sharma", sub: "+91 •••• 3210" },
          { id: "2", label: "Rahul Verma", sub: "+91 •••• 7788" },
        ],
      },
      "POST /api/aurora/event": (body: unknown) => {
        const b = body as { kind: string };
        if (b.kind === "pick")
          return { ...base, state: "confirm", title: "Send to Rahul Verma?", pill: { seconds: 2, send: "Send", cancel: "Cancel", preview: "kal milte hain" } };
        return { ...base, state: "success", title: "Sent to Rahul Verma", result: { status: "done", spoken_brief: "Sent." } };
      },
    });
    render(withEngine(<AuroraHUD />));
    hello();
    fireEvent.click(screen.getByLabelText("Type instead"));
    fireEvent.change(screen.getByLabelText("Message to Sutra"), { target: { value: "Rahul ko bolo kal milte hain" } });
    fireEvent.submit(screen.getByLabelText("Message to Sutra").closest("form")!);

    expect(await screen.findByText("Which Rahul?")).toBeTruthy();
    expect(screen.getByText(/2 number wala/)).toBeTruthy();
    fireEvent.click(screen.getByRole("option", { name: /Rahul Verma/ }));

    expect(await screen.findByText(/"kal milte hain"/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Send/ }));
    await waitFor(() => expect(screen.getByTestId("aurora-title").textContent).toBe("Sent to Rahul Verma"));

    const route = calls.find((c) => c.path === "/api/aurora/route");
    expect(route?.body).toEqual({ text: "Rahul ko bolo kal milte hain", session: null, via_voice: false });
    const events = calls.filter((c) => c.path === "/api/aurora/event").map((c) => c.body);
    expect(events).toEqual([
      { session: "s1", kind: "pick", value: "2" },
      { session: "s1", kind: "send", value: "" },
    ]);
  });

  it("shows the light red banner when it needs your message", async () => {
    mockEngine({
      "GET /api/projects": [],
      "POST /api/aurora/route": { ...base, state: "needs_input", title: "Message for Rahul", banner: "Please type or speak your message", input: true },
    });
    render(withEngine(<AuroraHUD />));
    hello();
    fireEvent.click(screen.getByLabelText("Type instead"));
    fireEvent.change(screen.getByLabelText("Message to Sutra"), { target: { value: "message Rahul" } });
    fireEvent.submit(screen.getByLabelText("Message to Sutra").closest("form")!);
    expect((await screen.findByRole("alert")).textContent).toBe("Please type or speak your message");
  });

  it("opens the hover-board when a Guider run it started finishes", async () => {
    mockEngine({
      "GET /api/projects": [],
      "POST /api/aurora/route": { ...base, session: "t9", state: "processing", title: "Working on it", tier: 2 },
    });
    render(withEngine(<AuroraHUD />));
    hello();
    fireEvent.click(screen.getByLabelText("Type instead"));
    fireEvent.change(screen.getByLabelText("Message to Sutra"), { target: { value: "add a dark mode toggle" } });
    fireEvent.submit(screen.getByLabelText("Message to Sutra").closest("form")!);
    await screen.findByText("Working on it");

    // A result for someone else's session is ignored.
    act(() => FakeSocket.last?.emit({ type: "aurora.result", ...base, session: "other", state: "success", title: "Nope", result: REPORT }));
    expect(screen.queryByText("Added a dark mode toggle")).toBeNull();

    act(() => FakeSocket.last?.emit({ type: "aurora.result", ...base, session: "t9", state: "success", title: "Done", tier: 2, result: REPORT }));
    expect(await screen.findByText("Added a dark mode toggle")).toBeTruthy();
    expect(screen.getByText("Header has a toggle now")).toBeTruthy();
  });
});

describe("report card", () => {
  it("opens the drawer, reverts the edits and collapses on Esc", async () => {
    const onRevert = vi.fn(async () => {});
    render(<ReportCard report={REPORT} onChip={() => {}} onRevert={onRevert} onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /Details/ }));
    expect(screen.getByTestId("report-drawer")).toBeTruthy();
    expect(screen.getByText("src/Header.tsx")).toBeTruthy();
    expect(screen.getByText("+new")).toBeTruthy();
    expect(screen.getByText("MDN")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Revert/ }));
    await waitFor(() => expect(onRevert).toHaveBeenCalledWith("r1"));
    expect(await screen.findByText(/back as they were/)).toBeTruthy();

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("report-drawer")).toBeNull());
  });
});

describe("Aurora settings", () => {
  it("turns the memory text into editable cards", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/memories": { text: "", memories: [] },
      "POST /api/memories/text": {
        method: "local",
        memories: [
          { id: "m1", category: "style", rule_text: "Reply in Hinglish to friends", enabled: true, source: "text", updated_at: "1" },
          { id: "m2", category: "stack", rule_text: "Uses React and FastAPI", enabled: true, source: "text", updated_at: "1" },
        ],
      },
      "PATCH /api/memories/m1": { id: "m1", category: "style", rule_text: "Reply in Hinglish to friends", enabled: false, source: "text", updated_at: "2" },
      "DELETE /api/memories/m2": { deleted: "m2" },
    });
    render(withEngine(<MemorySection />));
    fireEvent.change(await screen.findByLabelText("About you"), { target: { value: "I reply in Hinglish to friends. I use React and FastAPI." } });
    fireEvent.click(screen.getByRole("button", { name: /Save and extract/ }));
    expect(await screen.findAllByTestId("memory-card")).toHaveLength(2);

    fireEvent.click(screen.getByRole("switch", { name: "Use: Reply in Hinglish to friends" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/memories/m1" && (c.body as { enabled: boolean }).enabled === false)).toBe(true));
    fireEvent.click(screen.getByLabelText("Delete: Uses React and FastAPI"));
    await waitFor(() => expect(screen.getAllByTestId("memory-card")).toHaveLength(1));
  });

  it("shows the governor profile and saves the hotkey target", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/governor": {
        profile: { name: "balanced", quant: "Q4_K_M", ctx_size: 3072, cache_type: null, gpu_layers: null, flash_attn: "auto", whisper_model: "small-q5_1", unload_seconds: 45, threads: 6, reason: "16 GB RAM, no large GPU." },
        automatic: { name: "balanced", reason: "" },
        available_ram_mb: 9000,
        local_llm_allowed: true,
        local_llm_reason: "",
        setting: "auto",
      },
      "GET /api/voice/output": { mode: "auto", piper: null, backend: "winrt", voices: {}, selected: { hi: "hi_IN-pratham-medium", en: "en_US-ryan-medium" }, profile: "balanced" },
      "GET /api/workers": { slots: [], guides: { primary: null, secondary: null }, budgets: {}, queue: [] },
      "GET /api/aurora/apps": { apps: 42, bytes: 1000 },
      "GET /api/memories": { text: "", memories: [] },
      "GET /api/contacts": [],
      "GET /api/google": { configured: false, services: [] },
      "GET /api/mcp/servers": [],
      "GET /api/mcp/cached": [],
      "PUT /api/settings": (b: unknown) => ({ ...SETTINGS, ...(b as object) }),
    });
    const SETTINGS = {
      performance_profile: "auto", skip_local_llm: false, hotkey_target: "aurora", voice_reply_mode: "auto",
      voice_hi: "hi_IN-pratham-medium", voice_en: "en_US-ryan-medium", guider_slot: "", worker_fast_slot: "",
      worker_deep_slot: "", worker_fallback_slot: "", search_provider: "auto", aurora_project: "", mcp_idle_seconds: 45,
    };
    render(withEngine(<AuroraSettings />));
    hello(SETTINGS);
    const card = await screen.findByTestId("profile-card");
    expect(card.textContent).toContain("Sutra AI (Balanced)");
    expect(card.textContent).not.toMatch(/qwen/i);
    expect(card.textContent).toContain("45 s idle");
    expect(await screen.findByText("42 apps in the index")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Hotkey opens"), { target: { value: "quickbar" } });
    await waitFor(() => expect(calls.some((c) => c.path === "/api/settings" && (c.body as { hotkey_target?: string }).hotkey_target === "quickbar")).toBe(true));
  });
});

describe("setup wizard assets step", () => {
  it("lists the files for this PC and lets you skip the local model", async () => {
    const plan = (skip: boolean) => ({
      assets: [
        { id: "whisper-cli", label: "Speech to text engine (whisper.cpp)", group: "stt", size_mb: 4, partial_mb: 0, installed: true, required: true, removable: false, note: "" },
        { id: "voice:hi_IN-pratham-medium", label: "Pratham (Hindi)", group: "voice", size_mb: 63, partial_mb: 0, installed: false, required: false, removable: false, note: "Default voice" },
        ...(skip ? [] : [{ id: "llm", label: "Sutra AI Core, Sutra AI (Balanced)", group: "llm", size_mb: 2382, partial_mb: 300, installed: false, required: true, removable: false, note: "" }]),
      ],
      recommended: skip ? ["voice:hi_IN-pratham-medium"] : ["voice:hi_IN-pratham-medium", "llm"],
      running: null,
      installing: false,
      skip_local_llm: skip,
      download_mb: skip ? 63 : 2145,
    });
    let skip = false;
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/assets": () => plan(skip),
      "PUT /api/settings": (b: unknown) => {
        skip = Boolean((b as { skip_local_llm: boolean }).skip_local_llm);
        return { skip_local_llm: skip };
      },
      "POST /api/assets/install": { started: ["voice:hi_IN-pratham-medium"] },
    });
    render(withEngine(<AssetsStep />));
    expect(await screen.findByText("Download 2145 MB")).toBeTruthy();
    expect(screen.getByText("300 MB so far")).toBeTruthy();
    fireEvent.click(screen.getByRole("switch", { name: "Skip Local LLM" }));
    expect(await screen.findByText("Download 63 MB")).toBeTruthy();
    expect(screen.queryByText(/Sutra AI Core, Sutra AI/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Download 63 MB/ }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/assets/install")).toBe(true));
  });
});
