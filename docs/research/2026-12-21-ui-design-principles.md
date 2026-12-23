# Research: UI design principles and visual direction for Intake
Date: 2026-12-21 | Feeds: S4.2 design tokens, 4.3 mockups, D30 (colour and visual direction) | Status: research note (no decisions made)

Builds on `2026-12-19-ux-ui-reference-repos.md` [41]: screen patterns, licences, fonts and icons, and an 11-item UX primer. None of that is repeated here.

## Bottom line
1. In our judgment, a UI looks template-made mostly because of defaults left untouched: the shadcn/ui Neutral theme, the default Card, Geist (the `create-next-app` default font) and purple or indigo gradients [22][24][27][31]. Authenticity comes from our own tokens, consistent spacing and real recorded data more than from an unusual palette (judgment).
2. **Several default colour pairs fall below WCAG minimums** (our computation, §4), where they are the cue that identifies a control (non-text contrast, 1.4.11) or are text (1.4.3). shadcn's light input border is 1.25:1 and its focus ring 2.58:1, against a 3:1 minimum. Radix step 7 and 8 borders are 1.53:1 and 1.87:1. Radix light step-11 text on step-3 tints is 4.21–4.25:1 for blue, amber and green, against 4.5:1. We keep Radix's step roles but tune step 8 and the status colours.
3. OKLCH (a colour space whose L channel tracks perceived lightness) behaved as promised for near-grey neutrals (chroma 0.02 or less): at the same L, our pure, warm and slate neutrals scored within 0.10 of each other on every computed pair. Saturated hues vary more: the status colours at one L range from 5.66 to 6.37:1. So the hue choice is mostly taste, and it can be changed later in the tokens.
4. **D30 recommendation: option D, "warm monochrome".** Only state gets colour: the document statuses (eight labels since ADR 0012), focus and selection. The maintainer picks.
5. §6 lists 12 rules that a test or reviewer can check. The three that matter most: tokens only (no literals); status shown as icon, label and colour together; focus at 3:1 or more and never hidden.

## 1. Recognised UX principles for a dense operator tool
Our primer [41] already applies 8 of NN/g's 10 heuristics (all but #4 "Consistency and standards" and #10 "Help and documentation"), plus Fitts and response times. This section adds what it lacks.

| Principle | What the source says | Intake rule (judgment unless cited) |
|---|---|---|
| Consistency and standards (NN/g #4) [1] | Follow platform and industry conventions so users don't wonder if words or actions mean different things | One word per concept ("Needs review", never also "Flagged"). Same header and action placement on every screen (Linear's 2026 fix [14]) |
| Help and documentation (NN/g #10) [1] | Ideally none needed; otherwise searchable, task-focused, concise | `?` cheatsheet and inline help; tooltips last (Vercel agrees [10]) |
| Jakob's law [2] | Users transfer expectations from products they know; let them keep a familiar version while things change | Reuse known keys: `⌘K`, `J/K`, `Esc`, `⌘Enter`, `?` [41]. No invented gestures |
| Hick's law [3] | Decision time grows with number and complexity of choices; highlight the recommended option; "Be careful not to simplify to the point of abstraction" | Review screen has one primary action (Approve and next). Rare actions go in a `⋯` menu |
| Fitts's law [4] | Time to acquire a target depends on its distance and size | Bulk bar next to the selection; Approve directly below the last field [41] |
| Doherty threshold [5] | Feedback within 400 ms (Doherty and Thadani, IBM Systems Journal, 1982). It also suggests adding artificial delay to build trust | Optimistic status chips; skeletons. **Reject** the artificial-delay advice: it conflicts with "verified, not claimed" |
| Miller's law, with caveats [6][7] | 7±2 items, but "Don't use the 'magical number seven' to justify unnecessary design limitations"; capacity varies per person; chunk content. NN/g: the screen is external memory, so keep needed information visible | No "max 7 columns" rules. Keep the rule failure ("Total ≠ sum of lines by 4.20") visible next to its field, not in a tooltip |

**WCAG 2.2 criteria that bite here** [8]. "CSS px" means CSS pixels, the browser's layout unit.

| SC | Level | Requirement | Where it bites in Intake |
|---|---|---|---|
| 1.4.1 Use of Color | A | Colour is never the only visual means of conveying information | Status chips, field-box highlights, chart series, validation |
| 1.4.3 Contrast (Minimum) | AA | Text 4.5:1; large text (≥18 pt, or ≥14 pt bold; about 24 px and 18.5 px) 3:1; ratios must not be rounded up | Muted text on hover and selected rows; text inside status chips |
| 1.4.11 Non-text Contrast | AA | 3:1 for the visuals that identify components, their states (focus, selected, checked) and needed graphics; disabled controls exempt | Input borders, checkboxes, focus rings, status icons, field boxes on page images |
| 2.4.7 Focus Visible | AA | The keyboard focus indicator is visible (no size or contrast set; 1.4.11 supplies contrast) | Every row, chip, tab and field |
| 2.4.11 Focus Not Obscured (Minimum) | AA | The focused component is not *entirely* hidden by author content (sticky bars, non-modal overlays) | Sticky table header, bulk bar, toasts. Fix with `scroll-padding` |
| 2.4.13 Focus Appearance | AAA | Indicator area ≥ a 2 CSS px perimeter of the component, with 3:1 between focused and unfocused pixels | Not required at AA; we use it as our target |
| 2.5.8 Target Size (Minimum) | AA | Targets ≥24×24 CSS px, or a 24 px circle centred on each undersized target touches no other target. Inline-text and other exceptions apply | Row checkboxes, icon buttons, filter-chip "×" |
| 1.4.10 Reflow | AA | No 2-D scrolling at 320 CSS px wide. Data tables are excepted as a whole, but headings, search and pagination must still reflow | Inbox toolbar and filters on mobile; the table body may scroll sideways |

**Reduced motion.** `prefers-reduced-motion: reduce` is set by the OS (for example, Windows 11: Accessibility > Visual effects > Animation effects). MDN names scaling and panning of large objects as vestibular triggers, meaning they can cause motion sickness [9].

## 2. Craft-level guidance (what each source adds)
| Source | Takeaways we would adopt | Caveat |
|---|---|---|
| Vercel Web Interface Guidelines [10] | `:focus-visible` rings; hit targets ≥24 px (44 px on mobile); loading show-delay ~150–300 ms and minimum visible time ~300–500 ms; state in the URL; optimistic updates with rollback or Undo; animate `transform` and `opacity` only, never `transition: all`, and keep animations interruptible; `tabular-nums`; status never by colour alone; skeletons that mirror the final layout; design empty, sparse, dense and error states; submit sends an idempotency key; mutations under 500 ms; layered shadows; concentric radii; hover, active and focus states stronger than rest; `color-scheme: dark` and a matching `theme-color` | It says "Prefer APCA over WCAG 2". APCA is a newer contrast model, not part of WCAG 2.2. Our gate stays WCAG 2.2 AA (CLAUDE.md §10); APCA is optional extra information |
| Geist colours and type [11][12] | 10-step scales (100–1000): 100–300 component backgrounds, 400–600 borders, 700–800 high-contrast fills, 900–1000 text. `gray-alpha` for overlays. P3 on capable screens. Type roles are Heading, Label (single line), Copy (multi-line, taller leading) and Button. Tabular `label-13` for numbers | No px sizes are published on the page |
| Linear 2024 redesign [13] | Themes moved from HSL to LCH and are generated from 3 inputs (base, accent, contrast) instead of 98 variables. The contrast input yields high-contrast themes. Less blue in the chrome for "a more neutral and timeless appearance". Alignment is "something that you'll feel after a few minutes" | Uses Inter and Inter Display |
| Linear 2026 refresh [14] | A warmer grey, "less saturated" (too warm risks muddy). Sidebar dimmed so content leads. Fewer, softer separators. Fewer and smaller icons; coloured icon backgrounds removed. "Don't compete for attention you haven't earned"; "Structure should be felt not seen" | Vendor blog; no user data given |
| Rauno Freiberg [15] | Frequent actions often work better without animation ("cognitive burden after seeing the same animation for the hundredth time"); animations must be interruptible; feedback must be immediate | Mostly about touch gestures |
| Stripe accessible colour [16] | Build in a perceptual space (CIELAB), not HSL. Levels are set so any two colours "at least five levels apart" pass small-text contrast, and four apart pass icons and large text. Badges shift background and text together by one level. WCAG measures contrast, not vibrancy | From 2019; the post does not publish its exact ratios |
| Radix Colors [17][18][19] | 12 steps: 1–2 backgrounds; 3–5 component background (normal, hover, active); 6–8 borders and focus rings; 9–10 solid fills; 11–12 text. Step 9 has the highest chroma. Sky, mint, lime, yellow and amber need dark text on step 9. Pure `gray` pairs with any hue; tinted greys pair with nearby hues (slate with blue). Alias scales to `accent`, `success`, `warning`, `danger` | Steps 11 and 12 are guaranteed only to APCA Lc 60 and Lc 90 on step 2, not to WCAG ratios. See §4 for where that bites |
| Evil Martians on OKLCH [21] | Perceptual L keeps contrast predictable when only the hue changes; a whole palette can come from a formula; P3 access | Chrome and Safari clip out-of-gamut colours, which can shift hue. Ship sRGB values with P3 overrides in `@media (color-gamut: p3)` |
| shadcn/ui theming [22][23] | `background` and `foreground` token pairs; `--radius` (default `0.625rem`) scaled with `calc()`; OKLCH values; `@theme inline` mapping; `tw-animate-css` | Base colours offered: Neutral, Stone, Zinc, Mauve, Olive, Mist, Taupe |
| Tailwind v4 `@theme` [25] | Theme variables generate utilities (`--color-*`, `--text-*` with `--line-height`, `--spacing`, `--radius-*`, `--ease-*`, `--animate-*`). `--color-*: initial` removes the default palette. Use `@theme inline` when a value references another variable | — |
| Refactoring UI [26] | Free homepage tip: "Use fewer borders"; use shadow, a background change or spacing instead | Paid book: only chapter titles are visible. The free Medium article returned HTTP 403, so it is not cited |
| Apple HIG, Material 3 | — | Pages render client-side; our fetch got titles only. Not cited |

## 3. What makes a UI look generic or AI-made
| Marker | Evidence | Intake counter-rule |
|---|---|---|
| Untouched shadcn Neutral theme | The scaffold uses chroma-0 greys, `--primary: oklch(0.205 0 0)` and `--radius: 0.625rem` [22]. Light input border 1.25:1 and ring 2.58:1 (computed, §4) | Our own token file; tinted neutral; our own radius; borders and ring ≥3:1 |
| Rounded cards everywhere | shadcn `Card` is `rounded-xl` (1.4 × radius = 14 px at the default), `py-6`, `gap-6`, `shadow-sm` [24][22] | Tables, split panes and lists; a card only for a truly separate object (judgment) |
| Purple or indigo gradient on white, Inter, minimal motion | Anthropic: without guidance, models "almost always" produce this because they sample the most common choices in training data [27]. Tailwind UI's `bg-indigo-500` buttons are reported as one origin (secondary report; original post not fetched [28]) | No gradients in app chrome; no violet or indigo accent |
| Glassmorphism | NN/g: translucency makes legibility vary across the backdrop; use sparingly [29] | Opaque surfaces; overlays on solid step 1 or 2 |
| Emoji or mixed icon sets | NN/g: icons need visible text labels; consistent icons build recognition [30]. Trigger.dev mixes 3 icon sets [41] | Lucide only, one stroke width, a label beside every status icon. Emoji look different on each OS (judgment, not verified) |
| Centred hero with 3 feature cards | Evil Martians: a plain feature list is "the weakest" pattern; a live embedded UI is "a strong move" [41] | Hero = the live recorded-mode app [41] |
| Equal visual weight; lines everywhere | "Structure should be felt not seen" [14]; "Use fewer borders" [26] | Step-6 separators only where needed; hierarchy from weight and colour step before size |
| Off-grid spacing and alignment | Vercel: align everything to a grid, baseline, edge or optical centre [10]; Linear: misalignment is felt within minutes [13] | Spacing only in `--spacing` multiples [25]; lint bans arbitrary values |
| The default Next.js font | The `create-next-app` template loads Geist and Geist Mono [31]; Anthropic names Inter and Roboto as generic defaults [27] | Keep D18. Character must come from the type scale, weights, mono for IDs and hashes, and tabular figures (judgment) |
| Placeholder content and decorative colour | Lorem ipsum, invented numbers and stock art are banned (CLAUDE.md §4, §10). Linear removed decorative colour [14] | Real recorded runs in every mockup; colour only for state |

## 4. Colour directions (OKLCH, Radix-style steps)
**Shared mechanics.**
- `@theme { --color-*: initial; }` deletes Tailwind's palette [25].
- Neutral and status scales follow Radix step roles [17], with aliases `--status-*`, `--accent-*`, `--focus` [19]. Text uses steps 11–12 on steps 1–3 only, our adaptation of Stripe's "N levels apart" rule [16].
- Values are sRGB-safe, so nothing clips [21]. P3 variants are optional (4.2).
- **One deliberate change from Radix:** step 8 becomes the control-border step, at ≥3:1, because Radix's own step 8 measured 1.87:1 (below). The focus ring is not step 8: under option D it is the blue `0.50 0.15 255`, drawn outside the border. Blue against the warm step 8 computes to only 1.53:1, so the ring must sit beside the border, never replace it.

**Computation method.**
- OKLCH → OKLab → linear sRGB (Björn Ottosson's matrices) → 8-bit sRGB (what a browser paints).
- Then WCAG 2.2 relative luminance (0.2126R + 0.7152G + 0.0722B, linearisation threshold 0.04045) and (L1 + 0.05) / (L2 + 0.05) [8].
- Results are truncated, never rounded up, to 2 decimals. Alpha is composited in sRGB. All inputs were checked to be inside sRGB.
- Run with Node v26.13.0 on 2026-12-21. Sanity checks: #767676 on white = 4.54:1; black on white = 21:1.
- The script is not in the repo; 4.2 should add it as a token test.

**Defaults, measured** (inputs: shadcn `theming.mdx` [22]; Radix `src/light.ts` and `src/dark.ts` [20]). A border fails 1.4.11 only where it is the cue that identifies the control or its state [8].

| Pair | Need | Ratio |
|---|---|---|
| shadcn light: `--input`/`--border` `oklch(0.922 0 0)` (#e5e5e5) on `--background` (#ffffff) | 3 | **1.25** |
| shadcn light: `--ring` `oklch(0.708 0 0)` (#a1a1a1) on background | 3 | **2.58** |
| shadcn light: `--muted-foreground` (#737373) on `--muted` (#f5f5f5) / on background | 4.5 | **4.34** / 4.74 |
| shadcn dark: `--input` (white 15% over #0a0a0a = #2f2f2f) on background | 3 | **1.47** |
| Radix light gray7 #cecece / gray8 #bbbbbb / gray9 #8d8d8d on gray1 #fcfcfc | 3 | **1.53** / **1.87** / 3.23 |
| Radix light gray11 #646464 on gray2 #f9f9f9 | 4.5 | 5.62 |
| Radix light step 11 on step 3: blue #0d74ce on #e6f4fe; amber #ab6400 on #fff7c2; green #218358 on #e6f6eb; red #ce2c31 on #feebec | 4.5 | **4.25**; **4.24**; **4.21**; 4.54 |
| Radix light white on blue9 #0090ff (a solid button label) | 4.5 | **3.26** |
| Radix dark step 11 on step 3 (blue, amber, red, green) | 4.5 | 7.07; 10.26; 7.74; 7.85 |

**Proposed neutral ramp.** These are lightness values only. Each direction sets its own hue and chroma; steps 4, 5, 9 and 10 are filled in 4.2.

| Step (role) | 1 app bg | 2 subtle bg | 3 element bg | 6 separator | 7 element border | 8 control border | 11 muted text | 12 text |
|---|---|---|---|---|---|---|---|---|
| Light L | 0.993 | 0.982 | 0.965 | 0.905 | 0.86 | 0.60 | 0.50 | 0.22 |
| Dark L | 0.16 | 0.19 | 0.225 | 0.32 | 0.37 | 0.55 | 0.77 | 0.95 |

Chroma and hue by direction:
- **Pure (A, D):** C 0.
- **Warm (B, D):** h 75; C 0.004 at step 1, 0.006 for steps 2–7, 0.01 for steps 8–12. Example hex, light: s1 #fefcfa, s8 #847f7a, s11 #67635d, s12 #1d1a16.
- **Slate (C, E):** h 260; C 0.003 at s1, 0.004 at s2, 0.01 for s3–7, 0.02 for s8–12. Example hex: s1 #fcfdff, s11 #5d646f, s12 #151b24.

**Computed contrast (pure / warm / slate).** Ink on s12 means a primary button with an s1 label.

| Pair | Need | Light | Dark |
|---|---|---|---|
| s12 on s1 | 4.5 | 16.93 / 16.93 / 16.99 | 16.75 / 16.79 / 16.80 |
| s11 on s1 | 4.5 | 5.90 / 5.82 / 5.86 | 9.37 / 9.33 / 9.40 |
| s11 on s3 (hover or selected row) | 4.5 | 5.41 / 5.39 / 5.40 | 8.21 / 8.24 / 8.26 |
| s8 on s1 | 3 | 3.88 / 3.87 / 3.86 | 3.98 / 4.00 / 4.01 |
| s8 on s3 | 3 | 3.55 / 3.58 / 3.56 | 3.49 / 3.54 / 3.52 |

**Status set (shared by every direction).** Each status is colour plus icon plus label. Icon names come from the Lucide repo on 2026-12-21 [40]; check aliases in the pinned `lucide-react`. The icon uses the text colour, so its 3:1 follows from the text's 4.5:1.

| Status (label) | Lucide icon | Light text on tint | Dark text on tint |
|---|---|---|---|
| Received | `circle-dashed` | `0.50 0 0` #636363 on `0.965 0 0` #f3f3f3: 5.41 | to compute in 4.2 |
| Processing | `loader-circle` (spins; static when reduced motion is on) | `0.48 0.13 255` #215da5 on `0.97 0.014 255` #eff6ff: 6.08 | `0.80 0.10 255` #92c1fd on `0.26 0.04 255` #162537: 8.32 |
| Needs review | `circle-exclamation-point` | `0.48 0.10 70` #81520a on `0.97 0.02 70` #fef3e7: 6.10 | `0.80 0.12 70` #efb062 on `0.26 0.04 70` #30200d: 8.26 |
| Failed | `circle-x` | `0.48 0.13 25` #9a3936 on `0.97 0.014 25` #fff2f0: 6.37 | `0.80 0.11 25` #fda19a on `0.26 0.04 25` #351c1a: 8.06 |
| Exported | `circle-check` | `0.48 0.13 150` #067132 on `0.97 0.014 150` #eff8f0: 5.66 | `0.80 0.12 150` #83d494 on `0.26 0.04 150` #15291a: 8.65 |

- **On plain surfaces.** The same status text measured 6.04–6.85:1 on light s1 (#fdfdfd) and 9.94–10.93:1 on dark s1 (#0d0d0d).
- **Review screen boxes.** The flagged box (amber `0.48 0.10 70`, dashed) measured 6.67:1 on pure white, and the selected box (blue `0.50 0.15 255`, solid) 6.07:1. Real scans are not pure white, so these must be computed again against real page images in 4.3. Dashed versus solid keeps the two apart without relying on colour [8: 1.4.1].
- **Colour vision.** Failed and Exported share L 0.48, so people with red-green colour blindness tell them apart by icon and label only (judgment).
- **Two blues.** Processing text uses `0.48 0.13 255`; focus and selection under option D use `0.50 0.15 255`. Whether to unify them is decided in 4.2.
- **Names updated after review (ADR 0012):** "Exported" is now "Delivered", and Accepted, Rejected and Retrying are added. Their colours and icons are set and tested in 4.2.

**The five directions.** Each one combines the ramp and status set above with its own neutral hue and accent.

| Option | Build | Accent and status | Light / dark | Risks |
|---|---|---|---|---|
| **A. Pure neutral + blue** | Ramp at C 0 | Blue solid `0.52 0.17 255` (#0267c7) with a white label: 5.57. Dark solid `0.72 0.13 255` (#6aa7f4) with a dark label: 7.81. Processing shares the blue | Dark solids flip to a light fill with a dark label | Closest to the untouched shadcn look; accent and Processing look alike; Vercel-like |
| **B. Warm neutral + teal** | Ramp at h 75 | Teal solid `0.50 0.08 195` (#157171) with a white label: 5.78; teal text on warm s1: 6.16. Dark solid `0.74 0.10 195` with a dark label: 8.81 | Warm in both modes | Warm can turn muddy [14]; teal sits 45° from the Exported green (judgment) |
| **C. Cool slate + blue** | Ramp at h 260 | Same blue as A; slate pairs with blue in Radix [18] | Slate dark reads "dev tool" (judgment) | The most common SaaS look (judgment); Linear moved away from blue chrome [13] |
| **D. Warm monochrome, colour = state** | Warm or pure ramp; buttons in ink (s12 with an s1 label: 16.93) | No brand accent. Blue `0.50 0.15 255` used only for focus and selection (Processing text uses `0.48 0.13 255`): 5.93 on warm s1, 5.48 on s3; dark `0.80 0.10 255`: 10.42 / 9.21 | Identical rules in both modes | Can look austere or unfinished; inline links must be underlined [8: 1.4.1]; blue has two jobs, next to a similar Processing blue |
| **E. Dark-first graphite + blue** | Slate dark ramp designed first; light mode still ships | As A | Dark is the default and the showcase mode | NN/g: light mode performs better for normal vision, so don't make dark the default [39]; white scans glare on a dark surround (judgment) |

## 5. Density, typography and motion
| Topic | Evidence | Proposal for Intake (judgment unless cited) |
|---|---|---|
| Row height | Carbon: 24 / 32 / 40 (default, "most commonly used") / 48 / 64 px; header row matches body rows [32]. A reviewer recalls 48 px as Carbon v11's default; re-check before this becomes a token (4.2) | Inbox density toggle: 40 px default, 32 px compact; never below 24 px [8: 2.5.8] |
| Scanning aids | NN/g: borders, zebra stripes or row hover help users keep their place; freeze the header row and first column on large tables; batch actions via checkboxes [35] | Hover and selected tints (s3–s5); sticky header; zebra stripes off (fewer lines [14]) |
| Line length | 45–90 characters [36]; WCAG 1.4.8 (AAA) ≤80 [8] | One `--measure` token in that range for prose (help, errors, empty states, landing copy); tables exempt |
| Tabular numbers | `tabular-nums` turns on OpenType `tnum`, equal-width digits [37]; Geist and Vercel both call for it [12][10] | All numeric columns. Right-align amounts (common convention; not found in these sources). The Geist README lists no OpenType features [38], so check `tnum` in the font files in 4.2 |
| Type tokens | Tailwind `--text-*` with a `--text-*--line-height` companion [25]; Geist's role split [12] | Label, Copy, Heading and Mono roles; sizes from the existing proposal (12/13/14/16/20/24/30 px) [41] |
| Durations | NN/g: most animations 100–500 ms; about 100 ms for small feedback; 200–300 ms for a modal; over 500 ms is "a real drag" [34]. Carbon tokens: 70 / 110 / 150 / 240 / 400 / 700 ms [33] | Adopt Carbon's six as `--duration-*`; nothing above 240 ms except large panels |
| Easing | NN/g: ease-out by default; ease-in sometimes for exits; avoid linear [34]. Carbon "productive" (Carbon's subtle, efficient style): standard `cubic-bezier(0.2, 0, 0.38, 0.9)`, entrance `(0, 0, 0.38, 0.9)`, exit `(0.2, 0, 1, 0.9)` [33] | `--ease-standard`, `--ease-enter` and `--ease-exit` set to Carbon productive |
| What not to animate | Frequent actions [15]; large scaling or panning [9]; anything except transform and opacity [10] | No motion on `J/K`, row select or approve-and-next; reduced motion swaps slides for none |
| Dark mode | NN/g: offer both modes and follow the OS setting [39]; set `color-scheme` and `theme-color` [10] | Follow `prefers-color-scheme`; light when no preference is set |

## 6. Testable principles we would adopt
| # | Rule | How it is checked | Source |
|---|---|---|---|
| 1 | Every text/background token pair is ≥4.5:1 (≥3:1 for large text), computed unrounded, in light and dark | CI unit test over the token-pair list, using §4's formula | [8: 1.4.3] |
| 2 | Control borders, checkboxes, status icons, chart marks and field boxes are ≥3:1 against adjacent colours | Same test, non-text pair list | [8: 1.4.11] |
| 3 | Every focusable element shows a `:focus-visible` ring at least 2 CSS px thick and ≥3:1, and it is never fully hidden by the sticky header, bulk bar or toasts | Playwright tabs through each screen and takes screenshots; token test for the ring | [8: 2.4.7, 2.4.11, 2.4.13][10] |
| 4 | Status = icon + text label + colour, everywhere, including field boxes (dashed vs solid) | A greyscale screenshot still tells every status label apart (ADR 0012) | [8: 1.4.1][10] |
| 5 | Pointer targets are ≥24×24 CSS px or pass the 24 px circle test; ≥44 px on coarse (touch) pointers | Playwright measures bounding boxes | [8: 2.5.8][10] |
| 6 | No colour literals (`#`, `rgb(`, `oklch(`) or arbitrary values (`p-[13px]`) outside the token file; the default palette is removed | Lint rules for literals, arbitrary values and unregistered classes. `--color-*: initial` alone is not enough: Tailwind silently generates no CSS for an unknown class (our understanding; confirm with a test build in 4.2) | [25]; CLAUDE.md §10 |
| 7 | Transitions only on `transform` and `opacity`, only from `--duration-*` and `--ease-*`, none on high-frequency actions; `prefers-reduced-motion: reduce` removes movement | Lint for `transition: all`; Playwright run with reduced motion emulated | [9][10][15][33][34] |
| 8 | Amounts, counts, dates, durations and accuracy cells use tabular figures | Component test for the class on numeric columns | [10][12][37] |
| 9 | Loaders appear only after a 150–300 ms delay and stay at least 300–500 ms; skeletons match the final layout | Playwright with throttled responses checks the delay and the minimum display time; Lighthouse CLS (cumulative layout shift) = 0 on each screen | [10]; CLAUDE.md §10 |
| 10 | Every screen has loading, empty, error, success and dense-data states, each with a next step | One Playwright story per state | [10][1: #9] |
| 11 | Every shortcut has a visible control and appears in `?`; shortcuts never fire while typing in a field | Playwright: type `j` in an input and expect no navigation | [1: #7][41] |
| 12 | At 320 CSS px wide, nothing scrolls in two dimensions except the table body and the page image | Playwright run at a 320 px viewport | [8: 1.4.10] |

## 7. D30 decision-card input: colour and visual direction
All options cost $0 and reuse the same lightness ramp and status set. Only hue, chroma and accent change, so switching later is a token edit plus a visual review (judgment).

| Option | In plain words | Pros | Cons |
|---|---|---|---|
| A. Pure neutral + blue | Grey UI, blue buttons and links | Familiar (Jakob's law); simplest | Looks closest to the defaults; blue means both "click" and "processing" |
| B. Warm neutral + teal | Slightly warm greys, one teal accent | Warmer and less "template"; Linear moved this way [14] | Can look muddy; teal is near the Exported green |
| C. Cool slate + blue | Blue-tinted greys and blue | A proven pairing [18]; the safest | The most generic SaaS look; blue overload |
| **D. Warm monochrome, colour = state** | Warm greys and black buttons; colour appears only when something has a status or is focused or selected | Every colour carries meaning (heuristic #8 [1]; "attention you haven't earned" [14]); no clash with status hues; highest button contrast (16.93) | Austere if typography and spacing are weak; underlined links; blue does two jobs |
| E. Dark-first graphite + blue | Dark by default | Dev-tool feel | Light mode reads better for normal vision [39]; white scans glare |

**Recommendation: D on the warm ramp.**
- Intake's main signal is document state (heuristic #1 [1]). If only state has colour, the inbox reads at a glance.
- The warm, low-chroma neutral avoids the chroma-0 default [22] without the muddy risk of strong warmth [14].
- The cost is austerity. Character must come from type, density and real data, all of which we control.

**Review question it answers:** "Why does your UI use so little colour, and how do you know it is accessible?" Answer with the token test and the measured ratios.

**Keywords:** OKLCH, perceptual uniformity, Radix 12-step scale, semantic colour aliases, APCA vs WCAG 2 contrast, gamut mapping and Display P3, colour-vision-deficiency simulation, polarity (dark vs light mode), design tokens, Tailwind v4 `@theme`.

## Confidence / what I could not verify
- **High:** WCAG text (W3C Understanding pages); shadcn, Radix, Next.js and Lucide values (read from their GitHub sources); all contrast ratios in §4 (computed with the method shown; hex inputs are listed so any WCAG checker can confirm them).
- **Medium:** vendor guidance (Vercel, Geist, Linear, Stripe, Carbon, Rauno), read through a summarising fetch tool. The Laws of UX pages were read as raw markdown via curl because the fetch tool could not resolve the domain.
- **Not verified:**
  - Apple HIG and Material 3: client-side pages, nothing fetched.
  - Refactoring UI's Medium article (HTTP 403) and Cowan's working-memory paper (bot check).
  - Adam Wathan's original post (a secondary report only).
  - Whether Geist ships `tnum` and `zero` glyphs.
  - Geist's px sizes.
  - Radix's APCA claims (we computed WCAG only).
  - Dark Received contrast; steps 4, 5, 9 and 10; dark separators; box contrast on real scans.
  - Whether `lucide-react` 1.94.0 uses the same icon names.
- **Judgment, not sourced:** every "(judgment)" cell; the recommendation; the claim that emoji look different on each OS; the glare of white scans on a dark surround; right-aligned amounts.

## Sources (all accessed 2026-12-21)
1. NN/g, 10 Usability Heuristics (Nielsen, 1994; reviewed 2024-01-30), https://www.nngroup.com/articles/ten-usability-heuristics/
2. Laws of UX, Jakob's Law, https://lawsofux.com/jakobs-law/
3. Laws of UX, Hick's Law, https://lawsofux.com/hicks-law/
4. Laws of UX, Fitts's Law, https://lawsofux.com/fittss-law/
5. Laws of UX, Doherty Threshold, https://lawsofux.com/doherty-threshold/
6. Laws of UX, Miller's Law, https://lawsofux.com/millers-law/
7. NN/g, Working Memory and External Memory (2018-04-29), https://www.nngroup.com/articles/working-memory-external-memory/
8. W3C, Understanding WCAG 2.2, https://www.w3.org/WAI/WCAG22/Understanding/ : contrast-minimum (1.4.3, contrast and luminance definitions), non-text-contrast (1.4.11), focus-visible (2.4.7), focus-not-obscured-minimum (2.4.11), focus-appearance (2.4.13), target-size-minimum (2.5.8), reflow (1.4.10), use-of-color (1.4.1), visual-presentation (1.4.8)
9. MDN, prefers-reduced-motion, https://developer.mozilla.org/en-US/docs/Web/CSS/@media/prefers-reduced-motion
10. Vercel, Web Interface Guidelines, https://vercel.com/design/guidelines
11. Vercel, Geist Colors, https://vercel.com/geist/colors
12. Vercel, Geist Typography, https://vercel.com/geist/typography
13. Linear, How we redesigned the Linear UI (part II) (2024-03-28), https://linear.app/now/how-we-redesigned-the-linear-ui
14. Linear, A calmer interface for a product in motion (2026-03-12), https://linear.app/now/behind-the-latest-design-refresh
15. Rauno Freiberg, Invisible Details of Interaction Design (2023-07), https://rauno.me/craft/interaction-design
16. Stripe, Designing accessible color systems (2019-10-15), https://stripe.com/blog/accessible-color-systems
17. Radix Colors, Understanding the scale, https://www.radix-ui.com/colors/docs/palette-composition/understanding-the-scale
18. Radix Colors, Composing a palette, https://www.radix-ui.com/colors/docs/palette-composition/composing-a-palette
19. Radix Colors, Aliasing, https://www.radix-ui.com/colors/docs/overview/aliasing
20. Radix Colors source, `src/light.ts` and `src/dark.ts`, https://github.com/radix-ui/colors/tree/main/src
21. Evil Martians, OKLCH in CSS (2025-09-17), https://evilmartians.com/chronicles/oklch-in-css-why-quit-rgb-hsl
22. shadcn/ui, Theming, https://ui.shadcn.com/docs/theming ; source `apps/v4/content/docs/(root)/theming.mdx`, https://github.com/shadcn-ui/ui
23. shadcn/ui, Tailwind v4, https://ui.shadcn.com/docs/tailwind-v4
24. shadcn/ui, Card source, https://github.com/shadcn-ui/ui/blob/main/apps/v4/registry/new-york-v4/ui/card.tsx
25. Tailwind CSS, Theme variables, https://tailwindcss.com/docs/theme
26. Refactoring UI homepage (free tip and chapter list), https://www.refactoringui.com/
27. Anthropic, Improving frontend design through Skills (2025-11-12), https://claude.com/blog/improving-frontend-design-through-skills
28. AIbase, report of Adam Wathan's 2025-08-07 post (secondary), https://news.aibase.com/news/20365
29. NN/g, Glassmorphism (2024-06-07), https://www.nngroup.com/articles/glassmorphism/
30. NN/g, Icon Usability (2014-07-27), https://www.nngroup.com/articles/icon-usability/
31. Next.js, `create-next-app` template `layout.tsx`, https://github.com/vercel/next.js/blob/canary/packages/create-next-app/templates/app-tw/ts/app/layout.tsx
32. Carbon, Data table usage and style, https://carbondesignsystem.com/components/data-table/usage/ ; https://carbondesignsystem.com/components/data-table/style/
33. Carbon, Motion overview, https://carbondesignsystem.com/elements/motion/overview/
34. NN/g, Executing UX Animations: Duration and Motion Characteristics (2020-02-09), https://www.nngroup.com/articles/animation-duration/
35. NN/g, Data Tables: Four Major User Tasks (2022-04-03), https://www.nngroup.com/articles/data-tables/
36. Butterick's Practical Typography, Line length, https://practicaltypography.com/line-length.html
37. MDN, font-variant-numeric, https://developer.mozilla.org/en-US/docs/Web/CSS/font-variant-numeric
38. Geist font README, https://github.com/vercel/geist-font
39. NN/g, Dark Mode vs. Light Mode (2020-02-02), https://www.nngroup.com/articles/dark-mode/
40. Lucide icons (repo tree via GitHub API), https://github.com/lucide-icons/lucide/tree/main/icons
41. Internal note `docs/research/2026-12-19-ux-ui-reference-repos.md` (its sources accessed 2026-12-19)
