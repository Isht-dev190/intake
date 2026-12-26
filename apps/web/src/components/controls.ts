/**
 * Class lists for native controls, so every button and input looks the same. Plain strings,
 * not components: the native element keeps all its attributes and behaviour.
 */

export const buttonClass =
  "rounded-control border border-border bg-surface px-3 py-1 font-medium text-foreground disabled:text-muted";

export const primaryButtonClass =
  "rounded-control border border-foreground bg-foreground px-3 py-1 font-medium text-background disabled:border-border disabled:bg-surface disabled:text-muted";

// Inputs and selects are seen by their outline, so it uses control-border (3:1, WCAG 1.4.11);
// buttons are seen by their label, so their border may stay decorative.
export const inputClass =
  "rounded-control border border-control-border bg-surface px-2 py-1 text-body text-foreground";

/** An input inside a panel or table (on surface): the page background sets it apart. */
export const panelInputClass =
  "rounded-control border border-control-border bg-background px-2 py-1 text-foreground";

export const smallButtonClass =
  "rounded-control border border-border bg-surface px-2 py-0.5 text-small text-foreground";
