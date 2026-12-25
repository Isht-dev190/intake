/** Keyboard helpers shared by the global shortcuts and the inbox. */

/** True while the user types in a field: single-key shortcuts must not fire there. */
export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

/** A plain key press: no Ctrl, Alt or Meta (Shift is allowed, for "?" and the like). */
export function isPlainKey(event: KeyboardEvent): boolean {
  return !event.ctrlKey && !event.altKey && !event.metaKey;
}

/** How long the second key of a "g r" style sequence may follow the first. */
export const SEQUENCE_TIMEOUT_MS = 1000;
