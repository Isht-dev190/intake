// One sheet row per accepted receipt. Every receipt value was read from a document, so it is
// data, never a formula: a cell a spreadsheet would evaluate (starting with = + - @, a tab or a
// carriage return, and not a plain number such as -5.00) gets a leading apostrophe.
const FORMULA_START = /^[=+\-@\t\r]/;
const PLAIN_NUMBER = /^-?[0-9][0-9.,]*$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const AMOUNTS = ['total', 'subtotal', 'tax', 'service_charge', 'discount', 'cash', 'change'];

function cell(value) {
  if (value === null || value === undefined) return '';
  const text = String(value);
  return FORMULA_START.test(text) && !PLAIN_NUMBER.test(text) ? `'${text}` : text;
}

function printed(entry) {
  return [entry.quantity, entry.name, entry.price]
    .filter((part) => part !== null && part !== undefined && part !== '')
    .join(' ');
}

// An item, then its add-ons in brackets: "1 Thai Tea 19.000 (+ 1 Ice 1.000, + Less Sugar)".
// Whether an add-on's price is already in its item's price depends on the receipt: never sum them.
function lineItem(entry) {
  const addOns = Array.isArray(entry.add_ons) ? entry.add_ons : [];
  const extra = addOns.map((addOn) => `+ ${printed(addOn)}`).join(', ');
  return extra ? `${printed(entry)} (${extra})`.trimStart() : printed(entry);
}

const items = $input.all();
const rows = [];
for (let index = 0; index < items.length; index++) {
  const { webhook_id: webhookId, event } = items[index].json;
  const data = event && event.data;
  if (!event || event.type !== 'document.accepted' || !data || !data.receipt) {
    throw new Error('not a document.accepted event');
  }
  // The file name is built from these two, so they must be exactly what Intake sends.
  if (!UUID.test(String(data.document_id)) || !Number.isInteger(data.generation)) {
    throw new Error('unexpected document_id or generation');
  }
  const receipt = data.receipt;
  const provenance = data.provenance || {};
  const lineItems = Array.isArray(receipt.line_items) ? receipt.line_items : [];
  const row = {
    event_id: cell(webhookId),
    document_id: data.document_id,
    generation: data.generation,
  };
  for (const name of AMOUNTS) row[name] = cell(receipt[name]);
  row.line_item_count = lineItems.length;
  row.line_items = cell(lineItems.map(lineItem).join('; '));
  row.source = cell(provenance.source);
  row.model_served = cell(provenance.model_served);
  row.rules_decision = cell(provenance.rules_decision);
  row.event_timestamp = cell(event.timestamp);
  rows.push({ json: row, pairedItem: { item: index } });
}
return rows;
