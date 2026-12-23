# Research: UX/UI reference repos for Intake
Date: 2026-12-19 | Feeds: Intake screen flows, design system, mockups | Status: research note (no decisions made)

## Bottom line
1. No single open-source product covers Intake's six screens. The best references are Paperless-ngx for the inbox, Label Studio and Unstract for review, Langfuse for the keyboard review queue, Trigger.dev and Hatchet for runs and replay, Stripe and Dub for webhook delivery logs, and Twenty and Infisical for API keys and connections [1-14].
2. Licences decide what we may copy. The MIT or Apache-2.0 references (Label Studio, Trigger.dev, Hatchet, shadcn/ui, and Langfuse and Infisical outside `ee/`) can be copied with attribution. Paperless-ngx is GPL-3.0. Plane, Papra, Documenso, Dub, Twenty, Unstract and Windmill are AGPL, and Inngest is SSPL, so those are **ideas only** [15].
3. Review screen: put the page image and the form side by side, so hovering a field highlights its box. Order fields so the ones flagged by rules come first. Langfuse-style keys: arrows, 1-9, Cmd+Enter to approve and go to the next document, `?` for a cheatsheet [2][3][4].
4. Viewer: pre-render pages to PNG in the pipeline and draw the boxes as an SVG overlay. This needs no pdf.js worker, works on a static Vercel site, and avoids the stale highlighter libraries (both last pushed 2024-11-22) [15][16].
5. Webhooks: copy the shape of Stripe's "Event deliveries" screen (status, attempts with HTTP code, next retry time, manual retry) and Dub's "Send test event" and auto-disable. Sign with Standard Webhooks headers [7][8][10].

## Repo snapshot (GitHub API via `gh api`, accessed 2026-12-19 [15])
| Repo | Licence (LICENSE file read) | Stars | Last push | Copy code? |
|---|---|---|---|---|
| paperless-ngx/paperless-ngx | GPL-3.0 | 49.5k | 2026-12-19 | No (copyleft) |
| HumanSignal/label-studio | Apache-2.0 | 28.9k | 2026-12-19 | Yes |
| langfuse/langfuse | MIT outside `ee/` | 38.8k | 2026-12-19 | Yes (not `ee/`) |
| Zipstack/unstract | AGPL-3.0 | 7.5k | 2026-12-19 | No |
| triggerdotdev/trigger.dev | Apache-2.0 | 17.0k | 2026-12-18 | Yes |
| hatchet-dev/hatchet | MIT | 8.5k | 2026-12-18 | Yes |
| svix/svix-webhooks | MIT | 3.5k | 2026-12-18 | Yes (server only) |
| standard-webhooks/standard-webhooks | Apache-2.0 | 1.9k | 2026-12-04 | Yes |
| dubinc/dub | AGPLv3 (+ separate `ee` licence) | 25.3k | 2026-12-17 | No |
| Infisical/infisical | MIT outside `ee/` | 34.3k | 2026-12-19 | Yes (not `ee/`) |
| twentyhq/twenty | AGPLv3; `twenty-ui` package is MIT | 62.4k | 2026-12-19 | Only `twenty-ui` |
| shadcn-ui/ui | MIT | 131.0k | 2026-12-19 | Yes |
| makeplane/plane | AGPL-3.0 | 64.4k | 2026-12-19 | No |
| papra-hq/papra | AGPL-3.0 | 5.9k | 2026-12-18 | No |
| documenso/documenso | AGPL-3.0 | 16.1k | 2026-12-18 | No |
| inngest/inngest | SSPL with Apache-2.0 future licence | 6.1k | 2026-12-19 | No |
| calcom/cal.diy | MIT | 51.0k | 2026-11-13 | Dropped (see below) |

## Reference cards
Stacks come from each repo's frontend `package.json`, read via `gh api` on 2026-12-19 [15].

| # | Reference | Stack / components | Patterns to borrow (concrete) | One weakness |
|---|---|---|---|---|
| 1 | **Paperless-ngx** [1][15] (Intake screen 1) | Angular 22, ng-bootstrap, Bootstrap 5, pdfjs-dist 6.5 | An **inbox tag** on every new document, removed when it has been handled. **Saved views** pinned to the dashboard. **Bulk editor** that appears once rows are selected. **Drag-and-drop anywhere** to upload. **`Shift+?`** shows only the hotkeys valid in the current area. AI suggestions fetched automatically for inbox documents. "Processed mails" list that dedupes email intake by message UID. | Angular/Bootstrap, so nothing transfers to our React code. Visually busy. |
| 2 | **Label Studio** OCR template [2][15] (screen 2) | React 18, Tailwind 3, Radix, **antd 4**, MobX, **react-konva** (canvas regions), pdfjs-dist, cmdk | **Region list ("Outliner") linked to the image**: each box has its own text field, so text can be edited "without relying on the image". **Required fields** warn before submit. Hotkeys can be remapped per account or through an `EDITOR_KEYMAP` env var. | Three UI systems at once (antd + Radix + Tailwind). A lesson in what to avoid. |
| 3 | **Langfuse** annotation queues, experiment compare, public demo [3][17][18] (screens 2, 5, 6) | Next.js, Radix, cmdk, TanStack Table (per our 2026-12-18 note [17]) | **Arrow keys** step between items and fields. **1-9** picks an option. **Cmd/Ctrl+Enter** completes and advances. **`?`** opens a cheatsheet. Shortcuts are **suppressed while typing** in a field. **Bulk "Add to queue"** from a table selection. Compare experiments item by item, with a **peek side panel**. A **public demo project with real data** and no sign-up. | The compare view has no delta or regression highlighting [17]. |
| 4 | **Unstract** Human Quality Review [4] (screens 1, 2) | AGPL; HQR is an **enterprise-only** feature | Closest to our domain. **Click an extracted value to highlight its source text**, double-click to edit. A **"Fetch Next"** queue, so reviewers never pick documents themselves. **Review queue, then a separate Approval queue**. Separate roles for Reviewer and Supervisor. | Closed feature, so we have docs and marketing only, not the code. AGPL. |
| 5 | **Trigger.dev** runs [5][6][15] (screen 3) | Remix, Radix + Headless UI, Tailwind 4, TanStack Table + Virtual, Tabler + Lucide + Heroicons | Runs list with **Status, Task and Created filters** (default **7 days**) and a **Columns** toggle. A **"Replay run" dialog where the payload can be edited** first. **Bulk action** on the selected rows *or* on **"All runs matching your filters"**. A bulk-action page with a **progress panel** ("2 replayed successfully, 0 failed") and **Abort**. A trace view with **log search** and an **"Errors only"** switch. An **inspector** with Overview, Detail, Context and Metadata tabs. | Three icon sets in one app [15]. |
| 6 | **Hatchet** [9][15] (screen 3) | Vite, TanStack Router, Radix (shadcn-style), **reactflow** for DAG views, Tailwind 3, cmdk 0.2 | Replay one run from a page that shows its **input data and failure reason**. Bulk cancel or replay by **IDs or by the same filters as the dashboard**. Failed runs stay visible, which serves as a visible stand-in for a dead-letter queue ("no built-in DLQ"). | Its documentation of the bulk UI is thin [9]. |
| 7 | **Stripe Workbench webhooks** (closed) [7] (screen 4) | n/a | Each endpoint has an **"Event deliveries" tab** showing Delivered, Pending or Failed. An event's **Delivery attempts** list shows the **HTTP status code** and the **time of the next retry**. **Manual retry** per event. **Disable destination** without deleting it. Live mode retries for **up to 3 days with exponential backoff**. | Closed source. Its multi-destination setup flow is more than we need. |
| 8 | **Dub** webhooks [8][15] (screen 4) | AGPL | An **Event Logs tab**, where clicking an event opens a **sheet** with its retry attempts. **"Send test event"** in a ⋮ menu. Retries back off from **12 s, capped at 24 h**. Email at **5, 10 and 15** consecutive failures, **auto-disable at 20**, then "Enable webhook" to restore. | AGPL, so ideas only. |
| 9 | **Svix App Portal + Standard Webhooks** [10][11] (screen 4) | Portal is embeddable (iframe or `svix-react`). Spec is Apache-2.0 | **Master-detail** endpoint portal with an Event Catalog, inspect and **replay**. Spec headers are **`webhook-id`** (doubles as the consumer's idempotency key), **`webhook-timestamp`** (checked against a tolerance to stop replays) and **`webhook-signature`** (`v1,<base64>`). Two signatures are sent during key rotation. | The portal is a hosted service, and I could not verify whether it is open source [10]. |
| 10 | **Twenty** API keys + **Infisical** App Connections [12][13][15] (screen 4) | Twenty: React 19, Base UI, react-data-grid. Infisical: Vite, TanStack Router, Radix + Base UI, Tailwind 4, cmdk, Lucide | Twenty: an API key needs a **name, role and expiry**, is **shown only once**, and **regenerating invalidates the old key immediately**. Infisical: **create a connection inline** inside a setup form "without losing your progress". Connections are **reused** across features through one dropdown. **Org vs project scope**. In-app notice when a sync fails. | Twenty's webhook UX is not documented on that page. Infisical's sync-status UI is not documented [13]. |
| 11 | **shadcn/ui "tasks" example** [14] (screen 1) | MIT; copy-in components | A baseline data table: status and priority columns, "0 of 100 row(s) selected", a rows-per-page control, a per-row "Open menu", and a "View" control. | Generic. Shipping it unchanged looks like a template. |
| 12 | **Evil Martians, 100 dev-tool landing pages** [19] + **Linear Method** [20] (screen 6, process) | n/a | Page order: hero, trust, features as **problem stories** (a plain feature list is "the weakest"), **"How it works" for AI/automation**, curated testimonials, FAQ, then a final CTA. Make the primary CTA specific (not "Get started") with a lighter secondary CTA. A **live embedded UI** is "a strong move" for narrow tools. Linear: **"Purpose-built"**, **"Simple first, then powerful"**, **"Aim for clarity"** (standard terms). | A marketing study, not a usability test. The Linear Method page is process advice and says nothing about keyboard or speed [20]. |

**Considered, not ranked:** Plane (AGPL): inline property edit in table cells, `N` then `I` chord shortcut [21]. Papra (AGPL, SolidJS): email intake to **a generated address** plus tagging rules, a good model for our email ingest [22]. Documenso (AGPL): shadcn + Radix + pdf.js for PDF overlays [23]. Inngest dev server (SSPL): "Test Event" and "Invoke" with a JSON payload [24]. Cal.com: production code went private in 2026 and it is marketing-heavy [17].

## Recommended UX pattern per Intake screen (owner chooses)

### 1. Document inbox / queue
| Option | Plain-language idea | Trade-off |
|---|---|---|
| A. Dense table + faceted filters + bulk bar [14][5] | A spreadsheet-like list with filter chips. Select rows and a toolbar appears. | Best for volume and keyboard use. Can feel cold. |
| B. Email-style split (list left, preview right) | Like Gmail's reading pane. | Fast triage, but cramped on mobile and wastes width on desktop. |
| C. Kanban by status (Plane boards) [21] | Columns: Received, Extracting, Needs review, Done. | Easy to grasp, but it breaks down beyond about 50 cards. |
| D. Saved-view tabs [1] | Presets such as "Needs review", "Failed", "Exported". | Recognition over recall. Pairs with A. |
| E. "Fetch next" queue [4] | The reviewer never chooses. The system serves the next document. | Very efficient, but hides the backlog. |
**Recommend A + D**, with E as the review entry point ("Start reviewing (12)"). Use a peek panel, not navigation, for quick looks [3].

### 2. Document review
| Option | Idea | Trade-off |
|---|---|---|
| A. Split view, synced highlight [4][2] | Page image on the left, form on the right. Hover or focus a field to outline its box, and click a box to focus its field. | The industry norm. Needs about 1280 px. |
| B. Edit on the document | Type into boxes drawn on the page (Label Studio per-region text) [2]. | Direct, but a poor fit for computed fields such as totals. |
| C. Form + per-field crops | Each field shows a small crop of its source region. | Works on mobile. You lose page context. |
| D. Focus mode: flagged fields only | Steps through only the fields that failed rules or have low confidence [3]. | Fastest. Risks missing bad fields that were never flagged. |
**Recommend A with D's ordering:** flagged fields first, `↑/↓` to move between fields, `Cmd+Enter` to approve and go next, `R` to reject with a reason, `?` for help, and keys suppressed while typing [3]. **Confidence display:** lead with the *deterministic reason* ("Total ≠ sum of lines by 4.20") and treat the model score as secondary. That is my judgment and still needs a calibration check in our evals.

### 3. Pipeline / job / run status
| Option | Idea | Trade-off |
|---|---|---|
| A. Stepper per document | Parse, then Extract, Validate, Review, Deliver, each with a duration and status. | Clear for a linear pipeline. |
| B. Trace waterfall + log search + "Errors only" [5] | A developer-grade debugging view. | Powerful, but too much for clients. |
| C. DAG graph [15] | A node graph, as in Hatchet's reactflow view. | Overkill for a linear pipeline. |
| D. Global runs table + replay dialog + bulk replay by filter [5][6][9] | One page for all jobs, with "replay all failed in the last 7 days". | Needed for operations. Hidden from casual users. |
**Recommend A on the document page and D under Settings > Runs**, with B as a tab inside D. Live updates (options): polling every few seconds (simplest), Server-Sent Events, or WebSockets. In recorded mode on Vercel, *replay the recorded timeline* with its real timestamps. That is my reasoning, not from a source.

### 4. Integrations, API keys, webhooks
| Option | Idea | Trade-off |
|---|---|---|
| A. Stripe-style endpoint, then an "Event deliveries" tab [7] | Status per event, attempts with HTTP code, next retry time, Retry button. | The gold standard, more to build. |
| B. Dub-style logs sheet + test event + auto-disable [8] | Lighter, and adds the failure lifecycle. | AGPL, so ideas only. |
| C. Embed Svix App Portal [10] | Buy instead of build. | External dependency. Free-tier limits not verified. Hides our own engineering. |
| D. Reusable connections + inline connect [13] | Google Sheets / CRM OAuth once, then reused by every pipeline. | Needs a connection-health state. |
**Recommend A + B's test event and auto-disable, built ourselves on Standard Webhooks [11], + D for OAuth**. API keys follow Twenty: name, scope, expiry, shown once, regenerate [12].

### 5. Eval / accuracy dashboard
| Option | Idea | Trade-off |
|---|---|---|
| A. Field × run accuracy matrix | Rows are fields (vendor, date, total), columns are runs, cells show accuracy. | Answers "which field is weak?" |
| B. Baseline-relative compare [17] | Pick a baseline run. Headers show improved/regressed counts, and clicking filters to regressions. | Answers "did my change help?" |
| C. Failure browser [17] | A "Failures / Different" quick filter that drills into the exact documents and fields. | Where the learning happens. |
| D. Charts-first dashboard | Line charts over time. | Looks impressive but hides the errors themselves. |
**Recommend A, then B, then C, all linked.** Every number shows its run ID and n, per CLAUDE.md §4.

### 6. Public landing / demo page
| Option | Idea | Trade-off |
|---|---|---|
| A. Static product screenshot [19] | Fast to make. | Proves little. |
| B. Animated product UI (GIF/video) [19] | Shows the flow. | Goes stale with every UI change. |
| C. Live embedded recorded-mode app [19][18] | The real UI, read-only, over real past runs. | Strongest "show, don't tell". We are building it anyway. |
| D. Code snippet (webhook payload + verify code) [19] | Speaks to developers. | Secondary only. |
**Recommend C as the hero, D below it**, followed by "How it works", an evidence block (eval numbers with run IDs), an FAQ, and one specific CTA (for example "Open the demo inbox") with GitHub as the secondary [19].

## Design-system recommendations
| Concern | Recommendation | Source / status |
|---|---|---|
| Colour tokens | OKLCH via Tailwind v4 `@theme`, with the default palette wiped. Use the Radix 12-step semantics: 1-2 app background, 3-5 component background (normal, hover, selected), 6-8 borders and focus ring, 9-10 solid, 11-12 text. Status tokens `--status-{received,processing,review,failed,exported}` each paired with an icon and a label, never colour alone. | [17][25] |
| Contrast | Text 4.5:1, non-text UI and boxes 3:1 (WCAG AA) | [17] |
| Spacing | 4 px base. Table rows 32 px by default, 24 px compact (Carbon sm/xs) | [17] |
| Type scale (proposal) | 12 / 13 / 14 (body) / 16 / 20 / 24 / 30 px. `tabular-nums` for every amount and date column | my proposal |
| Radius | One `--radius` (proposal: 6 px) derived via `calc()`, shadcn-style | [17] |
| Fonts | **Geist Sans + Geist Mono** (OFL-1.1, `geist` 1.10.0). Alternative: **Inter** (OFL-1.1, `@fontsource-variable/inter` 5.3.2; upstream repo last pushed 2024-11-19) | [15][16] |
| Icons | **Lucide** (ISC, `lucide-react` 1.94.0). Alternatives: Tabler (MIT, 3.60.0), Phosphor (MIT, 2.1.10, last npm update 2025-05) | [15][16] |
| Other | cmdk 1.1.1 (MIT, slow-moving), TanStack Table 9.3.1, sonner 2.0.8 (toasts with Undo), nuqs 2.10.3 (filter state in the URL), react-hotkeys-hook 5.4.0 | [16] |

### PDF / image viewers with bounding-box overlay
| Library | Licence | Maintenance (2026-12-19) | Fit |
|---|---|---|---|
| **Pre-rendered PNG + SVG overlay** (our own code) | ours | n/a | **Recommended.** Static-site friendly, boxes in normalised 0-1 coordinates, and zoom via `react-zoom-pan-pinch` (MIT, 4.4.0, updated 2026-11-19). |
| pdf.js / `pdfjs-dist` | Apache-2.0 | 54.3k stars, pushed 2026-12-19; 6.5.438 | The engine under most others. Needs a worker. |
| `react-pdf` (wojtekmaj) | MIT | 11.2k stars, pushed 2026-12-16; 11.1.0 | Good for real PDFs. Skip SSR in Next.js and set `workerSrc` in the same module. An overlay through `inputRef` is my inference. |
| EmbedPDF | Apache-2.0 (viewer); `cloudpdf/server` is FCL; npm `@embedpdf/react-pdf-viewer` says MIT | 4.7k stars, pushed 2026-12-18; core 3.8.0 | Headless, with highlight annotations and search. Licence metadata is inconsistent, so check before adopting. |
| `react-pdf-highlighter` | MIT | 1.4k stars, **last push 2024-11-22**, npm 8.0.0-rc.0 | Text and area highlights plus scroll-to-highlight. **Stale.** |
| `react-pdf-highlighter-extended` | MIT | 112 stars, **last push 2024-11-22** | Stale. |
| `@react-pdf-viewer/core` | custom licence | **Archived 2024-08-19** | Reject. |
| react-konva (canvas) | MIT | 19.3.2, updated 2026-10-15 | What Label Studio uses for drawing regions. Only needed if users *draw* new boxes. |

## Primer: 11 UX principles tied to Intake
| # | Principle | Intake example |
|---|---|---|
| 1 | **Visibility of system status** [26] | Every document always shows a status chip, and the inbox header shows "3 processing". |
| 2 | **Match the real world** [26]; "Aim for clarity" [20] | Label fields "Invoice total", never `total_amount_v2`. |
| 3 | **User control and freedom** [26] | After an approval, a toast offers "Undo" for 5 s instead of an "Are you sure?" dialog. |
| 4 | **Error prevention** [26][2] | Approve stays disabled while a required field is empty, and the reason is shown next to it. |
| 5 | **Recognition rather than recall** [26] | Saved-view tabs and a command palette, so users never have to remember filter syntax. `?` lists the keys [1]. |
| 6 | **Flexibility and efficiency of use** [26] | Novices click buttons. Experts use J/K and Cmd+Enter, and every key also has a visible button. |
| 7 | **Aesthetic and minimalist design / progressive disclosure** [26][27] | Raw OCR text, model prompt and token cost sit behind a "Details" tab. |
| 8 | **Help users recognise, diagnose, recover from errors** [26][7] | Failed webhook: "HTTP 500 from your endpoint, 3 attempts, next retry 14:05", with **Retry now**. |
| 9 | **Response-time limits: 0.1 s / 1 s / 10 s** [28][29] | Status chips update optimistically in under 0.1 s. Skeletons for loads under 10 s. Pipeline runs over 10 s get a stepper with progress. |
| 10 | **Fitts's law** [30] | A large Approve button right below the last field. The bulk bar sits next to the selection. |
| 11 | **Design empty states** (status, learning cue, direct pathway) [31] | Empty inbox: "No documents yet. Forward invoices to inbox+demo@… or drop a PDF here", with "Load sample invoices". |

## Confidence / what I could not verify
- **High:** licences (LICENSE files), stars and push dates (`gh api`, 2026-12-19), npm versions (npm registry, 2026-12-19), and package.json stacks.
- **Medium:** UX features. These come from vendor docs, summarised by a fetch tool. I ran no product, and docs can lag the UI. Paperless docs returned 403 to fetching, so I read `docs/usage.md` from the repo instead.
- **Not verified:** the Unstract HQR UI beyond search-result summaries of its docs (the doc page 404'd on direct fetch). Paperless's live task-status mechanism. Twenty's webhook UI. Infisical's sync-status UI. Whether the Svix App Portal is open source, and its free tier. Hatchet's bulk UI details. The extent of the shadcn tasks example (faceted filters were not visible). EmbedPDF's rendering engine and its MIT-vs-Apache inconsistency. Docling's bounding-box coordinate format, which needs checking before the overlay design. IBM Plex was not checked.
- **My judgment, not sourced:** the type scale and radius values, the claim that kanban breaks past about 50 cards, putting the deterministic reason ahead of model confidence, the recorded-timeline replay, and the PNG + SVG viewer recommendation.
- **Cited from our 2026-12-18 note [17]** (accessed 2026-12-18, not re-fetched today): Langfuse compare, LangSmith/Braintrust/promptfoo patterns, Carbon densities, the shadcn radius token, WCAG ratios, Tailwind OKLCH defaults, and Cal.com going private.

## Sources (accessed 2026-12-19 unless noted)
1. Paperless-ngx `docs/usage.md` (Dashboard, Document List, Keyboard shortcuts, Mail, Zone OCR), https://github.com/paperless-ngx/paperless-ngx/blob/dev/docs/usage.md
2. Label Studio OCR template, https://labelstud.io/templates/optical_character_recognition ; Hotkeys, https://labelstud.io/guide/hotkeys
3. Langfuse annotation queues, https://langfuse.com/docs/evaluation/evaluation-methods/annotation-queues
4. Unstract HITL, https://unstract.com/human-in-the-loop/ ; HQR intro, https://docs.unstract.com/unstract/unstract_platform/human_quality_review/human_quality_review_intro (from search summary)
5. Trigger.dev Replaying, https://trigger.dev/docs/replaying
6. Trigger.dev Bulk actions, https://trigger.dev/docs/bulk-actions
7. Stripe Manage event destinations, https://docs.stripe.com/workbench/webhooks
8. Dub Webhooks, https://dub.co/docs/concepts/webhooks/introduction
9. Hatchet Bulk retries and cancellations, https://docs.hatchet.run/v1/bulk-retries-and-cancellations
10. Svix App Portal, https://docs.svix.com/app-portal
11. Standard Webhooks, https://www.standardwebhooks.com/ ; spec, https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md
12. Twenty APIs, https://docs.twenty.com/developers/extend/capabilities/apis
13. Infisical App Connections, https://infisical.com/docs/integrations/app-connections/overview ; Secret Syncs, https://infisical.com/docs/integrations/secret-syncs/overview
14. shadcn/ui tasks example, https://ui.shadcn.com/examples/tasks
15. GitHub REST API via `gh api repos/<owner>/<repo>`, `/license`, `/contents/<frontend>/package.json`, https://api.github.com/repos/
16. npm registry (`npm view <pkg> version license time.modified`), https://www.npmjs.com/
17. Internal note `docs/research/2026-12-18-prior-art-ui-ux.md` (sources therein, accessed 2026-12-18)
18. Langfuse demo, https://langfuse.com/docs/demo
19. Evil Martians, "We studied 100 dev tool landing pages", https://evilmartians.com/chronicles/we-studied-100-devtool-landing-pages-here-is-what-actually-works-in-2025
20. Linear Method, https://linear.app/method/introduction
21. Plane work items, https://docs.plane.so/core-concepts/issues/overview
22. Papra docs, https://docs.papra.app/
23. Documenso README, https://github.com/documenso/documenso
24. Inngest Dev Server, https://www.inngest.com/docs/dev-server
25. Radix Colors, Understanding the scale, https://www.radix-ui.com/colors/docs/palette-composition/understanding-the-scale
26. NN/g, 10 Usability Heuristics, https://www.nngroup.com/articles/ten-usability-heuristics/
27. NN/g, Progressive Disclosure, https://www.nngroup.com/articles/progressive-disclosure/
28. NN/g, Response Times: 3 Important Limits, https://www.nngroup.com/articles/response-times-3-important-limits/
29. NN/g, Skeleton Screens, https://www.nngroup.com/articles/skeleton-screens/
30. NN/g, Fitts's Law, https://www.nngroup.com/articles/fitts-law/
31. NN/g, Empty States, https://www.nngroup.com/articles/empty-state-interface-design/
