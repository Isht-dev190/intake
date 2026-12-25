/**
 * Class lists for native controls, so every button and input looks the same. Plain strings,
 * not components: the native element keeps all its attributes and behaviour.
 */

export const buttonClass =
  "rounded-control border border-border bg-surface px-3 py-1 font-medium text-foreground disabled:text-muted";

export const primaryButtonClass =
  "rounded-control border border-foreground bg-foreground px-3 py-1 font-medium text-background disabled:border-border disabled:bg-surface disabled:text-muted";

export const inputClass =
  "rounded-control border border-border bg-surface px-2 py-1 text-body text-foreground";

export const smallButtonClass =
  "rounded-control border border-border bg-surface px-2 py-0.5 text-small text-foreground";
