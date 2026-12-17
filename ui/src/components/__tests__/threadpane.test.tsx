import { render } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { mockEngine, withEngine } from "../../test/harness";
import { ThreadPane } from "../Playground/ThreadPane";

const original = Element.prototype.scrollIntoView;
afterEach(() => {
  Element.prototype.scrollIntoView = original;
  vi.unstubAllGlobals();
});

describe("ThreadPane", () => {
  it("mounts and unmounts under StrictMode when scrollIntoView returns a Promise", () => {
    // WebView2 (recent Chromium) returns a Promise from scrollIntoView.
    const scroll = vi.fn(() => Promise.resolve());
    Element.prototype.scrollIntoView = scroll as unknown as typeof Element.prototype.scrollIntoView;
    mockEngine({ "GET /api/projects": [] });
    const { unmount } = render(<StrictMode>{withEngine(<ThreadPane onOpen={() => {}} />)}</StrictMode>);
    expect(scroll).toHaveBeenCalled();
    expect(() => unmount()).not.toThrow();
  });
});
