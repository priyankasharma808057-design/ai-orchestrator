import type { ButtonHTMLAttributes, ReactNode, Ref } from "react";

import type { Tier } from "../lib/types";

export function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(" ");
}

const TIER_STYLE: Record<Tier, string> = {
  green: "text-ok bg-ok/10 ring-ok/25",
  yellow: "text-warn bg-warn/10 ring-warn/25",
  red: "text-danger bg-danger/10 ring-danger/30",
};

const TIER_LABEL: Record<Tier, string> = { green: "Green", yellow: "Yellow", red: "Red" };

export function TierBadge({ tier, label }: { tier: Tier; label?: string }) {
  return (
    <span
      className={cx(
        "inline-flex items-center gap-1.5 rounded-md px-1.5 py-0.5 text-[11px] font-medium ring-1 ring-inset",
        TIER_STYLE[tier],
      )}
    >
      <span className="size-1.5 rounded-full bg-current" />
      {label ?? TIER_LABEL[tier]}
    </span>
  );
}

type Variant = "primary" | "ghost" | "danger" | "subtle";

const VARIANT: Record<Variant, string> = {
  primary: "bg-accent text-[#17120a] font-medium hover:bg-accent-soft shadow-[0_0_0_1px_rgba(255,255,255,0.06)_inset]",
  danger: "bg-danger text-white hover:brightness-110",
  subtle: "bg-raised text-fg ring-1 ring-inset ring-line hover:ring-line-strong",
  ghost: "text-muted hover:text-fg hover:bg-raised",
};

export function Button({
  variant = "subtle",
  className,
  children,
  ref,
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; children: ReactNode; ref?: Ref<HTMLButtonElement> }) {
  return (
    <button
      ref={ref}
      type="button"
      className={cx(
        "inline-flex h-8 items-center justify-center gap-1.5 rounded-lg px-3 text-[13px] font-medium transition-colors",
        "disabled:pointer-events-none disabled:opacity-40",
        VARIANT[variant],
        className,
      )}
      {...rest}
    >
      {children}
    </button>
  );
}

export function PaneHeader({ title, children }: { title: ReactNode; children?: ReactNode }) {
  return (
    <div className="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-line px-3">
      <div className="truncate text-[12px] font-semibold tracking-wide text-muted uppercase">{title}</div>
      <div className="flex items-center gap-1">{children}</div>
    </div>
  );
}

export function EmptyState({ icon, title, body }: { icon: ReactNode; title: string; body: ReactNode }) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center">
      <div className="grid size-11 place-items-center rounded-xl bg-raised text-faint ring-1 ring-line">{icon}</div>
      <div className="text-[14px] font-medium">{title}</div>
      <div className="max-w-xs text-[12.5px] leading-relaxed text-muted">{body}</div>
    </div>
  );
}

export function formatBytes(n?: number): string {
  if (n === undefined) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}
