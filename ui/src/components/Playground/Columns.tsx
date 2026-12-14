import { useCallback, useRef, useState, type ReactNode } from "react";

const KEY = "orchestrator.playground-columns";
const MIN = 18;

/** Three resizable columns with draggable dividers; widths persist between launches. */
export function Columns({ left, center, right }: { left: ReactNode; center: ReactNode; right: ReactNode }) {
  const box = useRef<HTMLDivElement>(null);
  const [[l, r], setWidths] = useState<[number, number]>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(KEY) ?? "");
      if (Array.isArray(saved) && saved.length === 2) return saved as [number, number];
    } catch {
      /* first launch */
    }
    return [30, 28];
  });

  const startDrag = useCallback((side: "left" | "right") => (e: React.PointerEvent) => {
    e.preventDefault();
    const el = box.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const move = (ev: PointerEvent) => {
      const pct = ((ev.clientX - rect.left) / rect.width) * 100;
      setWidths(([cl, cr]) => {
        const next: [number, number] =
          side === "left"
            ? [Math.min(Math.max(pct, MIN), 100 - cr - MIN), cr]
            : [cl, Math.min(Math.max(100 - pct, MIN), 100 - cl - MIN)];
        localStorage.setItem(KEY, JSON.stringify(next));
        return next;
      });
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      document.body.style.cursor = "";
    };
    document.body.style.cursor = "col-resize";
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  }, []);

  const divider = (side: "left" | "right") => (
    <div
      role="separator"
      aria-orientation="vertical"
      onPointerDown={startDrag(side)}
      className="group relative w-px shrink-0 cursor-col-resize bg-line"
    >
      <div className="absolute inset-y-0 -left-1.5 -right-1.5 transition-colors group-hover:bg-accent/25" />
    </div>
  );

  return (
    <div ref={box} className="flex h-full min-w-0">
      <section style={{ width: `${l}%` }} className="flex min-w-0 flex-col bg-card/40">
        {left}
      </section>
      {divider("left")}
      <section className="flex min-w-0 flex-1 flex-col">{center}</section>
      {divider("right")}
      <section style={{ width: `${r}%` }} className="flex min-w-0 flex-col bg-card/40">
        {right}
      </section>
    </div>
  );
}
