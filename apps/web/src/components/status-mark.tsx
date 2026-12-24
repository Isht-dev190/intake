import type { Mark, Tone } from "@/lib/status";

const TONE_CLASS: Record<Tone, string> = {
  ok: "text-ok",
  warn: "text-warn",
  danger: "text-danger",
  muted: "text-muted",
};

/** A state as symbol + word. The symbol is decorative; the word carries the meaning. */
export function StatusMark({ mark }: { mark: Mark }) {
  return (
    <span className={`inline-flex items-baseline gap-1 whitespace-nowrap ${TONE_CLASS[mark.tone]}`}>
      <span aria-hidden="true" className="font-mono">
        {mark.symbol}
      </span>
      <span>{mark.label}</span>
    </span>
  );
}
