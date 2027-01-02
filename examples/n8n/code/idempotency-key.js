// The upload's Idempotency-Key: the SHA-256 of the file's bytes. n8n's retries of the HTTP node,
// and a re-run of the whole execution, send the same key, so Intake returns the first document
// (200, Idempotent-Replayed: true) instead of creating a second one. The same file dropped into
// the folder again is the same document too; a different file is always a different key.
const crypto = require('crypto');

const helpers = this.helpers;
const items = $input.all();
const results = [];
for (let index = 0; index < items.length; index++) {
  const item = items[index];
  if (!item.binary || !item.binary.data) throw new Error('no file in the data binary property');
  const bytes = await helpers.getBinaryDataBuffer(index, 'data');
  const digest = crypto.createHash('sha256').update(bytes).digest('hex');
  results.push({
    json: { ...item.json, idempotency_key: `n8n-sha256-${digest}` },
    binary: item.binary,
    pairedItem: { item: index },
  });
}
return results;
