# Eval dataset: CORD v2 (section 3.1, ADR 0016)

Status: code ready; **the snapshot has not been downloaded yet** (that needs the maintainer's go-ahead).
No number in this file is a result. Sizes and counts below are what the source states, with the URL.

## Source and pinned revision
- Dataset: `naver-clova-ix/cord-v2` on the Hugging Face hub, https://huggingface.co/datasets/naver-clova-ix/cord-v2
- Upstream project: https://github.com/clovaai/cord
- **Pinned revision (hub commit): `7f0115a4b758a71d6473b8d085751692da2fef98`**, last changed on the hub
  2022-07-19 (`lastModified` from https://huggingface.co/api/datasets/naver-clova-ix/cord-v2, accessed 2026-12-24).
  The dataset is public and not gated, so fetching needs no token.
- Format: parquet, two columns: `image` (an image struct holding the bytes) and `ground_truth` (a JSON string)
  (https://datasets-server.huggingface.co/info?dataset=naver-clova-ix/cord-v2, accessed 2026-12-24).

## Licence and attribution
- Licence: **Creative Commons Attribution 4.0 International (CC BY 4.0)**. Both the hub card (`license: cc-by-4.0`)
  and the upstream README ("This work is licensed under a Creative Commons Attribution 4.0 International License")
  say so (both accessed 2026-12-24).
- What we do with it: the snapshot is **not committed**. `scripts/fetch_cord.py` downloads it into the gitignored
  `evals/data/cord-v2/raw/`. Anything that shows CORD images, labels or model outputs derived from them carries the
  attribution below (ADR 0016 policy; this is our policy, not a legal conclusion).
- Attribution text (use it as written):

  > Receipt images and labels from CORD v2 (`naver-clova-ix/cord-v2`, revision `7f0115a`) by NAVER Clova AI:
  > S. Park, S. Shin, B. Lee, J. Lee, J. Surh, M. Seo, H. Lee, "CORD: A Consolidated Receipt Dataset for Post-OCR
  > Parsing", Document Intelligence Workshop at NeurIPS 2019. Licensed under CC BY 4.0
  > (https://creativecommons.org/licenses/by/4.0/). Changes: labels mapped to Intake's receipt schema; label
  > corrections and exclusions in overlay `<version>`.
- On the showcase (follow-up 124), which shows Intake's outputs and no CORD labels, the same text up to the licence
  link is followed by this "Changes" line instead (`apps/web/src/lib/attribution.ts`, checked against this file by
  `apps/web/scripts/attribution.test.mjs`):

  > Changes: the fields, checks and outcomes shown are Intake's own outputs from these receipts, not CORD's labels.

## Splits and files (as stated by the source)
Row counts are from https://datasets-server.huggingface.co/size?dataset=naver-clova-ix/cord-v2 (accessed 2026-12-24).
They agree with the upstream README (800 train, 100 dev, 100 test). File sizes and sha256 are the hub's LFS metadata
from https://huggingface.co/api/datasets/naver-clova-ix/cord-v2/tree/7f0115a4b758a71d6473b8d085751692da2fef98/data
(accessed 2026-12-24), copied into `evals/data/cord-v2/manifest.json`.

| Our split | Hub split | Rows | File | Bytes |
|---|---|---|---|---|
| dev | validation | 100 | `data/validation-00000-of-00001-cc3c5779fe22e8ca.parquet` | 242,080,800 |
| test | test | 100 | `data/test-00000-of-00001-9c204eb3f4e11791.parquet` | 234,202,795 |
| train | train | 800 | `data/train-0000{0..3}-of-00004-*.parquet` (4 files) | 1,831,000,677 |

- The default fetch is dev and test only: 476,283,595 bytes (about 476 MB). ADR 0016 uses no training data, so train
  (about 1.83 GB) is fetched only with `--splits train`. The hub states 2,307,284,272 bytes for all six files.
- The upstream README's "over 11,000 receipts" refers to the full collection. Only 1,000 were released, and we use those.

## Fetching (once approved)
Running a configuration on the fetched snapshot: `docs/evals/running.md`.
```
cd apps/api
uv run --with pyarrow python ../../scripts/fetch_cord.py     # dev + test: download, verify, unpack
```
- Each file is downloaded from `https://huggingface.co/datasets/naver-clova-ix/cord-v2/resolve/<revision>/<path>`
  to `raw/<revision>/parquet/`. Its size and sha256 must match the manifest, or the file is deleted and the script
  fails. A copy that already verifies is kept and not downloaded again.
- Unpacking writes `raw/<revision>/<split>/labels.jsonl` (one line per row: `id`, `row`, `image`, and the original
  `ground_truth` string, verbatim) and `images/<id>.png|.jpg`. If a split's row count differs from the one the source
  states, the script fails. `raw/<revision>/fetch.json` records what was fetched and when.
- Sample ids are `cord-v2-<split>-<meta.image_id, 4 digits>`, falling back to the row index if `meta` has no
  `image_id`. A duplicate id fails the unpack.

### Dependency proposal: pyarrow (not added)
The hub ships parquet only, and reading parquet needs a parquet library. **pyarrow** is the reference implementation
and what the hub's own `datasets` library uses. It is needed only once, to unpack (download and verification use the
standard library). Proposal: add `pyarrow` to the apps/api `dev` dependency group when the fetch is approved. Until
then, `uv run --with pyarrow` brings it in for the one command without changing the lockfile. Alternatives: polars or
duckdb (both larger, with no other use here), or the `datasets` library (pulls in far more).

## Fields used and the mapping
`intake_evals.cord.map_gt_parse` maps `ground_truth.gt_parse` onto `intake_schemas.receipt.Receipt`, following
`CORD_V2_FIELDS`:

| CORD `gt_parse` | Receipt |
|---|---|
| `menu.nm`, `menu.cnt`, `menu.unitprice`, `menu.price` | `line_items[].name`, `.quantity`, `.unit_price`, `.price` |
| `sub_total.subtotal_price`, `.tax_price`, `.service_price`, `.discount_price` | `subtotal`, `tax`, `service_charge`, `discount` |
| `total.total_price`, `.cashprice`, `.changeprice` | `total`, `cash`, `change` |

Mapping choices (fixed before any run):
1. **Values stay as labelled strings.** "25.000", "1.500,00" and "1x" are not parsed when loading. The scorer
   normalises the label and the prediction with the same rules (`intake_evals.normalise`, `docs/evals/metric.md`).
   An empty or whitespace-only label becomes null (the schema's rule).
2. **`menu` given as one object** (one item on the receipt) becomes a one-item list. The same applies to `menu.sub`
   and to `sub_total` and `total` given as a list of groups.
3. **A field labelled as a list of strings** (one value spread over several boxes) is joined with a single space, in
   label order.
4. **Section groups are merged.** The same key in two groups with different values is a `CordFormatError` naming the
   document. It is fixed with an overlay entry, never by picking one value silently.
5. **Sub-items (`menu.sub`) are the item's add-ons, never line items of their own** (receipt-v3, the maintainer's
   decision of 2026-12-31; before it they were dropped). They are add-ons or options of the item above them (extra
   toppings, sugar or ice level, a set's parts), and their prices may or may not be included in the parent's price.
   `menu.sub.nm`, `.cnt` and `.price` map to the add-on's name, quantity and price
   (`intake_schemas.receipt.CORD_V2_ADD_ON_FIELDS`); other sub-item keys are dropped and counted, and a sub-item with
   none of the three is dropped as `menu.sub (entry with no mapped field)`. The scorer matches add-ons apart from
   items (`docs/evals/metric.md`, metric-v2).
6. **A menu entry with none of nm/cnt/unitprice/price** is dropped (counted as `menu (entry with no mapped field)`).
7. **Every other labelled field is dropped and counted** per path in `CordSplit.dropped`, so a run can report what was
   not scored:
   - `menu`: `num`, `discountprice`, `itemsubtotal`, `vatyn`, `etc`, `sub.unitprice`, `sub.etc` (and any flat `sub_*`
     keys);
   - `void_menu.*` and `void_total.*` (cancelled lines: not part of what was paid);
   - `sub_total`: `subtotal_count`, `othersvc_price`, `tax_and_service`, `etc`;
   - `total`: `total_etc`, `creditcardprice`, `emoneyprice`, `menutype_cnt`, `menuqty_cnt`.
   - Store and payment fields are not in the release at all, so vendor name cannot be scored (ADR 0016).

## Label overlay
- File: `evals/data/cord-v2/overlay-<version>.json`. **v0 is empty** (no audit has been done) and says
  `"audited": false`. `audited` is required in every overlay. Every run records `overlay_version`, `overlay_sha256`
  and `labels_audited` (from `CordSplit`). The hash catches an edit made without a version bump. A record whose
  `labels_audited` is not `true` prints "labels unaudited" in its summary (CLAUDE.md §4).
- Format:
  ```json
  {
    "dataset": "naver-clova-ix/cord-v2",
    "revision": "7f0115a4b758a71d6473b8d085751692da2fef98",
    "version": "v1",
    "audited": true,
    "exclusions": [{"id": "cord-v2-test-0042", "reason": "label covers a different receipt than the image"}],
    "corrections": [{"id": "cord-v2-test-0007", "path": "total", "was": "45.000", "value": "46.000",
                     "reason": "printed total is 46.000; label has 45.000"}]
  }
  ```
- Exclusions are applied before mapping, so a document whose label cannot be mapped can be excluded. Corrections are
  applied after mapping, to the `Receipt`. `path` is a top-level field, `line_items[i].<field>`, or `line_items` (the
  whole list, for missing or extra items).
- Each correction carries `was`, the mapped value before the change. If it no longer matches, loading fails, so a
  correction can never apply to a label it was not written for.
- Loading also fails for an empty reason, an id that is not a CORD v2 sample id, an overlay pinned to another
  revision, an entry for this split that matches no sample, or a correction to an excluded document.

## Dev selection sample
`dev_sample_ids(all_ids)` draws **30 ids with seed `20261221`** (`DEV_SAMPLE_SEED`): `random.Random(seed).sample` over
the sorted dev ids, then sorted. It draws from **all** dev ids, before overlay exclusions, so a later exclusion shrinks
the sample (and the run records the smaller n) instead of silently putting a different document in. A test pins the
draw, so a change in Python's sampling algorithm would show up as a test failure.

## What I could not verify
- **The `gt_parse` shape in the actual files.** I did not download any data, and the hub's viewer timed out when I
  tried it.
  - The upstream README describes the original per-box format with flat class names such as `subtotal.*` and
    `menu.sub_nm`. The hub's v2 `ground_truth` is the Donut-style `gt_parse` (`menu` list, `sub_total`, `total`).
  - The label names in `CORD_V2_FIELDS`, including `sub_total` and nested `menu.sub`, were checked against the hub's
    test split on 2026-12-24 (comment in `receipt.py`), but not by this note's author.
  - Mitigation: the loader counts every unmapped path. After the first fetch, check `CordSplit.dropped` before any run.
    A section such as `subtotal.*` appearing there means a name is wrong.
- Whether `meta.image_id` is present and unique in every split. The fallback is the row index, and a duplicate fails
  the unpack.
- Whether the image bytes are PNG or JPEG. Both are handled, and anything else fails the unpack.
- The sha256 values come from the hub's metadata, not from hashing a download. The first fetch confirms them.
