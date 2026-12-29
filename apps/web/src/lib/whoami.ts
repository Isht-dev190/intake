/**
 * The header's account (U9): GET /whoami (apps/api/src/intake_api/documents.py `WhoAmI`) read
 * defensively, and what the header shows for each answer. No value imports, so Node's test
 * runner loads this file as it is (scripts/whoami.test.mjs); the read itself is in
 * lib/account.ts.
 *
 * The tenant's name is shown only when the API sends one (`tenant_name`, or `tenant.name`): an
 * API without it shows the account alone, never a made-up name.
 */

export type WhoAmI = {
  tenantId: string;
  credential: "session" | "api_key" | null;
  actor: string | null;
  // The account's email for a session; null for an API key or the dev tenant.
  displayName: string | null;
  // The workspace's name, when the API reports it.
  tenantName: string | null;
  // The API's upload cap as sent (follow-up 333); checked where it is used (`uploadCapFrom`).
  uploadMaxBytes: number | null;
};

/** What the header shows: who is signed in, that the session ended, or that the API can't say. */
export type AccountState =
  | { kind: "signed_out" }
  | { kind: "signed_in"; who: WhoAmI }
  | { kind: "ended" }
  | { kind: "unavailable" };

// Bounds for display only: longer text is cut, so a hostile value can't stretch the header.
const MAX_TEXT = 254;

function text(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed === "" ? null : trimmed.slice(0, MAX_TEXT);
}

/** A /whoami body, or null when it isn't one (no tenant id). Unknown fields are ignored. */
export function parseWhoAmI(body: unknown): WhoAmI | null {
  if (typeof body !== "object" || body === null) return null;
  const b = body as Record<string, unknown>;
  const tenantId = text(b.tenant_id);
  if (tenantId === null) return null;
  const credential = b.credential === "session" || b.credential === "api_key" ? b.credential : null;
  const tenant = typeof b.tenant === "object" && b.tenant !== null ? (b.tenant as Record<string, unknown>) : {};
  return {
    tenantId,
    credential,
    actor: text(b.actor),
    displayName: text(b.display_name),
    tenantName: text(b.tenant_name) ?? text(tenant.name),
    uploadMaxBytes: typeof b.upload_max_bytes === "number" ? b.upload_max_bytes : null,
  };
}

/**
 * The header's state from the /whoami answer to a request that sent a session token: 401 means
 * the session ended (expired, revoked, signed out elsewhere); any other failure or a body that
 * isn't a /whoami answer means the API can't say right now.
 */
export function accountState(status: number | null, body: unknown): AccountState {
  if (status === 401) return { kind: "ended" };
  if (status === null || status < 200 || status >= 300) return { kind: "unavailable" };
  const who = parseWhoAmI(body);
  return who === null ? { kind: "unavailable" } : { kind: "signed_in", who };
}

/**
 * Who the inbox's upload rows belong to (`lib/upload-store.ts` `claim`): the tenant and the
 * actor (or email) when signed in, one fixed key when there is no session (the loopback dev
 * tenant), and null when it can't be told (session ended, API unavailable).
 */
export function accountKey(state: AccountState): string | null {
  if (state.kind === "signed_out") return "signed-out";
  if (state.kind !== "signed_in") return null;
  const { tenantId, actor, displayName } = state.who;
  return `tenant:${tenantId}/actor:${actor ?? displayName ?? ""}`;
}

/** The menu button's words: the account's name, else its actor id, else a plain "Account". */
export function accountLabel(who: WhoAmI): string {
  return who.displayName ?? who.actor ?? "Account";
}
