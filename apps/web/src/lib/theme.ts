/**
 * The colour theme: "system" follows prefers-color-scheme; "light" and "dark" force one by
 * setting `data-theme` on <html> (globals.css). The choice is saved in localStorage only; the
 * server never sees it, so every page can still be prerendered.
 */

export type Theme = "system" | "light" | "dark";

export const THEMES: readonly Theme[] = ["system", "light", "dark"];
export const THEME_LABEL: Record<Theme, string> = {
  system: "System",
  light: "Light",
  dark: "Dark",
};

const STORAGE_KEY = "intake-theme";
const listeners = new Set<() => void>();

/**
 * Runs in <head> before the first paint, so a saved theme never flashes (Next.js guide
 * "Preventing flash before hydration"). Keep it in step with `readTheme`.
 */
// A constant: nothing is interpolated into code that runs in the page. The key literal must
// equal STORAGE_KEY (checked below at module load).
export const THEME_SCRIPT =
  '(function(){try{var t=localStorage.getItem("intake-theme");if(t==="light"||t==="dark")document.documentElement.setAttribute("data-theme",t)}catch(e){}})()';
if (!THEME_SCRIPT.includes(`localStorage.getItem("${STORAGE_KEY}")`)) {
  throw new Error("THEME_SCRIPT reads a different localStorage key than STORAGE_KEY");
}

export function readTheme(): Theme {
  try {
    const value = localStorage.getItem(STORAGE_KEY);
    return value === "light" || value === "dark" ? value : "system";
  } catch {
    return "system";
  }
}

/** Puts the saved theme on <html>: the dev-mode Strict Mode remount clears what the script set. */
export function applyTheme(theme: Theme = readTheme()): void {
  const root = document.documentElement;
  if (theme === "system") root.removeAttribute("data-theme");
  else root.setAttribute("data-theme", theme);
}

export function setTheme(theme: Theme): void {
  try {
    if (theme === "system") localStorage.removeItem(STORAGE_KEY);
    else localStorage.setItem(STORAGE_KEY, theme);
  } catch {
    // Storage blocked: the theme still applies to this page.
  }
  applyTheme(theme);
  for (const listener of listeners) listener();
}

export function nextTheme(theme: Theme): Theme {
  return THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
}

/** For useSyncExternalStore: changes from this tab and from other tabs (the storage event). */
export function subscribeTheme(listener: () => void): () => void {
  listeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (event.key === STORAGE_KEY) {
      applyTheme();
      listener();
    }
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}

export const serverTheme = (): Theme => "system";
