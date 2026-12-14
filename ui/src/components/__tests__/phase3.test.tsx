import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { CodePanel, timeAgo } from "../Playground/CodePanel";

afterEach(() => vi.unstubAllGlobals());

const PROJECT = { id: "p1", name: "Demo", root_path: "C:/code/demo", created_at: "", ponytail_mode: "full" };
const NOW = Date.now() / 1000;
const HISTORY = {
  git: true,
  commits: [
    { commit: "c".repeat(40), short: "ccccccc", time: NOW - 30, subject: "[sutra] Change greeting", by_sutra: true, stat: "1 file changed" },
    { commit: "b".repeat(40), short: "bbbbbbb", time: NOW - 7200, subject: "[sutra] baseline before AI edits", by_sutra: true, stat: "" },
  ],
};

function routes(extra = {}) {
  return {
    "GET /api/projects": [PROJECT],
    "GET /api/projects/p1/ponytail": { mode: "full", rules: "Engineering rules (Ponytail): ..." },
    "GET /api/projects/p1/history": HISTORY,
    "PUT /api/projects/p1/ponytail": (b: { mode: string }) => ({ mode: b.mode, rules: "" }),
    ...extra,
  };
}

describe("CodePanel", () => {
  it("formats commit times", () => {
    expect(timeAgo(NOW - 10, NOW)).toBe("just now");
    expect(timeAgo(NOW - 600, NOW)).toBe("10 min ago");
    expect(timeAgo(NOW - 3 * 86400, NOW)).toBe("3 d ago");
  });

  it("shows the Ponytail mode and changes it", async () => {
    const calls = mockEngine(routes());
    render(withEngine(<CodePanel />));
    const full = await screen.findByRole("radio", { name: "Full" });
    await waitFor(() => expect(full.getAttribute("aria-checked")).toBe("true"));
    fireEvent.click(screen.getByRole("radio", { name: "Ultra" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && (c.body as { mode: string }).mode === "ultra")).toBe(true));
    expect(screen.getByText(/blocks new packages/)).toBeTruthy();
  });

  it("lists history and restores an older snapshot", async () => {
    const calls = mockEngine(routes({ "POST /api/projects/p1/rollback": { commit: "d".repeat(40), saved: null, changed: true } }));
    render(withEngine(<CodePanel />));
    expect(await screen.findByText("Change greeting")).toBeTruthy();
    expect(screen.getByText("baseline before AI edits")).toBeTruthy();
    expect(screen.queryByLabelText("Restore ccccccc")).toBeNull(); // the newest snapshot is the current state
    fireEvent.click(screen.getByLabelText("Restore bbbbbbb"));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/projects/p1/rollback")).toBe(true));
    const post = calls.find((c) => c.path === "/api/projects/p1/rollback");
    expect(post?.body).toEqual({ commit: "b".repeat(40) });
  });

  it("runs the quality audit and refreshes history when a step finishes", async () => {
    const calls = mockEngine(routes({
      "GET /api/projects/p1/audit": {
        score: 62, files: 12, test_files: 0, lines: 900, counts: {},
        findings: [{ check: "eval", severity: "major", path: "app/x.py", line: 4, message: "eval", text: "app/x.py:4 eval/exec of dynamic code" }],
      },
    }));
    render(withEngine(<CodePanel />));
    fireEvent.click(await screen.findByRole("button", { name: /Run audit/ }));
    expect(await screen.findByText("62")).toBeTruthy();
    expect(screen.getByText("app/x.py:4 eval/exec of dynamic code")).toBeTruthy();
    const before = calls.filter((c) => c.path.endsWith("/history")).length;
    await act(async () => {
      FakeSocket.last?.emit({ type: "task.update", task_id: "t", event: "step", step_id: "s1", status: "completed" });
    });
    await waitFor(() => expect(calls.filter((c) => c.path.endsWith("/history")).length).toBeGreaterThan(before));
  });

  it("explains when git is missing", async () => {
    mockEngine(routes({ "GET /api/projects/p1/history": { git: false, commits: [] } }));
    render(withEngine(<CodePanel />));
    expect(await screen.findByText(/Git isn't installed yet/)).toBeTruthy();
  });
});
