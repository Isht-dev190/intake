/**
 * The Drive screen's pure parts (decision A3 of 2026-12-27; ADR 0024 amendment): reading
 * the API's folder list defensively, the folder ID from what a person pasted, the callback's
 * outcome codes and the words the screen shows. No imports, so `node --test scripts/drive-folders.test.mjs` loads it directly.
 *
 * Folder names come from the person's Google account: untrusted display strings. The API
 * already strips control characters; React escapes them; nothing here interprets them.
 */

/** Mirrors drive.py `FolderOut`. */
export type DriveFolder = { id: string; name: string };

/** Mirrors drive.py `FolderList`. */
export type FolderList = {
  folders: DriveFolder[];
  truncated: boolean;
  can_create_folder: boolean;
};

// A Drive file ID, as the API accepts it (drive.py `FolderIn`, `_FILE_ID`).
export const FOLDER_ID = /^[A-Za-z0-9_-]{1,128}$/;
// A folder's URL: https://drive.google.com/drive/folders/<id> (with or without /u/<n>/ and a
// query string). The ID is taken from it; nothing else of the URL is sent.
const FOLDER_URL =
  /^https:\/\/drive\.google\.com\/drive\/(?:u\/\d{1,2}\/)?folders\/([A-Za-z0-9_-]{1,128})(?:[?#].*)?$/;
// drive.py `FOLDER_NAME_MAX`: the API cuts a longer name; the screen never sends more.
export const FOLDER_NAME_MAX = 200;
// The most folders the API can list (2 pages of up to 1000; drive.py `FOLDER_PAGES`).
const MAX_FOLDERS = 2000;

/** The folder ID from what the person typed or pasted: an ID, or the folder's URL. */
export function folderIdOf(raw: string): string | null {
  const value = raw.trim();
  if (FOLDER_ID.test(value)) return value;
  return FOLDER_URL.exec(value)?.[1] ?? null;
}

/** The API's folder list, or null when the body isn't one (then the screen says so). Entries
 * with an ID the API would refuse, or no name, are dropped rather than shown. */
export function parseFolderList(body: unknown): FolderList | null {
  if (typeof body !== "object" || body === null) return null;
  const { folders, truncated, can_create_folder: canCreate } = body as Record<string, unknown>;
  if (!Array.isArray(folders) || typeof truncated !== "boolean") return null;
  const seen = new Set<string>();
  const out: DriveFolder[] = [];
  for (const item of folders.slice(0, MAX_FOLDERS)) {
    if (typeof item !== "object" || item === null) continue;
    const { id, name } = item as Record<string, unknown>;
    if (typeof id !== "string" || !FOLDER_ID.test(id) || seen.has(id)) continue;
    if (typeof name !== "string" || name.trim() === "") continue;
    seen.add(id);
    out.push({ id, name: name.slice(0, FOLDER_NAME_MAX) });
  }
  return { folders: out, truncated, can_create_folder: canCreate === true };
}

/** How the watched folder is named on the screen: its name with its ID, the ID alone when the
 * folder was given by ID, or "none chosen". */
export function folderLabel(folderId: string | null, folderName: string | null | undefined) {
  if (folderId === null) return { name: null, id: null, text: "none chosen" };
  const name = folderName?.trim() ? folderName : null;
  return { name, id: folderId, text: name ? `${name} (${folderId})` : folderId };
}

/** A failed callback's notice: what happened, and the short reason code the API sent (shown
 * so a person can quote it; null when the query carried none the screen knows). */
export type CallbackNotice = { ok: boolean; text: string; reason?: string | null };

// drive.py `CallbackOutcome`: the codes the API's callback sends a browser back with.
const FAILED_CALLBACK: Record<string, string> = {
  refused:
    "The connection wasn’t completed: the attempt expired, was used already, or was started in another browser. Nothing was connected; connect again from this browser.",
  denied: "Google access wasn’t allowed, so nothing was connected.",
  failed: "Google or the Intake API failed while connecting. Nothing was connected; try again.",
  busy: "Too many connection attempts at once. Wait a minute, then connect again.",
};

// drive.py `CallbackReason` (`&reason=<code>`, follow-up 162), each under the one outcome the
// API pairs it with (drive.py `_OUTCOME`): a pair the API never sends shows the outcome's
// general words only.
const REASON_TEXT: Record<string, { outcome: string; text: string }> = {
  state: {
    outcome: "refused",
    text: "The connection attempt was unknown or already used. Nothing was connected; connect again.",
  },
  browser: {
    outcome: "refused",
    text: "The connection was started in another browser, or this browser’s connection cookie was missing. Nothing was connected; start and finish in this browser.",
  },
  expired: {
    outcome: "refused",
    text: "The connection attempt expired before Google sent you back. Nothing was connected; connect again.",
  },
  access_denied: {
    outcome: "denied",
    text: "Google access wasn’t allowed, so nothing was connected.",
  },
  google: {
    outcome: "refused",
    text: "Google returned an error instead of access. Nothing was connected; connect again.",
  },
  no_code: {
    outcome: "refused",
    text: "Google sent no authorization code. Nothing was connected; connect again.",
  },
  code_refused: {
    outcome: "refused",
    text: "Google refused the authorization code. Nothing was connected; connect again.",
  },
  scope: {
    outcome: "refused",
    text: "Drive access wasn’t granted on Google’s consent screen. Nothing was connected; connect again and allow it.",
  },
  no_refresh_token: {
    outcome: "failed",
    text: "Google sent no lasting access. Remove Intake’s access at myaccount.google.com/connections, then connect again.",
  },
  unconfigured: {
    outcome: "failed",
    text: "This Intake API has no Google OAuth client, so nothing can be connected yet.",
  },
  unreachable: {
    outcome: "failed",
    text: "Google didn’t answer in time. Nothing was connected; try again.",
  },
  exchange: {
    outcome: "failed",
    text: "Google refused the Intake API’s request for access. Nothing was connected; the operator should check the OAuth client.",
  },
  conflict: {
    outcome: "failed",
    text: "Two connections were finished at once. Reload this page; connect again if it shows none.",
  },
  database: {
    outcome: "failed",
    text: "The Intake API’s database was unavailable. Nothing was connected; try again.",
  },
  rate_limit: {
    outcome: "busy",
    text: "Too many connection attempts at once. Wait a minute, then connect again.",
  },
};

/** The notice after the API's callback sends the browser back (`?drive=<code>&reason=<code>`).
 * Only the known codes are shown (the query is the browser's, not the API's), and "connected"
 * only while the page shows an active connection. */
export function callbackNotice(
  param: string | string[] | undefined,
  reasonParam: string | string[] | undefined,
  status: string | null,
  folderId: string | null,
): CallbackNotice | null {
  if (typeof param !== "string") return null;
  if (param === "connected") {
    if (status !== "active") return null;
    return {
      ok: true,
      text:
        folderId === null
          ? "Google account connected. Choose the folder to watch below."
          : "Google account connected again. The folder below is still watched.",
    };
  }
  const text = Object.hasOwn(FAILED_CALLBACK, param) ? FAILED_CALLBACK[param] : undefined;
  if (text === undefined) return null;
  const known =
    typeof reasonParam === "string" && Object.hasOwn(REASON_TEXT, reasonParam)
      ? REASON_TEXT[reasonParam]
      : undefined;
  if (known === undefined || known.outcome !== param) return { ok: false, text, reason: null };
  return { ok: false, text: known.text, reason: reasonParam as string };
}

/** drive.py `REVOKE_DEADLINE_CLASS`: the revoke passed its deadline with no poller, and the
 * token was deleted without a revoke at Google (follow-up 174). */
export const REVOKE_DEADLINE_CLASS = "RevokeDeadline";

/** What the picker says about an empty list. drive.readonly can't create a folder, so the
 * person makes one in Drive; there is no "create a folder" button (decision A3). */
export const EMPTY_LIST =
  "There are no folders at the top of this account’s My Drive. Create one in Google Drive (Intake has read-only access, so it can’t create one for you), then list the folders again.";

export const TRUNCATED_LIST =
  "Only the first folders by name are listed. If yours isn’t here, enter its ID or URL below.";
