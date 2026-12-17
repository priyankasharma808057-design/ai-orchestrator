import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { CATEGORIES, SettingsPage } from "../Settings/SettingsPage";
import { FirstRunScreen } from "../Setup/FirstRunScreen";
import { Appearance, resolvedTheme } from "../Shell/Appearance";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function hello(settings: Record<string, unknown> = {}) {
  act(() => {
    FakeSocket.last?.emit({ type: "hello", version: "1", approvals: [], settings });
  });
}

function emit(msg: unknown) {
  act(() => {
    FakeSocket.last?.emit(msg);
  });
}

const SETTINGS = {
  theme: "dark", accent_color: "#e2a84b", font_scale: 1, ui_density: "comfortable", animations: "full",
  llm_temperature: 0.2, response_style: "balanced", speech_rate: 1, mic_device_id: "", llm_ctx_size: 0,
  llm_cooldown_seconds: 0, llm_gpu_layers: "auto", performance_profile: "auto", skip_local_llm: false,
  setup_complete: false,
};

const COMPONENTS = [
  { id: "core", label: "Sutra AI Core", installed: true, detail: "sutra-ai-q4_k_m.gguf", required: true },
  { id: "voice_output", label: "Voice Engine", installed: false, detail: "Piper and the English and Hindi voices", required: true },
];

function deps(overrides = {}) {
  return {
    manifest_configured: false, manifest_key: "MANIFEST_URL", manifest_file: "engine/core/app_config.py", source: "builtin",
    components: COMPONENTS, ready: false, running: false, progress: null, data_dir: "C:/Sutra",
    storage: [{ id: "models", label: "Models", path: "C:/Sutra/models", mb: 2400 }], verified_at: null, ...overrides,
  };
}

describe("first-run screen", () => {
  it("shows only the logo and two buttons, then installs with a progress bar", async () => {
    const calls = mockEngine({ "POST /api/dependencies/install": { started: true } });
    const onReady = vi.fn();
    render(withEngine(<FirstRunScreen status={deps() as never} onReady={onReady} />));
    const screenEl = screen.getByTestId("first-run");
    expect(within(screenEl).getByAltText("Sutra AI")).toBeTruthy();
    expect(within(screenEl).getAllByRole("button").map((b) => b.textContent)).toEqual(["Install Dependencies", "Quit"]);
    expect(within(screenEl).queryByRole("combobox")).toBeNull();

    fireEvent.click(screen.getByText("Install Dependencies"));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/dependencies/install")).toBe(true));
    emit({ type: "deps.progress", step: "Installing Voice Engine", file: "hi_IN-pratham-medium.onnx", percent: 42, status: "downloading" });
    expect((await screen.findByTestId("first-run-step")).textContent).toBe("Installing Voice Engine…");
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("42");
    expect(screen.queryByText("Install Dependencies")).toBeNull();

    vi.useFakeTimers();
    emit({ type: "deps.done", ok: true, error: null, cancelled: false, status: deps({ ready: true }) });
    act(() => vi.advanceTimersByTime(1000));
    vi.useRealTimers();
    expect(onReady).toHaveBeenCalled();
    expect(document.body.textContent).not.toMatch(/qwen/i);
  });

  it("shows the error and offers to try again", async () => {
    mockEngine({ "POST /api/dependencies/install": { started: true } });
    render(withEngine(<FirstRunScreen status={deps() as never} onReady={() => {}} />));
    fireEvent.click(screen.getByText("Install Dependencies"));
    await act(async () => {});
    emit({ type: "deps.done", ok: false, error: "The download stopped.", cancelled: false, status: deps() });
    expect((await screen.findByRole("alert")).textContent).toBe("The download stopped.");
    expect(screen.getByText("Try again")).toBeTruthy();
  });

  it("quits the app", () => {
    mockEngine({});
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    render(withEngine(<FirstRunScreen status={deps() as never} onReady={() => {}} />));
    fireEvent.click(screen.getByText("Quit"));
    expect(close).toHaveBeenCalled();
  });
});

describe("settings categories", () => {
  function routes() {
    return {
      "GET /api/workers": { slots: [], guides: { primary: "", secondary: "" }, budgets: { paused: false, total_usd: null, tags: {} }, queue: [] },
      "GET /api/llm": { available: true, reason: "ready", running: false },
      "GET /api/dependencies": deps(),
      "POST /api/dependencies/verify": { ok: false, problems: ["Voice Engine is missing."], status: deps() },
      "PUT /api/settings": (b: unknown) => ({ ...SETTINGS, ...(b as object) }),
    };
  }

  it("lists the five main categories first and shows one at a time", async () => {
    mockEngine(routes());
    render(withEngine(<SettingsPage onRepair={() => {}} />));
    hello(SETTINGS);
    const tabs = screen.getAllByRole("tab").map((t) => t.textContent);
    expect(tabs.slice(0, 5)).toEqual(["Appearance", "Sutra AI Engine", "Voice & Speech", "Wake Word", "Dependencies & Storage"]);
    expect(CATEGORIES.length).toBe(tabs.length);
    expect(screen.getByRole("tab", { name: "Appearance" }).getAttribute("aria-selected")).toBe("true");
    expect(await screen.findByText("Theme and colour")).toBeTruthy();
    expect(screen.queryByText("Installed components")).toBeNull();

    fireEvent.click(screen.getByRole("tab", { name: "Dependencies & Storage" }));
    expect(await screen.findByText("Installed components")).toBeTruthy();
    await waitFor(() => expect(screen.queryByText("Theme and colour")).toBeNull());
    expect(await screen.findByText(/set MANIFEST_URL in engine\/core\/app_config\.py/)).toBeTruthy();
    fireEvent.click(screen.getByText("Re-verify"));
    expect((await screen.findByRole("alert")).textContent).toBe("Voice Engine is missing.");
  });

  it("saves appearance choices", async () => {
    const calls = mockEngine(routes());
    render(withEngine(<SettingsPage onRepair={() => {}} />));
    hello(SETTINGS);
    fireEvent.click(await screen.findByRole("radio", { name: "Light" }));
    fireEvent.click(screen.getByRole("radio", { name: "Teal" }));
    fireEvent.click(screen.getByRole("radio", { name: "Compact" }));
    fireEvent.change(screen.getByLabelText("Font size"), { target: { value: "1.1" } });
    fireEvent.blur(screen.getByLabelText("Font size"));
    await waitFor(() => {
      const bodies = calls.filter((c) => c.path === "/api/settings").map((c) => c.body);
      expect(bodies).toEqual(
        expect.arrayContaining([{ theme: "light" }, { accent_color: "#3fb8af" }, { ui_density: "compact" }, { font_scale: 1.1 }]),
      );
    });
  });

  it("names the model only as Sutra AI", async () => {
    mockEngine({
      ...routes(),
      "GET /api/governor": {
        profile: { name: "performance", quant: "Q5_K_M", ctx_size: 4096, cache_type: null, gpu_layers: 99, flash_attn: "on", whisper_model: "small-q5_1", unload_seconds: 60, threads: 8, reason: "32 GB RAM." },
        automatic: { name: "performance", reason: "" }, available_ram_mb: 20000, local_llm_allowed: true, local_llm_reason: "",
      },
    });
    render(withEngine(<SettingsPage onRepair={() => {}} initial="engine" />));
    hello(SETTINGS);
    expect((await screen.findByTestId("profile-card")).textContent).toContain("Sutra AI (High Quality)");
    const options = Array.from((screen.getByLabelText("Performance profile") as HTMLSelectElement).options).map((o) => o.textContent);
    expect(options.slice(1)).toEqual(["Sutra AI (Lite)", "Sutra AI (Balanced)", "Sutra AI (High Quality)"]);
    expect(document.body.textContent).not.toMatch(/qwen/i);
  });
});

describe("appearance", () => {
  it("follows the system theme only when asked", () => {
    expect(resolvedTheme("dark", true)).toBe("dark");
    expect(resolvedTheme("system", true)).toBe("light");
    expect(resolvedTheme("system", false)).toBe("dark");
    expect(resolvedTheme(undefined, true)).toBe("dark");
  });

  it("applies theme, accent, density, font size and motion to the page", () => {
    mockEngine({});
    render(withEngine(<Appearance>x</Appearance>));
    hello({ ...SETTINGS, theme: "light", accent_color: "#4f8ff7", ui_density: "spacious", font_scale: 1.15, animations: "off" });
    const root = document.documentElement;
    expect(root.dataset.theme).toBe("light");
    expect(root.dataset.density).toBe("spacious");
    expect(root.dataset.motion).toBe("off");
    expect(root.style.getPropertyValue("--color-accent")).toBe("#4f8ff7");
    expect(root.style.getPropertyValue("--ui-zoom")).toBe("1.15");
  });
});
