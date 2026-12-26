/**
 * The receipt shape (packages/schemas/src/intake_schemas/receipt.py, `receipt-v2`) for display
 * and review. Every value is the text as printed, or null when the receipt doesn't show it.
 * Values are untrusted document data: render them as text only.
 */

export type ItemField = "name" | "quantity" | "unit_price" | "price";
export type HeaderField =
  | "subtotal"
  | "tax"
  | "service_charge"
  | "discount"
  | "total"
  | "cash"
  | "change";

export type LineItem = Record<ItemField, string | null>;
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

function text(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** A receipt read defensively from API JSON: unknown keys dropped, non-strings as JSON text. */
export function toReceipt(raw: Record<string, unknown>): Receipt {
  const items = Array.isArray(raw.line_items) ? (raw.line_items as unknown[]) : [];
  const receipt = {
    line_items: items.map((item) => {
      const row = typeof item === "object" && item !== null ? (item as Record<string, unknown>) : {};
      return Object.fromEntries(ITEM_FIELDS.map(([key]) => [key, text(row[key])])) as LineItem;
    }),
  } as Receipt;
  for (const [key] of HEADER_FIELDS) receipt[key] = text(raw[key]);
  return receipt;
}

/** The validation verdict's name for a field (rules use `line_items[0].price`). */
export function verdictPath(field: HeaderField | ItemField, line?: number): string {
  return line === undefined ? field : `line_items[${line}].${field}`;
}

/** The review API's path for a field (`total`, `line_items/0/price`). */
export function editPath(field: HeaderField | ItemField, line?: number): string {
  return line === undefined ? field : `line_items/${line}/${field}`;
}
