# 0005 Licence: FSL-1.1-ALv2 (Functional Source License, Apache-2.0 future licence)

Status: accepted (2026-12-20)

## Context
- **The goal.** The code should be fully readable and usable, including inside companies, but nobody should sell a competing clone of the current product.
- **Open source cannot do this.** Every OSI open-source licence, AGPL included, allows commercial use, including selling the unchanged code. AGPL keeps all of GPL's copyleft and adds, on top of it, a duty to publish source when a modified version is run as a network service.
- **FSL:**
  - created by Sentry and registered with SPDX as `FSL-1.1-ALv2`;
  - forbids only competing use;
  - each release converts to Apache-2.0 two years after it is published;
  - not OSI-approved (sources: https://fsl.software/ and https://spdx.org/licenses/FSL-1.1-ALv2.html, accessed 2026-12-20). The "Competing Use" wording was re-read on 2026-12-23 and matches this ADR; `LICENSE` is the template from https://github.com/getsentry/fsl.software, unchanged apart from year and licensor.

## Options
1. **Do nothing / simplest:** no licence. All rights reserved: viewable and forkable on GitHub under GitHub's terms, but nobody may legally use it.
2. Apache-2.0 or MIT. Permissive, so competing clones are allowed.
3. AGPL-3.0. Clones are allowed if their source is published, and many companies avoid it.
4. **FSL-1.1-ALv2.** Non-compete for 2 years per release, then Apache-2.0.
5. PolyForm Shield (non-compete forever) or PolyForm Noncommercial (no commercial use at all).

## Decision
Option 4. Public wording calls the project "source-available (FSL)", never "open source".

## Consequences
- Easier: companies and individuals can read, run, modify and use it internally. Competing commercial clones of current versions are not licensed.
- Harder: it is not OSI open source, and some contributors or companies avoid non-OSI licences. Each version becomes Apache-2.0 after 2 years.
- **Changing the licence later:**
  - Future versions can be relicensed at any time while the maintainer is the only copyright holder.
  - Versions already released keep their licence.
  - Code from outside contributors needs their permission to relicense, so a CLA comes before accepting outside contributions (PROJECT.md §17).
- **Dependencies:** MIT, Apache and BSD are fine. No GPL or AGPL code or dependencies, because GPL forbids added restrictions, which conflicts with FSL. LGPL only after review, recorded in an ADR. GPL and AGPL projects are used as design reference only.
- Regret risk in 12 months: the non-OSI label puts off a contributor or employer who would otherwise engage. Mitigation: relicense future versions to Apache-2.0 if adoption matters more than protection.

## Cost
$0 at 1x, 10x and 100x for the licence itself. Enforcement is not free: a DMCA takedown notice handles copies hosted on GitHub at no cost, but a counter-notice restores them unless the owner sues. Anything beyond GitHub, such as a competing hosted service, needs legal action and money.

## Revisit when
Outside contributions begin (adopt a CLA), or the project's goals change (for example, to maximise adoption with Apache-2.0).
