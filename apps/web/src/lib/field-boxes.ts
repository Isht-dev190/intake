/**
 * Field boxes on the review page image (U4, follow-up 299): the parse's layout (its lines, each
 * with a box in page units, origin top-left; `parse.Line.bbox` in the API) read defensively,
 * the lines a field's value is found in, and each line's box as percentages of its page, so the
 * viewer can draw it over the page image at any zoom.
 *
 * Which lines: those whose visible text holds the value as a whole token run, matched the way
 * validate's grounding matches it (`rules.grounded`: NFKC, invisible characters out, case and
 * spacing ignored, "4.50" not inside "14.50"). This is the browser's own match against the
 * layout, not a record of the line validate grounded the value on (validate keeps none yet), so
 * a value printed twice gets two boxes. Text the parser marked as unseen (`hidden`) is matched
 * only through the part a person can see (`visible_text`), so a box never points at hidden text.
 * Case folding is JavaScript's `toLowerCase`, close to Python's `casefold` but not equal (`ß`).
 *
 * No value imports, so Node's test runner loads this file as it is (scripts/field-boxes.test.mjs).
 * Layout text is untrusted document data: render it as text only.
 */

// parse.py bounds: pages and lines per page; text is cut to what a value can need.
const MAX_PAGES = 50;
const MAX_LINES_PER_PAGE = 5000;
const MAX_COORDINATE = 1e6;
/** Longest line text kept for matching: well over the longest value (`MAX_NAME_CHARS`, 256). */
export const MAX_LINE_CHARS = 1000;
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
  const kept = text.slice(0, MAX_LINE_CHARS);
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
  for (const raw of b.pages.slice(0, MAX_PAGES) as unknown[]) {
    if (typeof raw !== "object" || raw === null) continue;
    const p = raw as Record<string, unknown>;
    const page = p.page;
    const width = finite(p.width, Number.MIN_VALUE, MAX_COORDINATE);
    const height = finite(p.height, Number.MIN_VALUE, MAX_COORDINATE);
    if (typeof page !== "number" || !Number.isSafeInteger(page) || page < 1 || page > MAX_PAGES) {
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

/** `rules._norm`: what a person sees, NFKC, lower-cased, runs of whitespace as one space. */
export function normText(text: string): string {
  const plain = text.replace(SPACE_CONTROLS, " ").replace(INVISIBLE, "");
  return plain.normalize("NFKC").toLowerCase().split(/\s+/u).filter(Boolean).join(" ");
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

/** What the reviewer asked to see on the page: one field, by its label and the value shown. */
export type FieldSelection = { path: string; label: string; value: string | null };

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
