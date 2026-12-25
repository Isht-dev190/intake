// Checks Intake's webhook signature (Standard Webhooks; Intake ADR 0018) and fails closed: a
// missing secret, header or raw body is a rejection, never a pass.
// - Secret: INTAKE_WEBHOOK_SECRET in n8n's environment. A Code node cannot read n8n credentials.
// - Signed bytes: the raw request body (the Webhook node's Raw Body option), never re-serialised
//   JSON, whose bytes can differ from what Intake signed.
// - Replay window: a webhook-timestamp more than TOLERANCE_S seconds from this clock is refused.
//   Inside the window a resent event has the same webhook-id, and the sink keys on it.
// - The reason never quotes the secret, the signature or the body.
const crypto = require('crypto');

const TOLERANCE_S = 300;
const PREFIX = 'whsec_';
const BASE64 = /^[A-Za-z0-9+/]+={0,2}$/;
const helpers = this.helpers;
const secret = $env.INTAKE_WEBHOOK_SECRET;

function header(headers, name) {
  const value = headers ? headers[name] : undefined;
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function signingKey() {
  if (typeof secret !== 'string' || !secret.startsWith(PREFIX)) return null;
  const encoded = secret.slice(PREFIX.length);
  if (encoded.length % 4 !== 0 || !BASE64.test(encoded)) return null;
  const key = Buffer.from(encoded, 'base64');
  return key.length > 0 ? key : null;
}

function rejected(reason) {
  return { verified: false, reason };
}

async function verify(item, index) {
  const key = signingKey();
  if (key === null) return rejected('INTAKE_WEBHOOK_SECRET is not set to a whsec_ secret');
  const headers = item.json.headers;
  const id = header(headers, 'webhook-id');
  const timestamp = header(headers, 'webhook-timestamp');
  const signatures = header(headers, 'webhook-signature');
  if (id === null || timestamp === null || signatures === null) {
    return rejected('missing webhook-id, webhook-timestamp or webhook-signature');
  }
  if (!/^[0-9]{1,15}$/.test(timestamp)) return rejected('webhook-timestamp is not Unix seconds');
  const skew = Math.floor(Date.now() / 1000) - Number(timestamp);
  if (Math.abs(skew) > TOLERANCE_S) return rejected('webhook-timestamp outside the replay window');
  if (!item.binary || !item.binary.data) {
    return rejected('no raw body: turn on Raw Body in the Webhook node');
  }
  const body = await helpers.getBinaryDataBuffer(index, 'data');
  const expected = crypto
    .createHmac('sha256', key)
    .update(`${id}.${timestamp}.`)
    .update(body)
    .digest();
  // Several space-separated signatures may arrive (a rotated secret); one valid v1 is enough.
  const matches = signatures.split(' ').some((entry) => {
    const comma = entry.indexOf(',');
    if (comma < 0 || entry.slice(0, comma) !== 'v1') return false;
    const given = Buffer.from(entry.slice(comma + 1), 'base64');
    return given.length === expected.length && crypto.timingSafeEqual(given, expected);
  });
  if (!matches) return rejected('signature does not match');
  let event;
  try {
    event = JSON.parse(body.toString('utf8'));
  } catch (error) {
    return rejected('body is not JSON');
  }
  return { verified: true, webhook_id: id, webhook_timestamp: Number(timestamp), event };
}

const items = $input.all();
const results = [];
for (let index = 0; index < items.length; index++) {
  results.push({ json: await verify(items[index], index), pairedItem: { item: index } });
}
return results;
