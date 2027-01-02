/**
 * The receipt shape (packages/schemas/src/intake_schemas/receipt.py, `receipt-v3`) for display
 * and review. Every value is the text as printed, or null when the receipt doesn't show it.
 * Values are untrusted document data: render them as text only.
 */

export type ItemField = "name" | "quantity" | "unit_price" | "price";
export type AddOnField = "name" | "quantity" | "price";
export type HeaderField =
  | "subtotal"
  | "tax"
  | "service_charge"
  | "discount"
  | "total"
  | "cash"
  | "change";

/** An add-on or option line printed under an item (receipt-v3: a topping, "Less Ice"). */
export type AddOn = Record<AddOnField, string | null>;
export type LineItem = Record<ItemField, string | null> & { add_ons: AddOn[] };
export type Receipt = Record<HeaderField, string | null> & { line_items: LineItem[] };

// Header fields and line-item fields in schema order.
export const HEADER_FIELDS: readonly (readonly [HeaderField, string])[] = [
  ["subtotal", "Subtotal"],
  ["tax", "Tax"],
  ["service_charge", "Service charge"],
  ["discount", "Discount"],
  ["total", "Total"],
  ["cash", "Cash"],
  ["change", "Change"],
];

export const ITEM_FIELDS: readonly (readonly [ItemField, string])[] = [
  ["name", "Name"],
  ["quantity", "Quantity"],
  ["unit_price", "Unit price"],
  ["price", "Price"],
];

export const ADD_ON_FIELDS: readonly (readonly [AddOnField, string])[] = [
  ["name", "Name"],
  ["quantity", "Quantity"],
  ["price", "Price"],
];

function text(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  return typeof value === "string" ? value : JSON.stringify(value);
}

function record(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};
}

/** An item's add-ons read defensively: a receipt-v2 item (no `add_ons`) has none. */
export function toAddOns(raw: unknown): AddOn[] {
  const list = Array.isArray(raw) ? (raw as unknown[]) : [];
  return list.map((entry) => {
    const row = record(entry);
    return { name: text(row.name), quantity: text(row.quantity), price: text(row.price) };
  });
}

/** One line item read defensively from API JSON: unknown keys dropped, non-strings as JSON text. */
export function toLineItem(raw: unknown): LineItem {
  const row = record(raw);
  return {
    name: text(row.name),
    quantity: text(row.quantity),
    unit_price: text(row.unit_price),
    price: text(row.price),
    add_ons: toAddOns(row.add_ons),
  };
}

/** A receipt read defensively from API JSON: unknown keys dropped, non-strings as JSON text. */
export function toReceipt(raw: Record<string, unknown>): Receipt {
  const items = Array.isArray(raw.line_items) ? (raw.line_items as unknown[]) : [];
  const receipt = { line_items: items.map(toLineItem) } as Receipt;
  for (const [key] of HEADER_FIELDS) receipt[key] = text(raw[key]);
  return receipt;
}

function isText(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function hasOnly(value: object, fields: readonly (readonly [string, string])[]): boolean {
  const row = value as Record<string, unknown>;
  return (
    Object.keys(row).every((k) => fields.some(([f]) => f === k)) &&
    fields.every(([f]) => isText(row[f]))
  );
}

function isAddOnList(value: unknown): value is AddOn[] {
  return (
    Array.isArray(value) &&
    value.every((a) => typeof a === "object" && a !== null && hasOnly(a, ADD_ON_FIELDS))
  );
}

/** A whole line list as the review form sends it (`line_items` replaced): every item has exactly
 * the item fields as text or null, and `add_ons` (optional) is a list of add-ons with exactly
 * their fields. Anything else is refused before it reaches the API. */
export function isLineItemList(value: unknown): value is LineItem[] {
  return (
    Array.isArray(value) &&
    value.every((item) => {
      if (typeof item !== "object" || item === null) return false;
      const { add_ons: addOns, ...fields } = item as Record<string, unknown>;
      return hasOnly(fields, ITEM_FIELDS) && (addOns === undefined || isAddOnList(addOns));
    })
  );
}

const ADD_ONS_PATH = /^line_items\/[0-9]{1,4}\/add_ons$/;

/** Whether the review form can send `value` for `path`: text or null for any field, a list only
 * where the receipt has that list (`line_items`, or one item's `add_ons`). */
export function isEditValue(path: string, value: unknown): value is string | null | LineItem[] | AddOn[] {
  if (path === "line_items") return isLineItemList(value);
  if (ADD_ONS_PATH.test(path)) return isAddOnList(value);
  return isText(value);
}

/** The validation verdict's name for a field (rules use `line_items[0].price`). */
export function verdictPath(field: HeaderField | ItemField, line?: number): string {
  return line === undefined ? field : `line_items[${line}].${field}`;
}

/** The verdict's name for an add-on's field (`line_items[0].add_ons[1].price`, rules v9). */
export function addOnVerdictPath(line: number, index: number, field: AddOnField): string {
  return `line_items[${line}].add_ons[${index}].${field}`;
}

const ADD_ON_PRICE_PATH = /^line_items\[(\d{1,4})\]\.add_ons\[(\d{1,4})\]\.price$/;

/**
 * The add-on a failed `add_on_priced` result is about (receipt-rules-v10), read from the
 * extraction the rules checked; null for any other rule or path. The rule's detail names it by
 * number only, so the screens show its name and price beside it, as extracted values: they are
 * document text, never the system's words.
 */
export function pricedAddOn(
  rule: { rule: string; fields: readonly string[] },
  output: Record<string, unknown> | undefined,
): AddOn | null {
  const match = rule.rule === "add_on_priced" ? ADD_ON_PRICE_PATH.exec(rule.fields[0] ?? "") : null;
  if (match === null || output === undefined) return null;
  return toReceipt(output).line_items[Number(match[1])]?.add_ons[Number(match[2])] ?? null;
}

/**
 * Why the document needs a person whatever the receipt rules say: validate's own check
 * `page_images_read` failed (`intake_api.validate.NO_PAGE_IMAGE_RULE`), because the model read the
 * parsed text with no page image. The check's own words; null when it did not fail.
 */
export function pageImagesUnread(
  rules: readonly { rule: string; status: string; detail: string }[],
): string | null {
  const found = rules.find((r) => r.rule === "page_images_read" && r.status === "fail");
  return found ? found.detail : null;
}

/** The input mode as the result page states it: the mode asked for too, when it was another. */
export function inputModeText(extraction: {
  input_mode: string;
  input_mode_requested?: string | null;
}): string {
  const requested = extraction.input_mode_requested ?? null;
  return requested === null || requested === extraction.input_mode
    ? extraction.input_mode
    : `${extraction.input_mode} (${requested} was asked for; the parse stored no page image)`;
}

/** The review API's path for a field (`total`, `line_items/0/price`). */
export function editPath(field: HeaderField | ItemField, line?: number): string {
  return line === undefined ? field : `line_items/${line}/${field}`;
}

/** The review API's path for one item's whole add-on list (`line_items/0/add_ons`). */
export function addOnsEditPath(line: number): string {
  return `line_items/${line}/add_ons`;
}

/** The review API's path for an add-on's field (`line_items/0/add_ons/1/price`). */
export function addOnEditPath(line: number, index: number, field: AddOnField): string {
  return `${addOnsEditPath(line)}/${index}/${field}`;
}
