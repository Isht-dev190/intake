/**
 * Field boxes on the review page image (U4, follow-up 299): the parse's layout (its lines, each
 * with a box in page units, origin top-left; `parse.Line.bbox` in the API) read defensively,
 * the lines a field's value is found in, and each line's box as percentages of its page, so the
 * viewer can draw it over the page image at any zoom. Percentages land on the image only if it
 * shows the whole page, evenly scaled; `outlineFit` catches the cases that change the image's
 * shape against the layout page's, and the viewer draws nothing then (follow-up 411). A
 * misplacement that keeps the shape is not caught.
 *
 * Which lines: those whose visible text holds the value as a whole token run, matched the way
 * validate's grounding matches it (`rules.grounded`: NFKC, invisible characters out, case and
 * spacing ignored, "4.50" not inside "14.50"). This is the browser's own match against the
 * layout, not a record of the line validate grounded the value on (validate keeps none yet), so
 * a value printed twice gets two boxes. Text the parser marked as unseen (`hidden`) is matched
 * only through the part a person can see (`visible_text`), so a box never points at hidden text;
 * the API's layout route already marks lines validate counts as unseen (off the page, too small)
 * and sends only their visible part.
 *
 * Case folding is Python's `casefold`: JavaScript's `toLowerCase` per character, then the
 * characters casefold maps otherwise (`FOLD`, Cherokee by range). Validate's matcher and this one
 * run the same vectors (`apps/api/tests/data/grounding-vectors.json`, follow-up 441), whose
 * `casefold_exceptions` the Python test proves complete for its Unicode version (15.0 on Python
 * 3.12); `FOLD` and those exceptions are made by `scripts/grounding_vectors.py` (follow-up 462).
 * A known gap that regenerating doesn't close: letters added to Unicode after Python's version
 * (Garay, some Latin and Beria Erfe letters) are lower-cased by the browser's ICU and left as
 * they are by Python, so a value written in them can be outlined on a line validate didn't ground
 * it on. Both sides' tests pin today's behaviour for U+10D50.
 *
 * No value imports, so Node's test runner loads this file as it is (scripts/field-boxes.test.mjs).
 * Layout text is untrusted document data: render it as text only.
 */

// parse.py bounds: pages and lines per page; text is cut to what a value can need. Pages are the
// stored bound (`STORED_MAX_PAGES`, 50), not a new parse's 25 (follow-up 362): a layout stored
// before then stays readable.
const STORED_MAX_PAGES = 50;
const MAX_LINES_PER_PAGE = 5000;
const MAX_COORDINATE = 1e6;
/**
 * Longest line text kept for matching, in characters (code points): parse's own bound on a line
 * (`parse.Line.text`), so a line from the API is never cut and matches as validate matched it.
 */
export const MAX_LINE_CHARS = 4000;
/** The most boxes drawn for one value (a first value): a value on every line helps no one. */
export const MAX_BOXES = 20;

/** `norm`: the text as `normText` gives it, worked out once when the layout is read. */
export type LayoutLine = {
  text: string;
  norm: string;
  bbox: readonly [number, number, number, number];
};
export type LayoutPage = { page: number; width: number; height: number; lines: LayoutLine[] };
export type Layout = { generation: number | null; pages: LayoutPage[] };

/** A line's box on its page, in percent of the page's width and height (clamped to the page). */
export type FieldBox = {
  page: number;
  /** The line's position on its page, from 1, for the box's label. */
  line: number;
  text: string;
  left: number;
  top: number;
  width: number;
  height: number;
};

function finite(value: unknown, min: number, max: number): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= min && value <= max
    ? value
    : null;
}

function readLine(raw: unknown): LayoutLine | null {
  if (typeof raw !== "object" || raw === null) return null;
  const l = raw as Record<string, unknown>;
  if (typeof l.text !== "string" || !Array.isArray(l.bbox) || l.bbox.length !== 4) return null;
  const box = l.bbox.map((v) => finite(v, -MAX_COORDINATE, MAX_COORDINATE));
  if (box.some((v) => v === null)) return null;
  const [x0, y0, x1, y1] = box as number[];
  if (x1 <= x0 || y1 <= y0) return null;
  // A line marked as holding unseen text is matched only through its visible part.
  const hidden = Array.isArray(l.hidden) && l.hidden.length > 0;
  let text = l.text;
  if (hidden) {
    if (typeof l.visible_text !== "string") return null;
    text = l.visible_text;
  }
  // Cut by code points (Python's count), never inside a surrogate pair.
  const kept = text.length <= MAX_LINE_CHARS ? text : Array.from(text).slice(0, MAX_LINE_CHARS).join("");
  return { text: kept, norm: normText(kept), bbox: [x0, y0, x1, y1] };
}

/**
 * A layout (the API's answer for a generation, or the stored artefact `{pages}` itself), or null
 * when it isn't one. Pages in page order, once each; a page without a usable size is dropped,
 * and so is a line without text or a box.
 */
export function parseLayout(body: unknown): Layout | null {
  if (typeof body !== "object" || body === null) return null;
  const b = body as Record<string, unknown>;
  if (!Array.isArray(b.pages)) return null;
  const generation = Number.isSafeInteger(b.generation) ? (b.generation as number) : null;
  const seen = new Set<number>();
  const pages: LayoutPage[] = [];
  for (const raw of b.pages.slice(0, STORED_MAX_PAGES) as unknown[]) {
    if (typeof raw !== "object" || raw === null) continue;
    const p = raw as Record<string, unknown>;
    const page = p.page;
    const width = finite(p.width, Number.MIN_VALUE, MAX_COORDINATE);
    const height = finite(p.height, Number.MIN_VALUE, MAX_COORDINATE);
    if (typeof page !== "number" || !Number.isSafeInteger(page) || page < 1 || page > STORED_MAX_PAGES) {
      continue;
    }
    if (width === null || height === null || seen.has(page) || !Array.isArray(p.lines)) continue;
    seen.add(page);
    const lines: LayoutLine[] = [];
    for (const line of p.lines.slice(0, MAX_LINES_PER_PAGE) as unknown[]) {
      const read = readLine(line);
      if (read !== null) lines.push(read);
    }
    pages.push({ page, width, height, lines });
  }
  pages.sort((a, b) => a.page - b.page);
  return { generation, pages };
}

// intake_schemas.receipt.plain_text: whitespace controls become a space; other controls, format
// characters (but ZWNJ and ZWJ) and the line and paragraph separators are dropped.
const SPACE_CONTROLS = /[\t\n\v\f\r\x1c-\x1f\x85\u2028\u2029]/gu;
const INVISIBLE = /(?![\u200c\u200d])[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu;

/**
 * Python’s `casefold` where it is not `toLowerCase` (Unicode 15.0, characters NFKC leaves as they
 * are; Cherokee apart): the full foldings (`ß` to "ss", Greek with ypogegrammeni) and the final
 * sigma. Generated by `scripts/grounding_vectors.py --write` (follow-up 462; do not edit the
 * entries by hand) and checked complete by the shared vectors (follow-up 441).
 */
const FOLD: ReadonlyMap<number, string> = new Map([
  [0x00df, "\u0073\u0073"],
  [0x01f0, "\u006a\u030c"],
  [0x0345, "\u03b9"],
  [0x0390, "\u03b9\u0308\u0301"],
  [0x03b0, "\u03c5\u0308\u0301"],
  [0x03c2, "\u03c3"],
  [0x1c80, "\u0432"],
  [0x1c81, "\u0434"],
  [0x1c82, "\u043e"],
  [0x1c83, "\u0441"],
  [0x1c84, "\u0442"],
  [0x1c85, "\u0442"],
  [0x1c86, "\u044a"],
  [0x1c87, "\u0463"],
  [0x1c88, "\ua64b"],
  [0x1e96, "\u0068\u0331"],
  [0x1e97, "\u0074\u0308"],
  [0x1e98, "\u0077\u030a"],
  [0x1e99, "\u0079\u030a"],
  [0x1e9e, "\u0073\u0073"],
  [0x1f50, "\u03c5\u0313"],
  [0x1f52, "\u03c5\u0313\u0300"],
  [0x1f54, "\u03c5\u0313\u0301"],
  [0x1f56, "\u03c5\u0313\u0342"],
  [0x1f80, "\u1f00\u03b9"],
  [0x1f81, "\u1f01\u03b9"],
  [0x1f82, "\u1f02\u03b9"],
  [0x1f83, "\u1f03\u03b9"],
  [0x1f84, "\u1f04\u03b9"],
  [0x1f85, "\u1f05\u03b9"],
  [0x1f86, "\u1f06\u03b9"],
  [0x1f87, "\u1f07\u03b9"],
  [0x1f88, "\u1f00\u03b9"],
  [0x1f89, "\u1f01\u03b9"],
  [0x1f8a, "\u1f02\u03b9"],
  [0x1f8b, "\u1f03\u03b9"],
  [0x1f8c, "\u1f04\u03b9"],
  [0x1f8d, "\u1f05\u03b9"],
  [0x1f8e, "\u1f06\u03b9"],
  [0x1f8f, "\u1f07\u03b9"],
  [0x1f90, "\u1f20\u03b9"],
  [0x1f91, "\u1f21\u03b9"],
  [0x1f92, "\u1f22\u03b9"],
  [0x1f93, "\u1f23\u03b9"],
  [0x1f94, "\u1f24\u03b9"],
  [0x1f95, "\u1f25\u03b9"],
  [0x1f96, "\u1f26\u03b9"],
  [0x1f97, "\u1f27\u03b9"],
  [0x1f98, "\u1f20\u03b9"],
  [0x1f99, "\u1f21\u03b9"],
  [0x1f9a, "\u1f22\u03b9"],
  [0x1f9b, "\u1f23\u03b9"],
  [0x1f9c, "\u1f24\u03b9"],
  [0x1f9d, "\u1f25\u03b9"],
  [0x1f9e, "\u1f26\u03b9"],
  [0x1f9f, "\u1f27\u03b9"],
  [0x1fa0, "\u1f60\u03b9"],
  [0x1fa1, "\u1f61\u03b9"],
  [0x1fa2, "\u1f62\u03b9"],
  [0x1fa3, "\u1f63\u03b9"],
  [0x1fa4, "\u1f64\u03b9"],
  [0x1fa5, "\u1f65\u03b9"],
  [0x1fa6, "\u1f66\u03b9"],
  [0x1fa7, "\u1f67\u03b9"],
  [0x1fa8, "\u1f60\u03b9"],
  [0x1fa9, "\u1f61\u03b9"],
  [0x1faa, "\u1f62\u03b9"],
  [0x1fab, "\u1f63\u03b9"],
  [0x1fac, "\u1f64\u03b9"],
  [0x1fad, "\u1f65\u03b9"],
  [0x1fae, "\u1f66\u03b9"],
  [0x1faf, "\u1f67\u03b9"],
  [0x1fb2, "\u1f70\u03b9"],
  [0x1fb3, "\u03b1\u03b9"],
  [0x1fb4, "\u03ac\u03b9"],
  [0x1fb6, "\u03b1\u0342"],
  [0x1fb7, "\u03b1\u0342\u03b9"],
  [0x1fbc, "\u03b1\u03b9"],
  [0x1fc2, "\u1f74\u03b9"],
  [0x1fc3, "\u03b7\u03b9"],
  [0x1fc4, "\u03ae\u03b9"],
  [0x1fc6, "\u03b7\u0342"],
  [0x1fc7, "\u03b7\u0342\u03b9"],
  [0x1fcc, "\u03b7\u03b9"],
  [0x1fd2, "\u03b9\u0308\u0300"],
  [0x1fd6, "\u03b9\u0342"],
  [0x1fd7, "\u03b9\u0308\u0342"],
  [0x1fe2, "\u03c5\u0308\u0300"],
  [0x1fe4, "\u03c1\u0313"],
  [0x1fe6, "\u03c5\u0342"],
  [0x1fe7, "\u03c5\u0308\u0342"],
  [0x1ff2, "\u1f7c\u03b9"],
  [0x1ff3, "\u03c9\u03b9"],
  [0x1ff4, "\u03ce\u03b9"],
  [0x1ff6, "\u03c9\u0342"],
  [0x1ff7, "\u03c9\u0342\u03b9"],
  [0x1ffc, "\u03c9\u03b9"],
]);

/** One character as Python’s `casefold` gives it (no context: `Σ` is always `σ`). */
function foldChar(char: string): string {
  const cp = char.codePointAt(0) as number;
  // Cherokee folds to its capitals, the opposite of `toLowerCase`.
  if (cp >= 0x13a0 && cp <= 0x13f5) return char;
  if (cp >= 0x13f8 && cp <= 0x13fd) return String.fromCodePoint(cp - 8);
  if (cp >= 0xab70 && cp <= 0xabbf) return String.fromCodePoint(cp - 0xab70 + 0x13a0);
  return FOLD.get(cp) ?? char.toLowerCase();
}

/** Python’s `str.casefold`, for Unicode 15.0 (see the module comment). */
export function casefold(text: string): string {
  // ASCII only (most receipts): `toLowerCase` is casefold there.
  if (/^[\x00-\x7f]*$/.test(text)) return text.toLowerCase();
  let out = "";
  for (const char of text) out += foldChar(char);
  return out;
}

/** `rules._norm`: what a person sees, NFKC, case-folded, runs of whitespace as one space. */
export function normText(text: string): string {
  const plain = text.replace(SPACE_CONTROLS, " ").replace(INVISIBLE, "");
  return casefold(plain.normalize("NFKC")).split(/\s+/u).filter(Boolean).join(" ");
}

function escapeRegExp(text: string): string {
  return text.replace(/[\\^$.*+?()[\]{}|/]/g, "\\$&");
}

/**
 * `rules.grounded`: the value appears in the normalised text as a whole token run ("4.50" not
 * inside "14.50", "1" not inside "12", "13" not inside "13.42"). An empty value is never found.
 */
export function groundedIn(value: string, normalisedText: string): boolean {
  return groundingPattern(value)?.test(normalisedText) ?? false;
}

/** The value's whole-token-run pattern, or null for a value with nothing a person can see. */
function groundingPattern(value: string): RegExp | null {
  const norm = normText(value);
  if (norm === "") return null;
  return new RegExp(
    `(?<![0-9a-z])(?<![0-9][.,])${escapeRegExp(norm)}(?![0-9a-z])(?![.,][0-9])`,
    "u",
  );
}

function clampPercent(value: number): number {
  return Math.min(100, Math.max(0, value));
}

/**
 * The boxes of the lines that hold `value`, in page order then line order, at most `MAX_BOXES`.
 * A value that isn't printed (null or blank) has none.
 */
export function groundingBoxes(layout: Layout, value: string | null): FieldBox[] {
  const pattern = value === null ? null : groundingPattern(value);
  if (pattern === null) return [];
  const boxes: FieldBox[] = [];
  for (const page of layout.pages) {
    for (let i = 0; i < page.lines.length; i++) {
      const line = page.lines[i];
      if (!pattern.test(line.norm)) continue;
      const [x0, y0, x1, y1] = line.bbox;
      const left = clampPercent((x0 / page.width) * 100);
      const top = clampPercent((y0 / page.height) * 100);
      const right = clampPercent((x1 / page.width) * 100);
      const bottom = clampPercent((y1 / page.height) * 100);
      if (right <= left || bottom <= top) continue; // off the page
      boxes.push({
        page: page.page,
        line: i + 1,
        text: line.text,
        left,
        top,
        width: right - left,
        height: bottom - top,
      });
      if (boxes.length >= MAX_BOXES) return boxes;
    }
  }
  return boxes;
}

/**
 * What the reviewer asked to see on the page: one field, by its label and the value shown.
 * `ocrTolerant`: validate grounded this very value only with OCR tolerance
 * (`matchedWithOcrTolerance`), so no line holds it exactly and the viewer says so.
 */
export type FieldSelection = {
  path: string;
  label: string;
  value: string | null;
  ocrTolerant?: boolean;
};

/** The `grounded` rule's detail for a value grounded with OCR tolerance (`rules.OCR_TOLERANT`). */
export const OCR_TOLERANT = "ocr_tolerant";

type RuleLike = { rule: string; status: string; fields: readonly string[]; detail: string };

/**
 * Whether validate trusted this value only with OCR tolerance (`receipt-rules-v7`, follow-up
 * 460): its `grounded` rule for `verdictPath` (`line_items[0].price`) passed with the detail
 * `ocr_tolerant`, and the value shown is the one validate checked (`checked`, the extraction's
 * value at that path). A value the reviewer changed, or one grounded exactly, is not.
 */
export function matchedWithOcrTolerance(
  rules: readonly RuleLike[],
  verdictPath: string,
  shown: string | null,
  checked: string | null,
): boolean {
  if (shown === null || shown !== checked) return false;
  return rules.some(
    (r) =>
      r.rule === "grounded" &&
      r.status === "pass" &&
      r.detail === OCR_TOLERANT &&
      r.fields.length === 1 &&
      r.fields[0] === verdictPath,
  );
}

/**
 * How far the page image's shape (width over height) may be from the layout page's before no
 * outline is drawn, as a fraction (a first value, follow-up 411), on top of one pixel of
 * rounding in each of the image's sides: a rendered page is a whole number of pixels.
 */
export const ASPECT_TOLERANCE = 0.01;

/** A size in any unit: the image's in pixels, the layout page's in its own units. */
export type Size = { width: number; height: number };

/**
 * Whether the page image has the layout page's shape, so outlines placed by percentage of the
 * layout page (`groundingBoxes`) can land on it (follow-up 411). This catches a change of shape
 * only: a quarter turn, most crops, or a PDF page rendered from another box than the layout's.
 * Outlines can still miss their lines on an image of the same shape, and that is not caught: a
 * half turn, a near-square page turned a quarter, or a crop that keeps the ratio. `image` is the
 * image's natural size once it has loaded (null before, or when the browser couldn't read it).
 * Not drawn, `reason` says why, in words for the reviewer.
 */
export type OutlineFit = { ok: true } | { ok: false; reason: string };

function sizeText({ width, height }: Size): string {
  const n = (v: number) => (Number.isInteger(v) ? String(v) : v.toFixed(1));
  return `${n(width)} × ${n(height)}`;
}

export function outlineFit(image: Size | null, page: Size): OutlineFit {
  const usable = (s: Size | null): s is Size =>
    s !== null &&
    Number.isFinite(s.width) &&
    Number.isFinite(s.height) &&
    s.width > 0 &&
    s.height > 0;
  if (!usable(image)) {
    return { ok: false, reason: "the page image’s size couldn’t be read, so outlines can’t be placed on it." };
  }
  if (!usable(page)) {
    return { ok: false, reason: "the layout gives this page no usable size, so outlines can’t be placed." };
  }
  const shape = image.width / image.height / (page.width / page.height);
  const allowed = ASPECT_TOLERANCE + 1 / image.width + 1 / image.height;
  if (Math.abs(shape - 1) <= allowed) return { ok: true };
  return {
    ok: false,
    reason:
      `the page image (${sizeText(image)} pixels) has another shape than the parsed page ` +
      `(${sizeText(page)}), so outlines placed on it would miss their lines (it may be turned ` +
      `a quarter or cropped).`,
  };
}

/** The boxes on one page and how many are on the others, for the viewer's summary. */
export function boxesByPage(
  boxes: readonly FieldBox[],
  page: number,
): { here: FieldBox[]; elsewhere: Map<number, number> } {
  const here: FieldBox[] = [];
  const elsewhere = new Map<number, number>();
  for (const box of boxes) {
    if (box.page === page) here.push(box);
    else elsewhere.set(box.page, (elsewhere.get(box.page) ?? 0) + 1);
  }
  return { here, elsewhere };
}
