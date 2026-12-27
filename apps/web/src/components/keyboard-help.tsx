"use client";

import {
  useEffect,
  useEffectEvent,
  useId,
  useRef,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";

import { smallButtonClass } from "@/components/controls";
import { isPlainKey, isTypingTarget } from "@/lib/keys";
import { HELP_KEY, KEYBOARD_HELP_EVENT, SHORTCUT_GROUPS, type Shortcut } from "@/lib/shortcuts";

function Keys({ keys }: { keys: readonly string[] }) {
  return (
    <span className="inline-flex gap-1">
      {keys.map((key, i) => (
        <kbd
          key={i}
          className="rounded-control border border-border bg-background px-1 font-mono text-small"
        >
          {key}
        </kbd>
      ))}
    </span>
  );
}

function ShortcutKeys({ shortcut }: { shortcut: Shortcut }) {
  return (
    <span className="inline-flex flex-wrap items-baseline gap-1">
      <Keys keys={shortcut.keys} />
      {shortcut.alternative ? (
        <>
          <span className="text-small text-muted">or</span>
          <Keys keys={shortcut.alternative} />
        </>
      ) : null}
    </span>
  );
}

/** The elements Tab may reach inside the dialog, in order. */
function tabbable(root: HTMLElement): HTMLElement[] {
  return Array.from(
    root.querySelectorAll<HTMLElement>(
      "button:not([disabled]), [href], input:not([disabled]), [tabindex]:not([tabindex='-1'])",
    ),
  );
}

/**
 * The "?" keyboard help (follow-up 295): every shortcut of the app, from `lib/shortcuts.ts`. A
 * native modal <dialog> (dialog role, the page behind it inert, Escape closes it, and focus
 * returns to where it was), with Tab kept inside it as well. Keys pressed while it is open go
 * no further, so a page's single-key shortcut (the review queue's "a" approves) can't fire
 * behind it. Opened by "?" when no field has focus, by the header's Keys button, or by the
 * palette's "Show keyboard shortcuts".
 */
export function KeyboardHelp() {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const id = useId();

  const open = () => {
    const dialog = dialogRef.current;
    if (dialog === null || dialog.open) return;
    dialog.showModal();
    closeRef.current?.focus();
  };
  const close = () => dialogRef.current?.close();

  const onKeyDown = useEffectEvent((event: KeyboardEvent) => {
    if (event.key !== HELP_KEY || !isPlainKey(event) || isTypingTarget(event.target)) return;
    // Another dialog (the palette) has the keys while it is open.
    if (document.querySelector("dialog[open]")) return;
    event.preventDefault();
    open();
  });

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => onKeyDown(event);
    const onAsk = () => open();
    window.addEventListener("keydown", onKey);
    window.addEventListener(KEYBOARD_HELP_EVENT, onAsk);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener(KEYBOARD_HELP_EVENT, onAsk);
    };
  }, []);

  const onDialogKey = (event: ReactKeyboardEvent<HTMLDialogElement>) => {
    // Nothing behind the dialog hears a key while it is open. Escape still closes it: that is
    // the dialog's own default action, which stopping propagation leaves alone.
    event.stopPropagation();
    if (event.key === HELP_KEY && isPlainKey(event.nativeEvent)) {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== "Tab") return;
    const items = tabbable(event.currentTarget);
    if (items.length === 0) return;
    const first = items[0];
    const last = items[items.length - 1];
    const here = document.activeElement;
    if (event.shiftKey && (here === first || !event.currentTarget.contains(here))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (here === last || !event.currentTarget.contains(here))) {
      event.preventDefault();
      first.focus();
    }
  };

  return (
    <>
      <button
        type="button"
        onClick={open}
        className={smallButtonClass}
        aria-haspopup="dialog"
      >
        Keys <kbd className="text-muted">?</kbd>
      </button>
      <dialog
        ref={dialogRef}
        aria-labelledby={`${id}-heading`}
        aria-describedby={`${id}-note`}
        onKeyDown={onDialogKey}
        className="mx-auto mt-24 w-full max-w-dialog rounded-panel border border-border bg-surface p-0 text-body text-foreground"
      >
        <div className="flex flex-col gap-4 px-4 py-3">
          <div className="flex items-baseline justify-between gap-3">
            <h2 id={`${id}-heading`} className="text-heading font-semibold">
              Keyboard shortcuts
            </h2>
            <button ref={closeRef} type="button" onClick={close} className={smallButtonClass}>
              Close <kbd className="text-muted">Esc</kbd>
            </button>
          </div>
          <p id={`${id}-note`} className="text-small text-muted">
            Single keys don’t fire while you type in a field. Shown with US key names; Ctrl is ⌘ on
            a Mac.
          </p>
          {SHORTCUT_GROUPS.map((group) => (
            <section
              key={group.id}
              aria-labelledby={`${id}-${group.id}`}
              className="flex flex-col gap-1"
            >
              <h3 id={`${id}-${group.id}`} className="font-semibold">
                {group.name} <span className="text-small font-normal text-muted">{group.note}</span>
              </h3>
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
                {group.shortcuts.map((shortcut) => (
                  <div key={`${shortcut.keys.join("+")}-${shortcut.what}`} className="contents">
                    <dt>
                      <ShortcutKeys shortcut={shortcut} />
                    </dt>
                    <dd>{shortcut.what}</dd>
                  </div>
                ))}
              </dl>
            </section>
          ))}
        </div>
      </dialog>
    </>
  );
}
