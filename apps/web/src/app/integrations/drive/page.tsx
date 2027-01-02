import type { Metadata } from "next";
import { headers } from "next/headers";

import { primaryButtonClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { sessionToken } from "@/lib/auth";
import type { Mark } from "@/lib/status";

import {
  getDriveStatus,
  listFolders,
  type ConnectionStatus,
  type DriveConnection,
  type DriveStatus,
  type FolderListOutcome,
  type RevokeStatus,
} from "./drive-api";
import { DisconnectButton, FolderForm, FolderPicker, RetryButton } from "./drive-controls";
import { REVOKE_DEADLINE_CLASS, callbackNotice, folderLabel } from "./folders";

export const metadata: Metadata = { title: "Google Drive · Intake" };

// Every state as a symbol plus words, never by colour alone (CLAUDE.md §9).
const STATUS_MARK: Record<ConnectionStatus, Mark> = {
  active: { symbol: "●", label: "Active", tone: "ok" },
  reconnect_needed: { symbol: "!", label: "Reconnect needed", tone: "warn" },
  failed: { symbol: "×", label: "Polling stopped", tone: "danger" },
  disconnected: { symbol: "○", label: "Disconnected", tone: "muted" },
};

const REVOKE_MARK: Record<RevokeStatus, Mark> = {
  pending: { symbol: "◔", label: "Revoking Intake’s access at Google", tone: "muted" },
  revoked: { symbol: "✓", label: "Access revoked at Google", tone: "ok" },
  failed: { symbol: "!", label: "Access not revoked: remove it by hand", tone: "danger" },
  superseded: { symbol: "○", label: "Revoke replaced by a new connection", tone: "muted" },
  skipped_shared: {
    symbol: "!",
    label: "Access not revoked: Google Sheets export shares it",
    tone: "warn",
  },
  // A revoke that passed its deadline with no poller (follow-ups 174, 490).
  expired: {
    symbol: "!",
    label: "Access not revoked: no poller finished the revoke in time; remove it by hand",
    tone: "danger",
  },
};

function revokeMark(connection: DriveConnection): Mark | null {
  if (connection.revoke_status === null) return null;
  // An API before migration 0033 recorded an expired revoke as `failed` with this class.
  if (
    connection.revoke_status === "failed" &&
    connection.last_error_class === REVOKE_DEADLINE_CLASS
  ) {
    return REVOKE_MARK.expired;
  }
  return REVOKE_MARK[connection.revoke_status];
}

const panelClass = "flex flex-col gap-3 rounded-panel border border-border bg-surface px-4 py-4";

/** The connect URL from the API, if it is an http(s) URL (never a script URL). */
function safeUrl(raw: string | null): URL | null {
  if (raw === null) return null;
  try {
    const url = new URL(raw);
    return url.protocol === "http:" || url.protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}

/** The host this page was requested under, parsed (null when absent or malformed). */
function pageHost(host: string | null): URL | null {
  if (host === null) return null;
  try {
    return new URL(`http://${host}`);
  } catch {
    return null;
  }
}

async function ConnectPanel({ status, again }: { status: DriveStatus; again: boolean }) {
  const url = safeUrl(status.connect_url);
  if (url === null) return null;
  const signedIn = (await sessionToken()) !== null;
  const page = pageHost((await headers()).get("host"));
  const here = page?.hostname ?? null;
  // The browser sends this app's sign-in cookie to the API only under the same host name
  // (cookies ignore the port). Under another name the API would not see the sign-in.
  const otherHost = signedIn && here !== null && here !== url.hostname;
  const samePage =
    otherHost && page !== null
      ? `${page.protocol}//${url.hostname}${page.port ? `:${page.port}` : ""}/integrations/drive`
      : null;
  return (
    <section aria-labelledby="drive-connect" className={panelClass}>
      <h2 id="drive-connect" className="text-heading font-semibold">
        {again ? "Connect again" : "Connect a Google account"}
      </h2>
      <p>
        Connecting opens the Intake API itself at <code>{url.host}</code>, not this web app. The
        API sets a short-lived cookie in this browser, then sends you to Google; Google’s answer
        comes back to the API, which accepts it only from the browser carrying that cookie. So
        start and finish in this browser. Google then sends you back to this page to choose
        the folder from a list. (If the API has no return address set, it shows a short JSON
        status instead: come back to this page yourself.)
      </p>
      {otherHost ? (
        <p role="alert" className="text-warn">
          <span aria-hidden="true">! </span>
          You’re signed in on <code>{here}</code>, but the API is at <code>{url.hostname}</code>:
          your browser won’t send the sign-in there, so the API would not know your workspace.
          {samePage ? (
            <>
              {" "}
              Open <a href={samePage}>this page on {url.hostname}</a>, sign in there, then connect.
            </>
          ) : null}
        </p>
      ) : (
        <div>
          <a href={url.href} className={`${primaryButtonClass} inline-block no-underline`}>
            {again ? "Connect again with Google" : "Connect with Google"}
          </a>
        </div>
      )}
      <p className="text-small text-muted">
        Intake asks for read access to the Drive files of the account ({status.scope}) and
        imports only the folder you choose.
      </p>
    </section>
  );
}

function FolderName({ connection }: { connection: DriveConnection }) {
  const label = folderLabel(connection.folder_id, connection.folder_name);
  if (label.id === null) return <>{label.text}</>;
  return (
    <>
      {label.name ? <span>{label.name} </span> : null}
      <span className={label.name ? "font-mono text-small text-muted" : "font-mono"}>
        {label.name ? `(${label.id})` : label.id}
      </span>
    </>
  );
}

function ConnectionDetails({
  connection,
  refused,
  revokeDeadline,
}: {
  connection: DriveConnection;
  refused: number | null;
  revokeDeadline: string | null;
}) {
  const live = connection.status !== "disconnected";
  const revoke = revokeMark(connection);
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
      <dt className="text-muted">Status</dt>
      <dd>
        <StatusMark mark={STATUS_MARK[connection.status]} />
      </dd>
      {revoke ? (
        <>
          <dt className="text-muted">Access at Google</dt>
          <dd>
            <StatusMark mark={revoke} />
          </dd>
        </>
      ) : null}
      {connection.revoke_status === "pending" && revokeDeadline ? (
        <>
          <dt className="text-muted">Revoke deadline</dt>
          <dd>
            <Timestamp iso={revokeDeadline} />
          </dd>
        </>
      ) : null}
      <dt className="text-muted">Folder</dt>
      <dd>
        <FolderName connection={connection} />
      </dd>
      <dt className="text-muted">Connected</dt>
      <dd>
        <Timestamp iso={connection.created_at} />
      </dd>
      {connection.disconnected_at ? (
        <>
          <dt className="text-muted">Disconnected</dt>
          <dd>
            <Timestamp iso={connection.disconnected_at} />
          </dd>
        </>
      ) : null}
      <dt className="text-muted">Last poll</dt>
      <dd>{connection.last_polled_at ? <Timestamp iso={connection.last_polled_at} /> : "never"}</dd>
      <dt className="text-muted">Last good poll</dt>
      <dd>
        {connection.last_success_at ? <Timestamp iso={connection.last_success_at} /> : "never"}
      </dd>
      {live && connection.status === "active" && connection.folder_id ? (
        <>
          <dt className="text-muted">Next poll</dt>
          <dd>
            <Timestamp iso={connection.next_poll_at} />
          </dd>
        </>
      ) : null}
      <dt className="text-muted">Failures in a row</dt>
      <dd>{connection.consecutive_failures}</dd>
      <dt className="text-muted">Last error</dt>
      <dd className="font-mono">{connection.last_error_class ?? "none"}</dd>
      <dt className="text-muted">Documents imported</dt>
      <dd>{connection.documents_created}</dd>
      {live ? (
        <>
          <dt className="text-muted">Files refused</dt>
          <dd>{refused ?? "unknown"}</dd>
        </>
      ) : null}
    </dl>
  );
}

export default async function DrivePage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const status = await getDriveStatus(); // failures render error.tsx
  const connection = status.connection;
  const live = connection !== null && connection.status !== "disconnected";
  const query = await searchParams;
  const notice = callbackNotice(
    query.drive,
    query.reason,
    connection?.status ?? null,
    connection?.folder_id ?? null,
  );
  // Right after connecting, with no folder yet, the list is fetched for the page, so picking is
  // the next click. Otherwise it is fetched only when asked for: each list is a Google call.
  const folders: FolderListOutcome | null =
    status.configured && connection?.status === "active" && connection.folder_id === null
      ? await listFolders()
      : null;
  const urgent =
    connection !== null &&
    (connection.status === "failed" ||
      connection.status === "reconnect_needed" ||
      connection.revoke_status === "failed" ||
      connection.revoke_status === "expired");

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-6 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Google Drive</h1>
        <p className="text-muted">
          Receipts dropped into one Drive folder become documents, as if uploaded. The API’s
          poller checks the folder on a schedule.
        </p>
      </div>

      {!status.configured ? (
        <section aria-labelledby="drive-not-configured" className={panelClass}>
          <h2 id="drive-not-configured" className="text-heading font-semibold">
            Not configured
          </h2>
          <p>
            This Intake API has no Google OAuth client, so nothing can be connected yet. An
            operator creates one and stores it as described in{" "}
            <code>docs/runbooks/google-drive.md</code> (sections 1 and 2), then restarts the API.
          </p>
        </section>
      ) : null}

      {notice ? (
        <p role={notice.ok ? "status" : "alert"} className={notice.ok ? "text-ok" : "text-danger"}>
          <span aria-hidden="true">{notice.ok ? "✓ " : "× "}</span>
          {notice.text}
          {notice.reason ? (
            <span className="text-small text-muted">
              {" "}
              (code <code>{notice.reason}</code>)
            </span>
          ) : null}
        </p>
      ) : null}

      {status.action && status.configured ? (
        <p role={urgent ? "alert" : "status"} className={urgent ? "text-danger" : undefined}>
          <span className="font-medium">Next step: </span>
          {status.action}
        </p>
      ) : null}

      {connection === null ? (
        status.configured ? (
          <p className="text-muted">No Google account has been connected to this workspace.</p>
        ) : null
      ) : (
        <section aria-labelledby="drive-connection" className={panelClass}>
          <h2 id="drive-connection" className="text-heading font-semibold">
            {live ? "Connection" : "Last connection"}
          </h2>
          <ConnectionDetails
            connection={connection}
            refused={status.files_refused}
            revokeDeadline={status.revoke_deadline_at ?? null}
          />
        </section>
      )}

      {live ? (
        <section aria-labelledby="drive-folder-heading" className={panelClass}>
          <h2 id="drive-folder-heading" className="text-heading font-semibold">
            Folder
          </h2>
          {connection.status === "reconnect_needed" ? (
            <p className="text-muted">Connect the account again to list its folders.</p>
          ) : (
            <FolderPicker initial={folders} current={connection.folder_id} />
          )}
          <p className="text-small text-muted">
            Intake has read-only access to Drive, so it can’t create a folder: to use a new one,
            create it in Google Drive, then list the folders again.
          </p>
          <details className="flex flex-col gap-2">
            <summary className="cursor-pointer font-medium">
              Enter a folder ID or URL instead
            </summary>
            <p className="text-small text-muted">
              For a folder inside another folder or on a shared drive: the list shows only the
              top of My Drive.
            </p>
            <FolderForm current={connection.folder_id} />
          </details>
        </section>
      ) : null}

      {live && connection.status !== "reconnect_needed" ? (
        <section aria-labelledby="drive-retry" className={panelClass}>
          <h2 id="drive-retry" className="text-heading font-semibold">
            {connection.status === "failed" ? "Retry" : "Poll"}
          </h2>
          <p className="text-muted">
            {connection.status === "failed"
              ? "Polling stopped. Fix the cause shown above, then retry."
              : "Poll the folder now instead of waiting for the schedule. Files refused earlier are tried again."}
          </p>
          <RetryButton stopped={connection.status === "failed"} />
        </section>
      ) : null}

      {status.configured && (!live || connection.status === "reconnect_needed") ? (
        <ConnectPanel status={status} again={connection !== null} />
      ) : null}

      {live ? (
        <section aria-labelledby="drive-disconnect" className={panelClass}>
          <h2 id="drive-disconnect" className="text-heading font-semibold">
            Disconnect
          </h2>
          <p className="text-muted">
            Stops polling at once. The poller then revokes Intake’s access at Google and deletes
            the stored token; if Google refuses, this page says so and how to remove the access
            by hand. The poller runs only where an operator started it: if it hasn’t revoked
            the access by the deadline this page then shows, the stored token is deleted without
            a revoke, and the access must be removed by hand.
          </p>
          <p className="text-muted">
            Google Sheets export uses the same Google app access. While a Sheets export is
            connected, the poller deletes the Drive token without revoking at Google, because
            Google may end the Sheets access too. Revoking at Google by hand ends both.
          </p>
          <DisconnectButton />
        </section>
      ) : null}
    </main>
  );
}
