"use server";

/**
 * Server Actions for the Google Drive screen. Each is a public POST endpoint, so its input is
 * checked here before it reaches the API (which checks it again). Signed in, the session is
 * forwarded; otherwise the API serves the loopback dev workspace only.
 */

import { refresh } from "next/cache";

import { chooseFolder, disconnectDrive, retryDrive } from "./drive-api";

export type ActionState = { ok: boolean | null; message: string | null; folder: string };

// A Drive file ID, as the API accepts it (drive.py FolderIn).
const FOLDER_ID = /^[A-Za-z0-9_-]{1,128}$/;
// A folder's URL: https://drive.google.com/drive/folders/<id> (with or without /u/<n>/ and a
// query string). The ID is taken from it; nothing else of the URL is sent.
const FOLDER_URL =
  /^https:\/\/drive\.google\.com\/drive\/(?:u\/\d{1,2}\/)?folders\/([A-Za-z0-9_-]{1,128})(?:[?#].*)?$/;
const MAX_INPUT = 512;

/** The folder ID from what the person typed or pasted: an ID, or the folder's URL. */
function folderIdOf(raw: string): string | null {
  const value = raw.trim();
  if (FOLDER_ID.test(value)) return value;
  return FOLDER_URL.exec(value)?.[1] ?? null;
}

export async function chooseFolderAction(
  _previous: ActionState,
  form: FormData,
): Promise<ActionState> {
  const raw = form.get("folder");
  const typed = typeof raw === "string" ? raw.slice(0, MAX_INPUT) : "";
  const folder = folderIdOf(typed);
  if (folder === null) {
    return {
      ok: false,
      folder: typed,
      message:
        "That isn’t a folder ID: use the last part of the folder’s Drive URL (letters, digits, - and _), or paste the whole URL.",
    };
  }
  const outcome = await chooseFolder(folder);
  if (!outcome.ok) return { ok: false, folder: typed, message: outcome.message };
  refresh();
  return {
    ok: true,
    folder,
    message: `Watching folder ${folder}. The next poll imports the receipts in it, those already there included.`,
  };
}

export async function retryAction(): Promise<ActionState> {
  const outcome = await retryDrive();
  if (!outcome.ok) return { ok: false, folder: "", message: outcome.message };
  refresh();
  return {
    ok: true,
    folder: "",
    message: "Polling re-armed: the next poll runs soon and tries refused files again.",
  };
}

export async function disconnectAction(): Promise<ActionState> {
  const outcome = await disconnectDrive();
  if (!outcome.ok) return { ok: false, folder: "", message: outcome.message };
  refresh();
  return {
    ok: true,
    folder: "",
    message:
      "Disconnected: polling stopped. The poller now revokes Intake’s access at Google and then deletes the stored token. Imported documents stay.",
  };
}
