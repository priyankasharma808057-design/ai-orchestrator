import { useState, type ReactNode } from "react";

import { cx } from "../ui";

/** Shared Settings building blocks: one hairline card per group, aligned rows and controls. */

export const inputCls =
  "h-8 w-full rounded-lg border border-line bg-raised px-2 text-[13px] outline-none focus:border-accent disabled:opacity-50";

/** A settings card: rounded 16px, a 1px hairline border, a clipped inset divider under the title. */
export function Section({ title, body, children }: { title: string; body?: ReactNode; children: ReactNode }) {
  return (
    <section className="overflow-hidden rounded-2xl border border-line bg-card">
      <div className="px-5 pt-4 pb-3">
        <h2 className="text-[13.5px] font-semibold">{title}</h2>
        {body && <p className="mt-0.5 text-[12px] leading-relaxed text-muted">{body}</p>}
      </div>
      <div className="mx-5 h-px bg-line" />
      <div className="space-y-3.5 px-5 py-4">{children}</div>
    </section>
  );
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: string }) {
  return (
    <label className="block">
      <span className="text-[11.5px] font-medium text-muted">{label}</span>
      <div className="mt-1">{children}</div>
      {hint && <span className="mt-0.5 block text-[11px] text-faint">{hint}</span>}
    </label>
  );
}

/** A label and one-line description on the left, the control aligned on the right. */
export function Row({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-4">
      <div className="min-w-0">
        <div className="text-[13px]">{label}</div>
        {hint && <div className="text-[11.5px] text-faint">{hint}</div>}
      </div>
      <div className="shrink-0">{children}</div>
    </div>
  );
}

export function Toggle({ checked, onChange, label }: { checked: boolean; onChange: (v: boolean) => void; label: string }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      onClick={() => onChange(!checked)}
      className={cx("relative h-5 w-9 shrink-0 rounded-full transition-colors", checked ? "bg-accent" : "bg-line-strong")}
    >
      <span className={cx("absolute top-0.5 size-4 rounded-full bg-white transition-all", checked ? "left-[18px]" : "left-0.5")} />
    </button>
  );
}

/**
 * A slider that shows its value as it moves and saves once, when the user lets go.
 * `format` turns the number into the label shown beside it.
 */
export function Slider({
  label,
  value,
  min,
  max,
  step,
  onCommit,
  format = (v) => String(v),
  width = "w-40",
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  onCommit: (v: number) => void;
  format?: (v: number) => string;
  width?: string;
}) {
  const [draft, setDraft] = useState<number | null>(null);
  const shown = draft ?? value;
  const commit = () => {
    if (draft !== null && draft !== value) onCommit(draft);
    setDraft(null);
  };
  return (
    <div className="flex items-center gap-2.5">
      <input
        type="range"
        min={min}
        max={max}
        step={step}
        value={shown}
        aria-label={label}
        className={cx(width, "accent-[var(--color-accent)]")}
        onChange={(e) => setDraft(Number(e.target.value))}
        onPointerUp={commit}
        onKeyUp={commit}
        onBlur={commit}
      />
      <output className="w-12 text-right font-mono text-[11.5px] text-faint">{format(shown)}</output>
    </div>
  );
}

/** A segmented choice for two to four short options. */
export function Segmented<T extends string>({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: T;
  options: { value: T; label: string }[];
  onChange: (v: T) => void;
}) {
  return (
    <div role="radiogroup" aria-label={label} className="inline-flex rounded-lg border border-line bg-raised p-0.5">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={value === o.value}
          onClick={() => value !== o.value && onChange(o.value)}
          className={cx(
            "h-7 rounded-md px-3 text-[12.5px] transition-colors",
            value === o.value ? "bg-accent/15 text-fg ring-1 ring-inset ring-accent/40" : "text-muted hover:text-fg",
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}
