"use client";

import { useLayoutEffect, useSyncExternalStore } from "react";

import { smallButtonClass } from "@/components/controls";
import {
  THEME_LABEL,
  applyTheme,
  nextTheme,
  readTheme,
  serverTheme,
  setTheme,
  subscribeTheme,
} from "@/lib/theme";

/** Cycles System → Light → Dark. The button says the current theme in words. */
export function ThemeSwitch() {
  const theme = useSyncExternalStore(subscribeTheme, readTheme, serverTheme);

  // Re-apply after the dev-mode remount clears the attribute; a no-op in production.
  useLayoutEffect(() => applyTheme(), []);

  const next = nextTheme(theme);
  return (
    <button
      type="button"
      onClick={() => setTheme(next)}
      aria-label={`Theme: ${THEME_LABEL[theme]}. Switch to ${THEME_LABEL[next]}`}
      className={smallButtonClass}
    >
      Theme: {THEME_LABEL[theme]}
    </button>
  );
}
