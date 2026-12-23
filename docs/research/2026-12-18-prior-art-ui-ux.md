# Research: Prior art - UI/UX
Date: 2026-12-18 | Feeds: design system, hero screen mockups | Status: research note

## Question
Which open-source products and component libraries should our three hero screens (run comparison, trace replay with diff, skill report card) learn from? What should we borrow, what should we avoid, and what design-system stack and process fit a solo builder who must meet WCAG AA, dark mode, keyboard-first use and LCP < 2.5 s?

## Bottom line (5-10 lines)
1. The domain has converged on one stack: Langfuse, Opik and Laminar all ship Radix Dialog + cmdk + TanStack Table + Tailwind, and Opik/Laminar use lucide-react [4][11][15]. Copying that stack lowers risk and makes peer code easy to read.
2. Recommendation: shadcn/ui (copied source, MIT) on Tailwind v4 `@theme` tokens in OKLCH, TanStack Table v9 + TanStack Virtual, cmdk, Lucide icons, Geist Sans/Mono, hand-rolled SVG (or visx) for spread charts, and `@git-diff-view/react` for text diffs [27][32][37][36][45][33][40].
3. Nobody in the domain shows repeat-level spread well. Phoenix shows repetitions as cards [9], Opik computes a flaky-item rate and trial std but documents them in the SDK, not the UI [12], and Inspect sorts by sample across epochs [1]. Making every repeat visible in each cell is where we can stand out.
4. With 3 repeats, a box plot is dishonest decoration because there are no meaningful quartiles. Show every repeat as a dot, plus k/n and an interval. Never use bars with error bars [53].
5. For the comparison screen, the strongest pattern is a baseline-relative table: a chosen baseline, improved/regressed counts in each column header, a click to filter to regressions, and a side peek into the trace (LangSmith [50], Braintrust [49], Langfuse [5]).
6. For the trace screen, borrow Laminar's transcript-first view with a tree toggle and a timeline strip [16], plus Sentry's waterfall with pinnable attribute columns [20]. I found no reference that aligns two agent traces step by step. That is our design problem to solve.
7. Process: work code-first with real recorded fixture data. For a solo builder with an existing component library, Figma is mostly overhead (see Process).
8. Licenses vary a lot. Phoenix is ELv2, Sentry is FSL, and Grafana and Dub are AGPL. Read their code for ideas but do not copy it into an Apache-2.0 repo (see A).

## Selection criteria
Ranked: (1) domain closeness (evals, traces, experiment comparison); (2) quality of the data-dense UI; (3) accessibility signals (primitives used, documented keyboard support); (4) a license that lets us read and learn, with copying allowed only under MIT/Apache/ISC; (5) maintenance (pushed within the last 30 days as of 2026-12-18, per the GitHub API [48]). Products that failed (1) and (2) were dropped even when popular. Dub and Cal.com/Cal.diy were considered and dropped: they are marketing-heavy SaaS UIs, far from our domain, and Cal.com moved its production code private in April 2026, leaving `calcom/cal.diy` (MIT) as the public fork [23][24]. Agenta (MIT outside `ee/`) was dropped for lack of a documented comparison UI I could verify [26]. PostHog (MIT outside `ee/`) was dropped because it is product analytics, not evals or traces [25].

Repo snapshot (GitHub API, 2026-12-18 [48]; stars rounded):

| Repo | License (verified from LICENSE file) | Stars | Last push |
|---|---|---|---|
| UKGovernmentBEIS/inspect_ai | MIT | 3.6k | 2026-12-18 |
| langfuse/langfuse | MIT outside `ee/` dirs | 38.8k | 2026-12-18 |
| Arize-ai/phoenix | Elastic License 2.0 (source-available) | 12.7k | 2026-12-18 |
| comet-ml/opik | Apache-2.0 | 23.7k | 2026-12-18 |
| promptfoo/promptfoo | MIT | 28.6k | 2026-12-18 |
| lmnr-ai/lmnr (Laminar) | Apache-2.0 | 3.6k | 2026-12-17 |
| stanford-crfm/helm | Apache-2.0 | 3.0k | 2026-09-01 |
| getsentry/sentry | FSL-1.1-Apache-2.0 (source-available) | 46.0k | 2026-12-18 |
| grafana/grafana | AGPL-3.0 | 78.6k | 2026-12-18 |

## A. Domain products (one subsection each)

### A1. Inspect AI log viewer (closest domain match)
- URL: https://inspect.aisi.org.uk/log-viewer.html [1]. The viewer source lives in a git submodule, `meridianlabs-ai/ts-mono` (MIT, `apps/inspect`), which uses React 19, TanStack Table v9, TanStack Virtual, CodeMirror, Zustand and Prism [2][3].
- Borrow: the sample list with an **Answer** column (it exposes extraction failures at a glance), per-sample **Messages / Scoring / Metadata** tabs, a **Scores** filter (for example "Incorrect only"), and a **Sort** picker whose "by sample" mode groups all epochs (repeats) of one sample together [1]. That last mode is exactly the "show all repeats" view we need. Also borrow the **Info** panel that shows git revision and token usage as provenance [1].
- Do not copy: it has no built-in run comparison (the docs point to the API and dataframes instead) [1]. It is a viewer for one run, so it would be a poor base for our comparison screen.
- Accessibility: no keyboard shortcuts are documented [1]. Unverified beyond that.
- Strategic note: we will probably build on Inspect (ADR #1). Its viewer can be bundled as static files [1], which is a free "raw log" escape hatch for our read-only demo.

### A2. Langfuse
- URL: https://github.com/langfuse/langfuse [4]. Reported as acquired by ClickHouse in January 2026 [7] (announcement title and LICENSE copyright seen; terms not read). Web stack: Next.js 16, React 19, Tailwind 4, Radix, cmdk, TanStack Table and Virtual [4].
- Borrow: the **Experiments** table, then select runs, then **Compare**, which shows each dataset item's outputs and scores side by side. Clicking an output opens its trace in a **peek** side panel without leaving the table [5][6]. Search-syntax score filters such as `scores.similarity:<0.2` [5].
- Do not copy: the docs describe no explicit delta columns, regression highlighting or charts [5]. The comparison is raw side-by-side, which leaves the reader to do the arithmetic.
- License: MIT outside the `ee/` directories. Copy nothing from `ee/` [4].

### A3. Arize Phoenix
- URL: https://github.com/Arize-ai/phoenix [8]. Frontend (`js/app`): React 19, **react-aria-components**, Relay, Emotion, TanStack Table v9, Recharts 3, CodeMirror [8].
- Borrow: the experiment **compare slideover with repetitions**: each repeat gets its own card, and a sidebar shows or hides individual repetitions [9]. A repetition-number column appears only when the base experiment has more than one repetition [10]. This is the only domain UI I found that treats repeats as first-class.
- Do not copy code: ELv2 forbids offering it as a hosted service and is not OSI open source [8]. Treat it as reference only.
- Accessibility: building on React Aria is the strongest a11y signal in this group [8][31].

### A4. Comet Opik
- URL: https://github.com/comet-ml/opik [11]. Frontend: React 19, TanStack Router and Table, Radix, cmdk, Recharts, lucide-react, Tailwind 3 [11].
- Borrow: the data model more than the visuals. `trial_count` repeats each item, and a `flakiness` score emits `<metric>_flaky_item_rate` and `<metric>_trial_std` [12]. "Flaky item rate" is a metric our report card should show.
- Do not copy: per the docs, flakiness detail is read through the SDK and is not surfaced in a designed UI [12]. Confirmed in docs only. I did not inspect the UI.
- License: Apache-2.0, so copying is allowed with attribution [11].

### A5. promptfoo web viewer
- URL: https://www.promptfoo.dev/docs/usage/web-ui/ [14]. App: React 19, TanStack Table, Chart.js, Vite [13].
- Borrow: the **Display mode** quick filter (All, Failures, Passes, Errors, **Different**, Highlights). "Different" is a great idea for baseline vs skill. Also borrow viewer state synced to the URL (`filterMode`, `search`), `Cmd/Ctrl+K` eval selector, `Esc` to clear, and table settings with zoom 50-200% and toggles for tokens, latency and cost [14].
- Do not copy: hover-only cell actions (Pass/Fail/Score overrides) [14]. Hover-only actions fail keyboard and touch users, and our demo is read-only anyway.
- License: MIT [13].

### A6. Laminar (best trace-viewer reference)
- URL: https://github.com/lmnr-ai/lmnr [15]. Docs: https://laminar.sh/docs/platform/viewing-traces [16]. Stack: Next.js 16, Tailwind 4, Radix, cmdk, TanStack Table and Virtual, Recharts 3 [15].
- Borrow: **Transcript** as the default view (the agent run reads as a conversation), with sub-agent calls as collapsible cards showing duration, token and cost badges. Also borrow the **Tree** toggle for structure and a **Timeline** strip toggled from the header, where you drag to filter the transcript to a time range. A detail pane opens on the right for any selected span [16].
- Do not copy: vendor docs are self-reported [16], and Cmd+scroll zoom has no keyboard equivalent documented.
- License: Apache-2.0 [15].

### A7. HELM frontend (leaderboard + per-instance)
- URL: https://github.com/stanford-crfm/helm (`helm-frontend`: React 18, Tremor, Recharts) [17].
- Borrow: the two-level information architecture. A web leaderboard compares models and benchmarks, and a separate UI inspects individual prompts and responses [18]. This is the right model for the skill report card linking down to task-level evidence.
- Do not copy: I could not verify how HELM shows uncertainty, because the live site is client-rendered and fetching it returned no content. Its last push was 2026-09-01, so it is slower-moving [48].

### A8. Sentry trace view (source-available)
- URL: https://docs.sentry.io/concepts/key-terms/tracing/trace-view/ [20]. Code: https://github.com/getsentry/sentry under **FSL-1.1-Apache-2.0**. That license is not open source until each release converts to Apache-2.0 after two years [19]. Read only, do not copy.
- Borrow: the waterfall, which lists operations on the left and duration bars on the right with errors marked inline. In the span side panel you can **Pin to waterfall** any attribute as a column (for example tokens or cost per step). **Time compression** collapses idle gaps. Shareable URLs keep highlighted rows [20].
- Do not copy: a pure waterfall suits latency debugging. Our users first ask "what did the agent do differently?", so transcript comes first and waterfall second.

### A9. Grafana + Saga design system
- URL: https://grafana.com/developers/saga/about/overview/ [22]. Code: AGPL-3.0 [21]. Read only.
- Borrow: tokens split into primitive and semantic tiers per mode (the `@grafana/design-tokens` proof of concept), and a published component library (`@grafana/ui`) documented in Storybook [22]. Mostly relevant because we will build Grafana dashboards anyway.
- Do not copy: Grafana's panel chrome is built for operations wall screens and is far denser and noisier than a results explorer needs.

## B. Design systems and components (one subsection each)
Versions and licenses come from the npm registry on 2026-12-18 [47] unless another source is cited.

### B1. shadcn/ui
- https://github.com/shadcn-ui/ui (MIT, 130.9k stars, CLI `shadcn@4.24.1` released 2026-12-04) [27][48].
- Borrow: you own the copied component source. Tokens come as semantic pairs (`--primary` / `--primary-foreground`, `--chart-1..5`, `--ring`) in OKLCH, exposed through Tailwind v4 `@theme inline`. Dark mode is the same tokens overridden under `.dark`. One `--radius` token derives the rest via `calc()` [28].
- Note: since **July 2026, Base UI is the default primitive library**. Radix is "not being deprecated", and components ship for both (`-b radix`) [29].
- Avoid: shipping the default neutral look unchanged. It reads as "template". Tune the tokens.

### B2. Radix Primitives / Base UI
- Radix: MIT, 19.8k stars, pushed 2026-12-17. It now ships as a single `radix-ui` package (v1.9.1) [30][47][48]. It follows WAI-ARIA practices, manages focus, and is tested with assistive tech, but you still supply labels [30]. Base UI: `@base-ui/react` 1.9.0, MIT [47].
- Choice: pick one and never mix. Domain peers use Radix [4][11][15]. The shadcn default is now Base UI [29]. Either is defensible. See Recommendation.

### B3. React Aria (Adobe)
- https://react-aria.adobe.com/ (`react-aria-components` 1.23.0, Apache-2.0) [31][47]. It claims "over 50 components", follows ARIA APG, is tested with screen readers, supports touch screen readers, and ships 30+ locales [31].
- Use as a fallback for the hardest widgets (grid with keyboard cell navigation, tree) if shadcn primitives fall short. Phoenix proves it works in this domain [8]. Downside: a second styling model next to shadcn.

### B4. Tailwind CSS v4 theme tokens
- https://tailwindcss.com/docs/theme (MIT, v4.3.5 released 2026-11-06) [32][48]. `@theme` variables generate utilities by namespace (`--color-*`, `--spacing`, `--radius-*`, `--font-*`, `--text-*`, `--shadow-*`). `--color-*: initial` wipes the default palette. Defaults are OKLCH [32].
- Borrow: wipe the defaults so only our tokens exist. That enforces "no magic numbers" mechanically.

### B5. GitHub Primer (token architecture reference)
- https://primer.style/product/getting-started/foundations/color-usage; `@primer/react` 38.50.0, MIT [34][47].
- Borrow: three tiers (base, functional, component), with functional tokens preferred. Names follow `fgColor-default` / `bgColor-muted` / `borderColor-*`. The neutral scale runs 0-13 and is **inverted between light and dark** so functional tokens are shared. Usage bands: steps 0-5 for backgrounds, 7-8 for borders, 9-10 for text, with minimum steps defined for 4.5:1 text contrast [34]. This is the most rigorous public token write-up I found.

### B6. IBM Carbon (data-table guidance)
- https://carbondesignsystem.com/components/data-table/usage/; `@carbon/react` 1.123.0, Apache-2.0 [35][47].
- Borrow: density tokens with fixed row heights (xs 24, sm 32, md 40 default, lg 48, xl 64 px). Header, toolbar and batch-bar heights match the row height. Toolbar is capped at 5 actions. Sort has three states and shows an icon only on the sorted column [35]. Use 32 px (sm) as our default to stay "dense but calm".

### B7. cmdk (command palette)
- https://github.com/dip/cmdk (MIT, v1.1.1) [36][47]. Unstyled. Its Dialog composes Radix Dialog. Labelling and ARIA were tested with VoiceOver. No virtualization, but "good performance up to 2,000-3,000 items" [36].
- Warning: last release 2025-03-14 and last push 2025-10-29 [48]. It is slow-moving but used by Langfuse, Opik and Laminar [4][11][15]. It is acceptable for us because the palette will hold far fewer than 2,000 items.

### B8. TanStack Table v9 + TanStack Virtual
- `@tanstack/react-table` 9.3.1 and `@tanstack/react-virtual` 3.15.3, both MIT [37][47]. Headless: sorting, filtering, grouping, aggregation, row selection, and "virtualizable" [37]. Used by Inspect, Phoenix, Langfuse, Opik and Laminar [3][8][4][11][15].
- Borrow: headless means we keep real `<table>`/`<th scope>` semantics. Virtualize only above roughly 200 rows (a threshold to measure, not a sourced number), because virtualization hurts find-in-page and screen readers.

### B9. Diff viewers
- **@git-diff-view/react** (MIT, 0.1.8, 744 stars): split and unified views, Shiki/Lowlight/Lezer highlighting through HAST, SSR and RSC support, web-worker processing, line widgets [40][47]. Best fit for Next.js. Pre-1.0 and small community is a real risk.
- **react-diff-viewer-continued** (MIT, 4.4.0, 239 stars): split/unified, word diff on by default, folds unchanged lines, `infiniteLoading` virtualization, structural JSON/YAML diff. Styled with Emotion [39][47]. Emotion adds a second styling system next to Tailwind.
- **diff2html** (MIT, 3.8.17): renders unified-diff text to HTML [41][47]. Good for static report pages.
- **Monaco diff editor** (MIT, 0.58.0): the README says it is **not supported in mobile browsers** [38]. Reject it for a mobile-first public demo.

### B10. Charts for distributions
- **Observable Plot** (ISC, 0.6.19) [44][47]: grammar-of-graphics SVG, a natural fit for strip/dot plots. Its box/dot/tick marks are from memory: the docs page returned HTTP 429 today, so unverified for 2026.
- **visx** (MIT, 4.0.0, last push 2026-06-22) [43][47][48]: low-level React and D3 primitives, with full control over SVG and ARIA.
- **Recharts** (MIT, 3.11.3) [42][47]: in 3.0 the `accessibilityLayer` (Tab plus arrow keys) became on by default [42]. A known VoiceOver issue remains open in discussion [42]. Built-in box plot support is unverified.
- Verdict: our charts show 3-10 points per cell, so hand-rolled SVG components (or visx) are smaller, easier to make accessible, and avoid a 3rd-party style system. Use Recharts only for the time-series admin charts, if any.

## Closed-source visual references (labelled)
- **CLOSED - LangSmith comparison view** [50]: the first selected experiment is the default "source" and can be changed via "Set as source experiment". Worse runs are red, better runs green. Each column header shows better/worse counts and filters on click. A per-metric "higher is better" setting. Text **Diff** view only when comparing exactly two experiments. Borrow the header counts. Avoid relying on colour alone (red/green fails for common colour-vision deficiencies) [54].
- **CLOSED - Braintrust** [49]: **Order by regressions** sorts rows by how far a score regressed versus the comparison. Diff mode shows "Base -> Comparison" threads side by side. Summary statistics appear in column headers.
- **CLOSED - Linear** [51]: themes are generated in LCH from 3 inputs (base, accent, contrast) instead of 98 variables, and a contrast input yields high-contrast themes for free. Brand colour is restrained in the chrome. Inter Display for headings and Inter for body. Navigation density was tested from condensed to spacious. This is the clearest written case for "premium through restraint".

## Recommendation: design system stack
| Concern | Choice | Why / trade-off |
|---|---|---|
| Component base | shadcn/ui, **Radix** flavour (`-b radix`) [29] | Same primitives as Langfuse, Opik and Laminar, so peer code is directly comparable. Base UI is now upstream's default, so this is a reversible call for the owner to confirm. |
| Hard widgets | React Aria only if a grid or tree needs cell-level keyboard nav [31] | Avoid two styling models unless needed. |
| Tokens | Tailwind v4 `@theme` with defaults wiped [32]; three tiers per Primer [34]; semantic pairs per shadcn [28]; colours in OKLCH | One source of truth. Utilities exist only for tokens. |
| Domain tokens | `--arm-baseline`, `--arm-skill`, `--arm-static`, `--delta-better`, `--delta-worse`, `--delta-neutral` | Each needs 3:1 against the surface [54] and a redundant non-colour cue (shape, sign, label). |
| Density | Row 32 px default, 24 px compact (Carbon sm/xs) [35]; 4 px spacing base [32] | Dense but calm. |
| Theming | Light + dark via `.dark` class, default from `prefers-color-scheme`; inverted neutral scale [34]; high-contrast later [51] | Dark mode without duplicating functional tokens. |
| Icons | Lucide (`lucide-react` 1.94.0, ISC) [45][47] | Same as Opik and Laminar. Consistent 24 px grid (unverified spec). |
| Font | Geist Sans + Geist Mono (`geist` 1.10.0, OFL-1.1) [33][47]; tabular numerals for all metrics | Self-hosted, so no font-swap layout shift. Inter (OFL) is the alternative, but its repo was last pushed 2024-11 [46][48]. |
| Table | TanStack Table v9 + Virtual [37] | Industry default in this domain. |
| Palette | cmdk [36] | Slow-moving but adequate. |
| Diff | @git-diff-view/react [40]; fall back to react-diff-viewer-continued [39] | SSR-friendly. Monaco rejected (no mobile) [38]. |
| Charts | Own SVG components (visx if needed) [43] | Tiny N, full a11y control. |

## Hero screen patterns (run comparison, trace diff, report card) with sources

**1. Run comparison (arms x models)**
- Matrix: rows are models (or tasks), columns are arms. One cell shows k/n passed, a dot strip of every repeat, the interval, and cost per pass. Bias for scanning: sort by largest regression [49].
- Baseline-relative: the baseline arm is explicit and switchable. Each column header shows "improved / regressed / unchanged" counts, and clicking a count filters to those rows [50][49].
- Quick filters: All / Failures / **Different between arms** / Flaky. State lives in the URL so every view is a shareable permalink [14][20].
- Drill-down: select a cell to open a side peek with the per-repeat list, then open a trace. The table stays in place [5].
- Repeats: a "group by task across repeats" sort [1], per-repeat cards that can be shown or hidden [9], and a flaky-item rate column [12].

**2. Trace replay with side-by-side diff**
- Two synced columns (baseline | skill) with a transcript as the default; Tree and Timeline are toggles [16]. Steps in the transcript are keyboard-navigable (j/k proposed).
- Step alignment: align on tool-call boundaries and show gaps as explicit "no matching step" spacers. No reference does this for agent traces. Braintrust's side-by-side threads are the closest [49].
- Per step, pin attributes (tokens, cost, latency) as columns [20]. Collapse idle time [20]. Collapse sub-agent cards [16].
- Text diff for tool outputs and final answers uses split view on desktop and unified on mobile. Fold unchanged lines [40][39].
- Tabs per run: Messages / Scoring (input, target, answer, explanation) / Metadata [1].

**3. Skill report card**
- Headline verdict in plain words (a template such as "beat baseline on {k}/{n} tasks; no difference on {m}; worse on {j}", filled only from recorded runs), with the interval, not a single score. Negative results are shown with the same visual weight as positive ones.
- Leaderboard-to-instance drill-down: card, then task table, then trace [18].
- Provenance block on every card: model IDs, run date, skill hash, harness version, and run IDs linking to the results registry. Inspect's Info panel (git revision, token usage) is the precedent [1].
- Cost per pass and flaky rate sit next to pass rate [12]. Wording follows CLAUDE.md: "no findings under these tests", never "secure".

## Showing variance honestly
- **Show every repeat.** With n = 3 to 10, plot all points (strip/dot plot). Do not draw box plots: quartiles of 3 points are not meaningful (my reasoning, not sourced).
- **No bars with error bars.** Viewers judge values inside a bar as more likely ("within-the-bar bias"), and error bars are ambiguous about what they encode. Use dots, gradient or interval marks instead [53].
- **Label the interval type** on every chart ("95% CI", "range", "SE"). Error bars are ambiguous otherwise [53]. Miller recommends reporting standard error under each score, clustered SE when questions are related, and **paired** comparisons between arms on the same tasks [52]. Our baseline-vs-skill design is naturally paired.
- **Pass rates at small n:** a normal-approximation interval misbehaves near 0% and 100%. Use a Wilson or exact binomial interval (standard statistics; choose and record it in an ADR).
- **Deltas:** show the paired difference with its interval. Grey it out ("no detectable difference") when the interval crosses 0. Colour is a secondary cue to sign and text [54].
- **Contrast:** dots, interval lines and focus rings need at least 3:1 against adjacent colours (WCAG 2.2 SC 1.4.11) [54]. Text needs 4.5:1 (SC 1.4.3) [55].
- **Text alternative:** every chart gets a visible "k of n passed; range a-b" caption and a table toggle, so screen readers do not depend on SVG navigation (Recharts' VoiceOver issue shows why) [42].

## Four states per screen
| Screen | Loading | Empty | Error | Success |
|---|---|---|---|---|
| Run comparison | Skeleton table with final row heights (zero layout shift) | "No recorded runs for this suite" plus a link to the results registry; never fake rows | Inline banner with the failed request, correlation ID and retry; partial runs marked "partial" per cell | Matrix with baseline set; legend states n and interval type |
| Trace diff | Two-column skeleton sized to step count from metadata | "This run has no trace recorded" (an honest state, e.g. a timed-out run) | Per-column error; the other column still renders | Aligned steps, first divergence auto-scrolled into view |
| Report card | Skeleton of verdict + provenance block | "Not enough runs: needs at least 3 repeats per task" (rule from CLAUDE.md) | Card shows which run IDs failed to load | Verdict, spread, cost per pass, provenance, links down |
| Command palette | Inline spinner in the list | "No matches"; suggest filters | "Search unavailable"; navigation commands still work | Ranked results, keyboard-only operable [36] |

## Process: design before build
1. **Flow** (text, 30 min per screen): goal, steps, edge cases, the four states. Write it in a markdown file next to the mockup.
2. **Wireframe**: pen and paper or a low-fidelity grid. Answer only "what is in which region at 375 px and 1440 px?"
3. **Mockup**: a static Next.js route rendered from **real recorded fixture JSON** (Experiment 0 output, no lorem ipsum), built with the real tokens and components. Review screenshots in light and dark at 375 and 1440 px.
4. **Code**: promote the mockup route into the feature, then add data fetching, states, tests, and Lighthouse in CI.

Figma vs code-first, bluntly: for a solo builder with shadcn and Tailwind tokens, **code-first wins**. A Figma mockup is a second source of truth that drifts from the tokens on day one. It cannot render real variance data or real traces, and every pixel gets built twice. Figma (or any canvas tool) is worth it only for early divergent exploration, the "hundreds of screens" phase Linear describes [51], or when a reviewer needs to comment without running code. Even then, cap it at greyscale frames. Linear's other process lesson does transfer: stress-test a design against every view type (empty, huge, mobile, dark) before engineering [51]. Figma pricing and plan limits were not checked: unverified.

## Glossary
- **Arm**: one experimental condition (baseline, skill, static analyzer).
- **Repeat / epoch / trial / repetition**: the same task run again under the same config. Inspect, Opik and Phoenix each use a different name for it [1][12][9].
- **Headless library**: supplies logic and state but no markup or styles (TanStack Table, cmdk).
- **Design token**: a named design value (colour, spacing) stored once and referenced everywhere.
- **Semantic (functional) token**: a token named by role (`fg-muted`), not by value (`gray-7`) [34].
- **OKLCH / LCH**: perceptually uniform colour spaces, so equal lightness looks equally light across hues [51][32].
- **Strip plot**: every observation drawn as a dot along one axis.
- **Within-the-bar bias**: the tendency to read values inside a bar as more likely [53].
- **Paired comparison**: comparing two arms on the same tasks, which cancels task difficulty [52].
- **Peek panel**: a side panel showing detail without navigating away from a table.
- **Source-available**: code is public but the licence restricts use (ELv2, FSL). Not OSI open source.
- **LCP**: Largest Contentful Paint, the time until the largest visible element renders.

## Confidence / what I could not verify
- High: licenses (read from LICENSE files via the GitHub API), versions (npm registry), star counts and push dates (GitHub API, 2026-12-18).
- Medium: UI feature descriptions. These come from vendor docs fetched today [1][5][9][12][14][16][20][49][50]. I did not run any product, and docs can lag the UI.
- Not verified: HELM's uncertainty display (client-rendered site); Observable Plot mark list (HTTP 429); Recharts box-plot support; Lucide grid spec; Figma pricing; whether `@vercel/geistcn` (named on the Geist page [33]) is public (it returned 404 on public npm [47]); Vercel dashboard patterns (dropped for lack of a source).
- My own judgment, not sourced: the claim that box plots mislead at n = 3, the virtualization threshold, the step-alignment approach, and the Figma verdict.

## Sources (numbered: title, URL, accessed 2026-12-18)
1. Inspect AI - Log Viewer, https://inspect.aisi.org.uk/log-viewer.html
2. UKGovernmentBEIS/inspect_ai (repo, .gitmodules, workflows), https://github.com/UKGovernmentBEIS/inspect_ai
3. meridianlabs-ai/ts-mono (apps/inspect/package.json), https://github.com/meridianlabs-ai/ts-mono
4. langfuse/langfuse (LICENSE, web/package.json), https://github.com/langfuse/langfuse
5. Langfuse - Compare experiments, https://langfuse.com/docs/evaluation/experiments/compare-experiments
6. Langfuse - Experiments via UI, https://langfuse.com/docs/evaluation/experiments/experiments-via-ui
7. Langfuse joins ClickHouse, https://langfuse.com/blog/announcing-acquisition
8. Arize-ai/phoenix (LICENSE, js/app/package.json), https://github.com/Arize-ai/phoenix
9. Phoenix release note 09.23.2025 - Repetitions in experiment compare slideover, https://arize.com/docs/phoenix/release-notes/09-2025/09-23-2025-repetitions-in-experiment-compare-slideover
10. Phoenix release note 10.06.2025 - Paginate compare experiments, https://arize.com/docs/phoenix/release-notes/10-2025/10-06-2025-paginate-compare-experiments.md
11. comet-ml/opik (apps/opik-frontend/package.json), https://github.com/comet-ml/opik
12. Opik - Evaluate your LLM application, https://www.comet.com/docs/opik/evaluation/evaluate_your_llm
13. promptfoo/promptfoo (src/app/package.json), https://github.com/promptfoo/promptfoo
14. promptfoo - Web viewer, https://www.promptfoo.dev/docs/usage/web-ui/
15. lmnr-ai/lmnr (frontend/package.json), https://github.com/lmnr-ai/lmnr
16. Laminar - Viewing traces, https://laminar.sh/docs/platform/viewing-traces
17. stanford-crfm/helm (helm-frontend/package.json), https://github.com/stanford-crfm/helm
18. HELM documentation, https://crfm-helm.readthedocs.io/en/latest/
19. getsentry/sentry (LICENSE.md, FSL-1.1-Apache-2.0), https://github.com/getsentry/sentry
20. Sentry - Trace View, https://docs.sentry.io/concepts/key-terms/tracing/trace-view/
21. grafana/grafana, https://github.com/grafana/grafana
22. Grafana Saga design system - Overview, https://grafana.com/developers/saga/about/overview/
23. Cal.diy repo and Cal.com blog "Cal.diy: open source to closed source", https://github.com/calcom/cal.diy and https://cal.com/blog/cal-diy-open-source-to-closed-source
24. dubinc/dub.link (LICENSE.md), https://github.com/dubinc/dub.link
25. PostHog/posthog (LICENSE; considered, not selected), https://github.com/PostHog/posthog
26. Agenta-AI/agenta (LICENSE), https://github.com/Agenta-AI/agenta
27. shadcn-ui/ui, https://github.com/shadcn-ui/ui
28. shadcn/ui - Theming, https://ui.shadcn.com/docs/theming
29. shadcn/ui changelog - July 2026: Base UI as the Default, https://ui.shadcn.com/docs/changelog/2026-07-base-ui-default
30. Radix Primitives - Accessibility, https://www.radix-ui.com/primitives/docs/overview/accessibility (repo https://github.com/radix-ui/primitives)
31. React Aria, https://react-aria.adobe.com/ (repo https://github.com/adobe/react-spectrum)
32. Tailwind CSS - Theme variables, https://tailwindcss.com/docs/theme (repo https://github.com/tailwindlabs/tailwindcss)
33. Vercel Geist - Introduction, https://vercel.com/geist/introduction (font repo https://github.com/vercel/geist-font)
34. Primer - Color usage, https://primer.style/product/getting-started/foundations/color-usage
35. Carbon - Data table usage, https://carbondesignsystem.com/components/data-table/usage/
36. dip/cmdk, https://github.com/dip/cmdk
37. TanStack Table, https://github.com/TanStack/table ; TanStack Virtual, https://github.com/TanStack/virtual
38. microsoft/monaco-editor (README FAQ), https://github.com/microsoft/monaco-editor
39. Aeolun/react-diff-viewer-continued, https://github.com/Aeolun/react-diff-viewer-continued
40. MrWangJustToDo/git-diff-view, https://github.com/MrWangJustToDo/git-diff-view
41. rtfpessoa/diff2html, https://github.com/rtfpessoa/diff2html
42. recharts/recharts (3.0.0 release notes; discussion #4662), https://github.com/recharts/recharts/releases and https://github.com/recharts/recharts/discussions/4662
43. airbnb/visx, https://github.com/airbnb/visx
44. observablehq/plot, https://github.com/observablehq/plot
45. lucide-icons/lucide (LICENSE ISC), https://github.com/lucide-icons/lucide
46. rsms/inter, https://github.com/rsms/inter
47. npm registry metadata (`npm view <pkg> version license`), https://www.npmjs.com/
48. GitHub REST API repository metadata (license, stargazers_count, pushed_at), https://api.github.com/repos/
49. Braintrust - Interpret evaluation results (CLOSED product), https://docs.braintrust.dev/guides/evals/interpret
50. LangSmith - Compare experiment results (CLOSED product), https://docs.langchain.com/langsmith/compare-experiment-results
51. Linear - How we redesigned the Linear UI (CLOSED product), https://linear.app/now/how-we-redesigned-the-linear-ui
52. Miller, E. "Adding Error Bars to Evals: A Statistical Approach to Language Model Evaluations", arXiv:2411.00640, https://arxiv.org/abs/2411.00640
53. Correll, M. and Gleicher, M. "Error Bars Considered Harmful", IEEE TVCG 20(12), 2014, https://graphics.cs.wisc.edu/Papers/2014/CG14/Error%20Bars%20Considered%20Harmful%20Exploring%20Alternate%20Encodings%20for%20Mean%20and%20Error.pdf
54. W3C - Understanding SC 1.4.11 Non-text Contrast (WCAG 2.2), https://www.w3.org/WAI/WCAG22/Understanding/non-text-contrast.html
55. W3C - WCAG 2.2, https://www.w3.org/TR/WCAG22/
