import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";

import { desktop } from "../../lib/desktop";

interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

export function normalizeBox(ax: number, ay: number, bx: number, by: number): Box {
  return { x: Math.min(ax, bx), y: Math.min(ay, by), w: Math.abs(bx - ax), h: Math.abs(by - ay) };
}

/** Full-screen overlay: drag a box over the part of the screen to read. Esc cancels. */
export function CaptureOverlay() {
  const start = useRef<{ x: number; y: number } | null>(null);
  const [box, setBox] = useState<Box | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    // The overlay is transparent: drop the app's page background for this window.
    document.documentElement.classList.add("overlay-window");
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") void desktop.cancelCapture();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const down = (e: ReactPointerEvent) => {
    if (busy) return;
    (e.target as Element).setPointerCapture?.(e.pointerId);
    start.current = { x: e.clientX, y: e.clientY };
    setBox({ x: e.clientX, y: e.clientY, w: 0, h: 0 });
    setError(null);
  };
  const move = (e: ReactPointerEvent) => {
    if (start.current) setBox(normalizeBox(start.current.x, start.current.y, e.clientX, e.clientY));
  };
  const up = async (e: ReactPointerEvent) => {
    if (!start.current) return;
    const b = normalizeBox(start.current.x, start.current.y, e.clientX, e.clientY);
    start.current = null;
    if (b.w < 6 || b.h < 6) {
      setBox(null);
      return;
    }
    setBusy(true);
    try {
      await desktop.captureRegion(b.x, b.y, b.w, b.h);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
      setBox(null);
    }
  };

  return (
    <div
      className="fixed inset-0 cursor-crosshair select-none"
      style={{ background: box ? "transparent" : "rgb(0 0 0 / 0.38)" }}
      onPointerDown={down}
      onPointerMove={move}
      onPointerUp={(e) => void up(e)}
      data-testid="capture-overlay"
    >
      <div className="pointer-events-none absolute top-6 left-1/2 -translate-x-1/2 rounded-full border border-line-strong bg-[#121316]/92 px-4 py-2 text-[13px] shadow-lg">
        {error ?? "Drag over the part of the screen Sutra should read. Esc cancels."}
      </div>
      {box && (
        <div
          className="pointer-events-none absolute rounded-[3px] border border-accent"
          style={{ left: box.x, top: box.y, width: box.w, height: box.h, boxShadow: "0 0 0 9999px rgb(0 0 0 / 0.38)" }}
        >
          <span className="absolute -top-6 left-0 rounded bg-accent px-1.5 py-0.5 font-mono text-[11px] text-[#17120a]">
            {Math.round(box.w)} × {Math.round(box.h)}
          </span>
        </div>
      )}
    </div>
  );
}
