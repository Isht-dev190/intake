/**
 * Every keyboard shortcut of the app, for the "?" help (follow-up 295; U11 says `g u` is shown
 * there) and for the site-wide "g" sequences, which `components/command-palette.tsx` reads from
 * `GO_TO` here, so the help can't list a sequence that doesn't exist.
 *
 * Plain data with no imports, so `scripts/shortcuts.test.mjs` loads this file as it is. The
 * inbox's and the review page's own handlers live with them (`inbox-table.tsx`,
 * `review-workbench.tsx`, `page-viewer.tsx`); the test checks this list against the keys they
 * name where it can read them (the zoom keys).
 */

/** Two-key sequences that work on every page (not while typing in a field): "g", then this. */
export const GO_TO: Readonly<Record<string, { href: string; label: string }>> = {
  d: { href: "/documents", label: "Go to documents" },
  r: { href: "/review", label: "Go to the review queue" },
  u: { href: "/runs", label: "Go to runs" },
};

/** One shortcut: the keys as shown (each a separate <kbd>), and what it does. */
export type Shortcut = { keys: readonly string[]; what: string; alternative?: readonly string[] };
export type ShortcutGroup = { id: string; name: string; note: string; shortcuts: readonly Shortcut[] };

/** The key that opens the help. Shift + / on most layouts; matched on the character typed. */
export const HELP_KEY = "?";

/** Sent on `window` to open the help from elsewhere (the command palette's command). */
export const KEYBOARD_HELP_EVENT = "intake:keyboard-help";

export const SHORTCUT_GROUPS: readonly ShortcutGroup[] = [
  {
    id: "global",
    name: "Every page",
    note: "Single keys and sequences work when no text field has focus.",
    shortcuts: [
      { keys: ["Ctrl", "K"], alternative: ["⌘", "K"], what: "Open or close the command palette" },
      ...Object.entries(GO_TO).map(([key, go]) => ({ keys: ["g", key], what: go.label })),
      { keys: [HELP_KEY], what: "Show these keyboard shortcuts" },
      { keys: ["Esc"], what: "Close the palette, this help or an open panel" },
    ],
  },
  {
    id: "palette",
    name: "Command palette",
    note: "While the palette is open.",
    shortcuts: [
      { keys: ["↑"], alternative: ["↓"], what: "Move through the commands" },
      { keys: ["Enter"], what: "Run the chosen command" },
    ],
  },
  {
    id: "inbox",
    name: "Documents (inbox)",
    note: "On /documents.",
    shortcuts: [
      { keys: ["j"], what: "Next row" },
      { keys: ["k"], what: "Previous row" },
      { keys: ["Enter"], what: "Open the chosen row" },
      { keys: ["/"], what: "Find on this page" },
    ],
  },
  {
    id: "review",
    name: "Review queue",
    note: "On /review, with a task open.",
    shortcuts: [
      { keys: ["n"], what: "Next task" },
      { keys: ["e"], what: "Edit fields" },
      { keys: ["Enter"], what: "Save edits (while editing)" },
      { keys: ["a"], what: "Approve" },
      { keys: ["r"], what: "Reject: type a reason" },
      { keys: ["+"], alternative: ["="], what: "Zoom the page image in" },
      { keys: ["-"], alternative: ["_"], what: "Zoom the page image out" },
      { keys: ["0"], what: "Fit the page image to the panel" },
    ],
  },
];
