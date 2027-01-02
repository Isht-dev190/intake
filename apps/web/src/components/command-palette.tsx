"use client";

import { useRouter } from "next/navigation";
import {
  useEffect,
  useEffectEvent,
  useId,
  useRef,
  useState,
  useSyncExternalStore,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";

import { smallButtonClass } from "@/components/controls";
import { VIEWS, viewHref } from "@/lib/inbox";
import { SEQUENCE_TIMEOUT_MS, isPlainKey, isTypingTarget } from "@/lib/keys";
import { GO_TO, HELP_KEY, KEYBOARD_HELP_EVENT } from "@/lib/shortcuts";
import {
  THEMES,
  THEME_LABEL,
  readTheme,
  serverTheme,
  setTheme,
  subscribeTheme,
  type Theme,
} from "@/lib/theme";

type Action = { kind: "go"; href: string } | { kind: "theme"; theme: Theme } | { kind: "help" };
type Command = { id: string; label: string; group: string; shortcut?: string; action: Action };

const NAVIGATION: Command[] = [
  ...VIEWS.map(
    (view): Command => ({
      id: `view-${view.id}`,
      label: view.label,
      group: "Inbox views",
      action: { kind: "go", href: viewHref(view.filter) },
    }),
  ),
  {
    id: "go-documents",
    label: "Go to documents",
    group: "Go to",
    shortcut: "g d",
    action: { kind: "go", href: "/documents" },
  },
  {
    id: "go-review",
    label: "Go to the review queue",
    group: "Go to",
    shortcut: "g r",
    action: { kind: "go", href: "/review" },
  },
  {
    id: "go-runs",
    label: "Go to runs",
    group: "Go to",
    shortcut: "g u",
    action: { kind: "go", href: "/runs" },
  },
  {
    id: "go-drive",
    label: "Go to Google Drive intake",
    group: "Go to",
    action: { kind: "go", href: "/integrations/drive" },
  },
  {
    id: "go-imap",
    label: "Go to mail intake",
    group: "Go to",
    action: { kind: "go", href: "/integrations/imap" },
  },
  {
    id: "go-sign-in",
    label: "Go to sign in",
    group: "Go to",
    action: { kind: "go", href: "/sign-in" },
  },
  {
    id: "go-design",
    label: "Go to design tokens",
    group: "Go to",
    action: { kind: "go", href: "/design" },
  },
  {
    id: "keyboard-help",
    label: "Show keyboard shortcuts",
    group: "Help",
    shortcut: HELP_KEY,
    action: { kind: "help" },
  },
];

/**
 * The command palette (Ctrl+K or ⌘K) and the site-wide "g" shortcuts. A native modal
 * <dialog>: the browser makes the page behind it inert (the focus stays inside), Escape closes
 * it, and focus returns to where it was.
 */
export function CommandPalette() {
  const router = useRouter();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const theme = useSyncExternalStore(subscribeTheme, readTheme, serverTheme);
  const listId = useId();

  const commands: Command[] = [
    ...NAVIGATION,
    ...THEMES.filter((t) => t !== theme).map(
      (t): Command => ({
        id: `theme-${t}`,
        label: `Theme: ${THEME_LABEL[t]}`,
        group: "Settings",
        action: { kind: "theme", theme: t },
      }),
    ),
  ];

  const needle = query.trim().toLowerCase();
  const shown =
    needle === "" ? commands : commands.filter((c) => c.label.toLowerCase().includes(needle));
  const index = Math.min(active, shown.length - 1);
  // Consecutive commands of one group, each a listbox group with the group's name.
  const groups: { name: string; items: { command: Command; i: number }[] }[] = [];
  shown.forEach((command, i) => {
    const last = groups.at(-1);
    if (last?.name === command.group) last.items.push({ command, i });
    else groups.push({ name: command.group, items: [{ command, i }] });
  });

  const close = () => dialogRef.current?.close();
  const run = (command: Command) => {
    close();
    if (command.action.kind === "go") router.push(command.action.href);
    else if (command.action.kind === "help") window.dispatchEvent(new Event(KEYBOARD_HELP_EVENT));
    else setTheme(command.action.theme);
  };

  const open = () => {
    const dialog = dialogRef.current;
    if (dialog === null || dialog.open) return;
    setQuery("");
    setActive(0);
    dialog.showModal();
    inputRef.current?.focus();
  };

  const pending = useRef<{ key: string; at: number } | null>(null);
  const onKeyDown = useEffectEvent((event: KeyboardEvent) => {
    if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      if (dialogRef.current?.open) close();
      else open();
      return;
    }
    if (dialogRef.current?.open || !isPlainKey(event) || isTypingTarget(event.target)) return;
    const previous = pending.current;
    pending.current = null;
    if (previous?.key === "g" && event.timeStamp - previous.at < SEQUENCE_TIMEOUT_MS) {
      if (Object.hasOwn(GO_TO, event.key)) {
        event.preventDefault();
        router.push(GO_TO[event.key].href);
      }
      return;
    }
    if (event.key === "g") pending.current = { key: "g", at: event.timeStamp };
  });

  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKeyDown(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  const onInputKey = (event: ReactKeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (shown.length === 0) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((Math.max(index, 0) + step + shown.length) % shown.length);
    } else if (event.key === "Enter") {
      event.preventDefault();
      const command = shown[index];
      if (command) run(command);
    }
  };

  return (
    <>
      <button
        type="button"
        onClick={open}
        className={smallButtonClass}
      >
        Commands <kbd className="text-muted">Ctrl K</kbd>
      </button>
      <dialog
        ref={dialogRef}
        aria-label="Command palette"
        className="mx-auto mt-24 w-full max-w-dialog rounded-panel border border-border bg-surface p-0 text-body text-foreground"
      >
        <div className="flex flex-col">
          <label htmlFor={`${listId}-input`} className="sr-only">
            Type a command or a view
          </label>
          <input
            ref={inputRef}
            id={`${listId}-input`}
            type="text"
            role="combobox"
            aria-expanded={shown.length > 0}
            aria-controls={shown.length > 0 ? listId : undefined}
            aria-autocomplete="list"
            aria-describedby={`${listId}-hint`}
            aria-activedescendant={index >= 0 ? `${listId}-${shown[index].id}` : undefined}
            autoComplete="off"
            spellCheck={false}
            placeholder="Type a command or a view…"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setActive(0);
            }}
            onKeyDown={onInputKey}
            className="border-b border-control-border bg-transparent px-3 py-2 text-heading"
          />
          {/* Always present, so the match count is announced as the query changes. */}
          <p role="status" className="sr-only">
            {needle === "" ? "" : `${shown.length} ${shown.length === 1 ? "command" : "commands"}`}
          </p>
          {shown.length === 0 ? (
            <p className="px-3 py-2 text-muted">No command matches “{query.trim()}”.</p>
          ) : (
            <div id={listId} role="listbox" aria-label="Commands" className="flex flex-col py-1">
              {groups.map((group) => (
                <div key={group.name} role="group" aria-label={group.name}>
                  {group.items.map(({ command, i }, n) => {
                    const selected = i === index;
                    return (
                      <div
                        key={command.id}
                        id={`${listId}-${command.id}`}
                        role="option"
                        aria-selected={selected}
                        onClick={() => run(command)}
                        onMouseMove={() => setActive(i)}
                        className={`flex cursor-pointer items-baseline gap-2 px-3 py-1 ${
                          selected ? "bg-selected" : ""
                        }`}
                      >
                        <span aria-hidden="true" className="w-2 font-mono">
                          {selected ? "›" : ""}
                        </span>
                        <span className="flex-1">{command.label}</span>
                        {n === 0 ? (
                          // The group's name is on the group element; shown once, on its first row.
                          <span aria-hidden="true" className="text-small text-muted">
                            {group.name}
                          </span>
                        ) : null}
                        {command.shortcut ? (
                          <kbd className="text-small text-muted">{command.shortcut}</kbd>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              ))}
            </div>
          )}
          <p id={`${listId}-hint`} className="border-t border-border px-3 py-1 text-small text-muted">
            <kbd>↑</kbd> <kbd>↓</kbd> move · <kbd>Enter</kbd> run · <kbd>Esc</kbd> close
          </p>
        </div>
      </dialog>
    </>
  );
}
