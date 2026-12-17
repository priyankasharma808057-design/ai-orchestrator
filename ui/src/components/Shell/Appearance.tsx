import { MotionConfig } from "framer-motion";
import { useEffect, useState, type ReactNode } from "react";

import type { Settings } from "../../lib/types";
import { useEngine } from "./EngineProvider";

const DEFAULT_ACCENT = "#e2a84b";

/** "system" follows Windows' light or dark mode; the other two are fixed. */
export function resolvedTheme(theme: Settings["theme"] | undefined, prefersLight: boolean): "dark" | "light" {
  if (theme === "light") return "light";
  if (theme === "system") return prefersLight ? "light" : "dark";
  return "dark";
}

function usePrefersLight(): boolean {
  const query = typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
  const [light, setLight] = useState(Boolean(query?.matches));
  useEffect(() => {
    if (!query) return;
    const on = (e: MediaQueryListEvent) => setLight(e.matches);
    query.addEventListener?.("change", on);
    return () => query.removeEventListener?.("change", on);
  }, [query]);
  return light;
}

/**
 * Applies the Appearance settings (theme, accent colour, font size, density, animations) to the
 * page. Companion windows draw their own glass, so they take only the accent and the animation
 * setting; the theme, density and font size are for the main window.
 */
export function Appearance({ main = true, children }: { main?: boolean; children: ReactNode }) {
  const { settings } = useEngine();
  const prefersLight = usePrefersLight();
  const theme = resolvedTheme(settings?.theme, prefersLight);
  const accent = settings?.accent_color || DEFAULT_ACCENT;
  const scale = settings?.font_scale ?? 1;
  const density = settings?.ui_density ?? "comfortable";
  const motion = settings?.animations ?? "full";

  useEffect(() => {
    const root = document.documentElement;
    root.style.setProperty("--color-accent", accent);
    root.style.setProperty("--color-accent-soft", `color-mix(in srgb, ${accent} 72%, white)`);
    if (motion === "full") delete root.dataset.motion;
    else root.dataset.motion = motion;
    if (!main) return;
    root.dataset.theme = theme;
    root.dataset.density = density;
    root.style.setProperty("--ui-zoom", String(scale));
  }, [main, theme, accent, scale, density, motion]);

  return <MotionConfig reducedMotion={motion === "full" ? "never" : "always"}>{children}</MotionConfig>;
}
