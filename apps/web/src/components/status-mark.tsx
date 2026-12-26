import type { Mark, Tone } from "@/lib/status";

const TONE_CLASS: Record<Tone, string> = {
  ok: "text-ok",
  warn: "text-warn",
  danger: "text-danger",
  muted: "text-muted",
};

/** Shown for a lookup that missed (API JSON is cast, not checked): never a crash. */
const UNKNOWN_MARK: Mark = { symbol: "?", label: "Unknown", tone: "muted" };

/** A state as symbol + word. The symbol is decorative; the word carries the meaning. */
export function StatusMark({ mark: given }: { mark: Mark | undefined }) {
  const mark = given ?? UNKNOWN_MARK;
  return (
    <span
      className={`inline-flex items-baseline gap-1 whitespace-nowrap ${TONE_CLASS[mark.tone] ?? TONE_CLASS.muted}`}
    >
      <span aria-hidden="true" className="font-mono">
        {mark.symbol}
      </span>
      <span>{mark.label}</span>
    </span>
  );
}
