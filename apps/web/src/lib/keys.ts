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

/** Room kept between a row moved to with j/k and whatever covers the window's edge. */
export const REVEAL_GAP_PX = 8;

/**
 * How far to scroll the window (positive is down) so `item` sits inside `view`, keeping
 * `gap` from each edge; 0 when it already does. `view.bottom` is where the visible area ends:
 * the window's bottom, or the top of a sticky panel over it (the inbox's peek panel, follow-up
 * 521), so a row chosen with j/k never sits under the panel. An item taller than the view is
 * aligned to its top.
 */
export function revealDelta(
  item: { top: number; bottom: number },
  view: { top: number; bottom: number },
  gap: number = REVEAL_GAP_PX,
): number {
  const top = view.top + gap;
  const bottom = view.bottom - gap;
  if (item.top < top || item.bottom - item.top > bottom - top) return item.top - top;
  if (item.bottom > bottom) return item.bottom - bottom;
  return 0;
}
