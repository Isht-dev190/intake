import type { Metadata } from "next";

import { SignInAgain } from "@/components/sign-in-again";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { ApiError, get } from "@/lib/api";

import {
  codeSpans,
  mailboxMark,
  needsAttention,
  parseImapStatus,
  sentence,
  sessionRefused,
  type Mailbox,
} from "./imap-status";

export const metadata: Metadata = { title: "Mail intake · Intake" };

const panelClass = "flex flex-col gap-3 rounded-panel border border-border bg-surface px-4 py-4";

/** The API's words, with its backticked commands shown as code. Untrusted text, as text. */
function ActionWords({ words }: { words: string }) {
  return (
    <>
      {codeSpans(words).map((piece, i) =>
        piece.code ? (
          <code key={i} className="break-all">
            {piece.text}
          </code>
        ) : (
          <span key={i}>{piece.text}</span>
        ),
      )}
    </>
  );
}

function MailboxPanel({ mailbox, index }: { mailbox: Mailbox; index: number }) {
  const heading = `imap-mailbox-${index}`;
  const urgent = needsAttention(mailbox);
  return (
    <section aria-labelledby={heading} className={panelClass}>
      <h2 id={heading} className="flex flex-wrap items-baseline gap-3 text-heading font-semibold">
        <span className="font-mono break-all">{mailbox.name}</span>
        <span className="text-body font-normal">
          <StatusMark mark={mailboxMark(mailbox)} />
        </span>
      </h2>
      {mailbox.action ? (
        <p role={urgent ? "alert" : "status"} className={urgent ? "text-danger" : undefined}>
          <span className="font-medium">Next step: </span>
          <ActionWords words={sentence(mailbox.action)} />
        </p>
      ) : null}
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
        <dt className="text-muted">Added</dt>
        <dd>
          <Timestamp iso={mailbox.created_at} />
        </dd>
        <dt className="text-muted">Last poll</dt>
        <dd>{mailbox.last_polled_at ? <Timestamp iso={mailbox.last_polled_at} /> : "never"}</dd>
        <dt className="text-muted">Last good poll</dt>
        <dd>{mailbox.last_success_at ? <Timestamp iso={mailbox.last_success_at} /> : "never"}</dd>
        {mailbox.status === "active" ? (
          <>
            <dt className="text-muted">Next poll due</dt>
            <dd>
              <Timestamp iso={mailbox.next_poll_at} />
            </dd>
          </>
        ) : null}
        <dt className="text-muted">Failures in a row</dt>
        <dd>{mailbox.consecutive_failures}</dd>
        <dt className="text-muted">Last error</dt>
        <dd className="font-mono">{mailbox.last_error_class ?? "none"}</dd>
        <dt className="text-muted">Messages taken</dt>
        <dd>{mailbox.messages_taken}</dd>
        <dt className="text-muted">Messages refused</dt>
        <dd>{mailbox.messages_refused}</dd>
        <dt className="text-muted">Documents created</dt>
        <dd>{mailbox.documents_created}</dd>
        <dt className="text-muted">Cursor resets</dt>
        <dd>{mailbox.cursor_resets}</dd>
      </dl>
    </section>
  );
}

/**
 * Mail intake (S6.3, follow-up 197): the tenant's IMAP mailboxes as the API reports them, read
 * only. Mailboxes are added, and a stopped one retried, by an operator with the poller's CLI
 * (docs/runbooks/imap.md), so this screen shows the state and the API's next step, and has no
 * controls of its own. Loading, error (error.tsx), empty, unreadable and success states.
 */
export default async function ImapPage() {
  let body: unknown;
  try {
    body = await get<unknown>("/integrations/imap"); // other failures render error.tsx
  } catch (error) {
    if (!(error instanceof ApiError) || !sessionRefused(error.status)) throw error;
    return (
      <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
        <h1 className="text-title font-semibold tracking-tight">Mail intake</h1>
        <p role="alert">
          <span aria-hidden="true">× </span>
          The Intake API refused your session (it may have expired), so the mailboxes can’t be
          shown.
        </p>
        <div>
          <SignInAgain />
        </div>
      </main>
    );
  }
  const status = body === null ? null : parseImapStatus(body);

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-6 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Mail intake</h1>
        <p className="text-muted">
          Attachments mailed to a watched mailbox become documents, as if uploaded. The IMAP
          poller checks each mailbox on a schedule; an operator configures the mailboxes and
          starts the poller (<code>docs/runbooks/imap.md</code>). This page shows their state
          only: no server, account or folder is sent to it.
        </p>
      </div>

      {body === null ? (
        <p role="status">
          <span aria-hidden="true">– </span>
          This Intake API has no mail-intake status route (<code>/integrations/imap</code>): it
          is an older version, so there is nothing to show.
        </p>
      ) : status === null ? (
        <p role="alert">
          <span aria-hidden="true">× </span>
          The API’s answer about the mailboxes couldn’t be read, so no state is shown.
        </p>
      ) : status.mailboxes.length === 0 ? (
        <section aria-labelledby="imap-none" className={panelClass}>
          <h2 id="imap-none" className="text-heading font-semibold">
            No mailbox
          </h2>
          <p>
            {status.action ? (
              <ActionWords words={sentence(status.action)} />
            ) : (
              "No mailbox is configured for this workspace."
            )}
          </p>
        </section>
      ) : (
        status.mailboxes.map((mailbox, i) => (
          <MailboxPanel key={mailbox.name} mailbox={mailbox} index={i} />
        ))
      )}
    </main>
  );
}
