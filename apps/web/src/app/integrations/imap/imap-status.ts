/**
 * The mail intake screen's data (follow-up 197): `GET /integrations/imap`
 * (apps/api/src/intake_api/imap.py `ImapStatus`) read defensively, and the words and marks the
 * page shows for each mailbox. No value imports, so `scripts/imap-status.test.mjs` loads this
 * file as it is; the read itself is `get` (lib/api.ts), called by `page.tsx`.
 *
 * The API sends counts and states only: never the server, account, folder, password or cursor
 * (the poller's config holds those). A mailbox's `name` is its config's slug and `action` is the
 * API's own words; both are shown as text.
 */

import type { Mark } from "@/lib/status";

/** Mirrors imap.py `MailboxOut`. */
export type Mailbox = {
  name: string;
  status: "active" | "failed";
  consecutive_failures: number;
  last_error_class: string | null;
  cursor_resets: number;
  messages_taken: number;
  messages_refused: number;
  documents_created: number;
  next_poll_at: string;
  last_polled_at: string | null;
  last_success_at: string | null;
  created_at: string;
  overdue: boolean;
  action: string | null;
};

/** Mirrors imap.py `ImapStatus`. */
export type ImapStatus = { mailboxes: Mailbox[]; action: string | null };

// Display bound: a hostile or broken value can't stretch the page.
const MAX_TEXT = 500;

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value.slice(0, MAX_TEXT) : null;
}

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function mailbox(raw: unknown): Mailbox | null {
  if (typeof raw !== "object" || raw === null) return null;
  const m = raw as Record<string, unknown>;
  const name = text(m.name);
  const nextPoll = text(m.next_poll_at);
  const created = text(m.created_at);
  if (name === null || nextPoll === null || created === null) return null;
  if (m.status !== "active" && m.status !== "failed") return null;
  const counts = [
    count(m.consecutive_failures),
    count(m.cursor_resets),
    count(m.messages_taken),
    count(m.messages_refused),
    count(m.documents_created),
  ];
  if (counts.some((c) => c === null)) return null;
  const [failures, resets, taken, refused, created_docs] = counts as number[];
  return {
    name,
    status: m.status,
    consecutive_failures: failures,
    last_error_class: text(m.last_error_class),
    cursor_resets: resets,
    messages_taken: taken,
    messages_refused: refused,
    documents_created: created_docs,
    next_poll_at: nextPoll,
    last_polled_at: text(m.last_polled_at),
    last_success_at: text(m.last_success_at),
    created_at: created,
    overdue: m.overdue === true,
    action: text(m.action),
  };
}

/**
 * The route's body, or null when it isn't one (no `mailboxes` list, or a mailbox without the
 * fields the page needs): the page then says the answer couldn't be read, never a made-up state.
 */
export function parseImapStatus(body: unknown): ImapStatus | null {
  if (typeof body !== "object" || body === null) return null;
  const b = body as Record<string, unknown>;
  if (!Array.isArray(b.mailboxes)) return null;
  const mailboxes: Mailbox[] = [];
  for (const raw of b.mailboxes) {
    const m = mailbox(raw);
    if (m === null) return null;
    mailboxes.push(m);
  }
  return { mailboxes, action: text(b.action) };
}

/** A mailbox's state as a symbol plus words, never by colour alone (CLAUDE.md §9). */
export function mailboxMark(m: Pick<Mailbox, "status" | "overdue">): Mark {
  if (m.status === "failed") return { symbol: "×", label: "Polling stopped", tone: "danger" };
  if (m.overdue) return { symbol: "!", label: "Overdue: not polled on time", tone: "warn" };
  return { symbol: "●", label: "Active", tone: "ok" };
}

/**
 * Whether the API refused the session (401, or 403 for a key or session it won't serve): the
 * page then offers Sign in instead of the error page, whose boundary can't see the status.
 */
export function sessionRefused(status: number | null): boolean {
  return status === 401 || status === 403;
}

/** Whether the mailbox needs a person now (the page then puts its action in an alert). */
export function needsAttention(m: Pick<Mailbox, "status" | "overdue">): boolean {
  return m.status === "failed" || m.overdue;
}

/** The API's lower-case action words as a sentence: a capital first letter and a full stop. */
export function sentence(words: string): string {
  const trimmed = words.trim();
  if (trimmed === "") return trimmed;
  const capital = `${trimmed[0].toUpperCase()}${trimmed.slice(1)}`;
  return /[.!?]$/.test(capital) ? capital : `${capital}.`;
}

/**
 * The API's action words split on backticks, so a command shows as code: odd pieces are code.
 * An unpaired backtick leaves the rest as plain text.
 */
export function codeSpans(words: string): { code: boolean; text: string }[] {
  const parts = words.split("`");
  if (parts.length % 2 === 0) {
    // Unpaired: the last backtick starts no code span.
    const tail = parts.splice(parts.length - 2, 2).join("`");
    parts.push(tail);
  }
  return parts
    .map((piece, i) => ({ code: i % 2 === 1, text: piece }))
    .filter((piece) => piece.text !== "");
}
