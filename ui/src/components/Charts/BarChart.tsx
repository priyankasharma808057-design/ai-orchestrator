import { Table2 } from "lucide-react";
import { useId, useMemo, useState } from "react";

import { cx } from "../ui";

export interface Bar {
  key: string;
  label: string;
  value: number;
}

interface Props {
  data: Bar[];
  /** Formats a value for the axis, tooltip and table. */
  format: (v: number) => string;
  valueLabel: string;
  height?: number;
  color?: string;
  emptyText?: string;
}

function niceMax(v: number): number {
  if (v <= 0) return 1;
  const mag = 10 ** Math.floor(Math.log10(v));
  const step = [1, 2, 2.5, 5, 10].find((s) => s * mag >= v) ?? 10;
  return step * mag;
}

/**
 * One-series column chart: thin bars with 4px rounded tops anchored to the baseline,
 * a 2px gap between bars, recessive grid, a hover tooltip per bar and a table view.
 */
export function BarChart({ data, format, valueLabel, height = 180, color = "var(--series-1)", emptyText = "No data yet." }: Props) {
  const [hover, setHover] = useState<number | null>(null);
  const [table, setTable] = useState(false);
  const clip = useId();
  const max = useMemo(() => niceMax(Math.max(0, ...data.map((d) => d.value))), [data]);

  if (data.length === 0) return <p className="py-8 text-center text-[12.5px] text-faint">{emptyText}</p>;

  const W = 640;
  const left = 48;
  const bottom = 22;
  const plotW = W - left - 8;
  const plotH = height - bottom - 8;
  const slot = plotW / data.length;
  const barW = Math.max(2, Math.min(28, slot - 2));
  const ticks = [0, 0.5, 1].map((f) => f * max);
  const labelEvery = Math.ceil(data.length / 8);
  const active = hover !== null ? data[hover] : null;

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setTable((t) => !t)}
        aria-pressed={table}
        className="absolute -top-9 right-0 flex h-7 items-center gap-1 rounded-md px-2 text-[11.5px] text-faint hover:bg-raised hover:text-fg"
      >
        <Table2 className="size-3.5" /> {table ? "Chart" : "Table"}
      </button>
      {table ? (
        <table className="w-full text-[12px]">
          <thead>
            <tr className="text-left text-faint">
              <th className="py-1 font-medium">Period</th>
              <th className="py-1 text-right font-medium">{valueLabel}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {data.map((d) => (
              <tr key={d.key}>
                <td className="py-1">{d.label}</td>
                <td className="py-1 text-right font-mono tabular-nums">{format(d.value)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <svg viewBox={`0 0 ${W} ${height}`} className="w-full" role="img" aria-label={`${valueLabel} by period`} onMouseLeave={() => setHover(null)}>
          <defs>
            <clipPath id={clip}>
              <rect x={left} y={8} width={plotW} height={plotH} />
            </clipPath>
          </defs>
          {ticks.map((t) => {
            const y = 8 + plotH - (t / max) * plotH;
            return (
              <g key={t}>
                <line x1={left} x2={W - 8} y1={y} y2={y} stroke="var(--chart-grid)" strokeWidth={1} />
                <text x={left - 6} y={y + 3.5} textAnchor="end" className="fill-[var(--color-faint)] text-[10px]">
                  {format(t)}
                </text>
              </g>
            );
          })}
          {data.map((d, i) => {
            const h = d.value > 0 ? Math.max(2, (d.value / max) * plotH) : 0;
            const x = left + i * slot + (slot - barW) / 2;
            const y = 8 + plotH - h;
            const r = Math.min(4, barW / 2, h);
            return (
              <g key={d.key} onMouseEnter={() => setHover(i)}>
                {/* hit target spans the full slot height so thin bars are easy to hover */}
                <rect x={left + i * slot} y={8} width={slot} height={plotH} fill="transparent" />
                {h > 0 && (
                  <path
                    clipPath={`url(#${clip})`}
                    d={`M${x},${y + h} V${y + r} Q${x},${y} ${x + r},${y} H${x + barW - r} Q${x + barW},${y} ${x + barW},${y + r} V${y + h} Z`}
                    fill={color}
                    opacity={hover === null || hover === i ? 1 : 0.45}
                  />
                )}
                {i % labelEvery === 0 && (
                  <text x={left + i * slot + slot / 2} y={height - 6} textAnchor="middle" className="fill-[var(--color-faint)] text-[10px]">
                    {d.label}
                  </text>
                )}
              </g>
            );
          })}
          <line x1={left} x2={W - 8} y1={8 + plotH} y2={8 + plotH} stroke="var(--color-line-strong)" strokeWidth={1} />
        </svg>
      )}
      {!table && active && hover !== null && (
        <div
          role="tooltip"
          className={cx("pointer-events-none absolute top-0 rounded-lg bg-raised px-2.5 py-1.5 text-[11.5px] ring-1 ring-line-strong backdrop-blur-xl")}
          style={{ left: `${((left + hover * slot + slot / 2) / W) * 100}%`, transform: "translateX(-50%)" }}
        >
          <div className="text-faint">{active.label}</div>
          <div className="font-mono text-fg tabular-nums">
            {valueLabel}: {format(active.value)}
          </div>
        </div>
      )}
    </div>
  );
}
