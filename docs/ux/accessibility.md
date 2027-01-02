# Accessibility: what is checked, and what still needs a person

The rules are CLAUDE.md §9: keyboard navigation, visible focus, WCAG AA contrast, semantic HTML,
labelled inputs, status never by colour alone, designed loading/empty/error/success states, one
tokens file. This note says which of them a machine checks, which were checked by reading the
code (2026-12-25), and what a browser and screen-reader pass still has to cover.

No result here comes from a browser or an assistive-technology run. "No findings" below means
no findings by reading the code, not a tested claim.

## Checked automatically

| Check | Where | Runs in |
|---|---|---|
| Contrast of every colour token pair the components use, light and dark: text 4.5:1 on background, surface and selected; the primary button label on its fill 4.5:1; the focus ring 3:1 on every surface; input and select outlines 3:1 on background and surface. Also fails if a `text-<token>` or `bg-<token>` utility appears in `src/` with no checked pair. | `apps/web/scripts/check-contrast.mjs` (`pnpm check:contrast`, `--verbose` prints every ratio) | `pnpm lint`, so CI |
| React and Next.js lint rules, including the six `jsx-a11y` rules `eslint-config-next` turns on (alt text, valid ARIA props and roles), as warnings: CI passes with a warning, so read the lint output | `pnpm lint` | CI |
| Types of every page and component | `pnpm typecheck` | CI |

The contrast script reads `src/app/globals.css` itself, so a token change is checked without
restating values. Decorative rules (`--border`) and disabled controls are exempt under WCAG
and are not checked.

## Audited by reading (fixed in this pass)

- **Contrast**: input and select outlines used the decorative `--border` (well under 3:1). New
  token `--control-border` for inputs and selects; buttons keep the decorative border because
  their label identifies them. Placeholder text now uses `--muted` (Tailwind's default, half the
  text colour, is under 4.5:1).
- **Headings**: the documents page had the "Views" h2 before the page h1; the h1 now comes
  first in the DOM and the grid keeps the same layout. Other pages: h1, then h2 sections, then
  h3; no skipped levels found.
- **Current location**: the main navigation marks the current section with
  `aria-current="page"` and a heavier weight (the views list already did).
- **Status by more than colour**: the inbox's active row (j/k) was marked by background only;
  it now also shows the `›` marker the command palette and views list use.
- **Live regions**: the find box, the command palette's match count and the review screen's
  success messages ("Saved N changes", "Approved") were in regions inserted with their text,
  which screen readers often don't announce. Each now uses a live region that is always present.
- **Command palette**: options are grouped with `role="group"` and the group's name (the
  visible group label is hidden from screen readers to avoid reading it inside an option);
  `aria-controls` and `aria-expanded` follow whether the list exists; the key hint is the
  input's description; Runs and Sign in were missing and are added.
- **Review screen**: buttons with a single-key shortcut carry `aria-keyshortcuts`; the reject
  reason is `aria-required`; buttons use the shared classes in `components/controls.ts`; the
  idle hint no longer asks a signed-in reviewer for a name.
- **Tables**: every table has a caption (visually hidden), `th scope="col"` headers and a row
  header. The "#" line-number column now reads as "Line". "→" in the model-calls table reads as
  words.
- **Reduced motion**: no animation or transition is used. A `prefers-reduced-motion` rule in
  `globals.css` stops any added later that doesn't use `motion-safe:`.
- **Magic numbers**: no hex, rgb, px or arbitrary-value literals outside `globals.css`
  (`grep` over `src/`).
- **Sign-in**: the session end time used the raw ISO string; it now uses `Timestamp`.

Found and left as they are:

- Labelled inputs: every input and select has a `<label>` (visible, or visually hidden for
  line-item cells) and errors are tied with `aria-describedby` and `aria-invalid`.
- States: each data page has loading, empty, error and success states (`loading.tsx`,
  `error.tsx`, empty sections, notices).

## Needs a browser and a screen-reader pass (maintainer)

The browser smoke `tools/browser-check` (record version 7, follow-up 115) now checks parts of
items 1 and 9 by heuristics on each app screen: Tab from the first stop past the header (focus
indicator by kind, no hidden stop, backward jumps counted), ARIA roles, id references and the
names of buttons, links, switches, tabs and menu items, text contrast inside `main` in light
and dark, and no horizontal scroll at 375x800 and at 200% zoom's CSS viewport. Its README says what these do not prove; no record of them exists until a
live run, and none of them replaces the screen-reader items below.

1. Tab through every page in light and dark: order matches the layout, the focus ring is
   visible on every control (links in tables, `<summary>`, the theme switch, the skip link).
2. Skip link: focus moves to the content in Chrome, Firefox and Safari (`#main` is a plain
   `div` without `tabindex`; add `tabIndex={-1}` if a browser doesn't move focus).
3. Command palette with NVDA (Windows) and VoiceOver (macOS): the active option and its group
   are announced as the arrows move; the match count is announced while typing; Escape returns
   focus to the button.
4. Inbox: j/k moves focus and the `›` marker together; the find result count is announced.
5. Review screen: focus goes to the task heading on a new task; "Saved", "Approved",
   "Rejected" and failure notices are each announced once.
6. Wide tables scroll sideways inside their panel: check a keyboard user can scroll them
   (recent Chrome and Firefox make scroll containers focusable; Safari may not).
7. Full prompt and model hashes are only in `title` tooltips on the runs page, which keyboard
   and touch users can't open. Decide whether they need another way in.
8. Windows High Contrast (forced colours): the active row and selected option rely on the `›`
   marker there, since backgrounds are replaced.
9. Zoom to 200% and a 320 px wide window: no content is lost or overlaps.
10. Run axe (browser extension) on each page with real data; record what it finds here.
