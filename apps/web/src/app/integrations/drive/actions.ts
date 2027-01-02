"use server";

/**
 * Server Actions for the Google Drive screen. Each is a public POST endpoint, so its input is
 * checked here before it reaches the API (which checks it again). Signed in, the session is
 * forwarded; otherwise the API serves the loopback dev workspace only.
 */

import { refresh } from "next/cache";

import {
  chooseFolder,
  disconnectDrive,
  listFolders,
  retryDrive,
  type FolderListOutcome,
} from "./drive-api";
import { FOLDER_ID, FOLDER_NAME_MAX, folderIdOf } from "./folders";

export type ActionState = { ok: boolean | null; message: string | null; folder: string };

const MAX_INPUT = 512;

/** List the account's top-level folders for the picker (a Google call made by the API). */
export async function listFoldersAction(): Promise<FolderListOutcome> {
  return listFolders();
}

/** Watch the folder picked from the list: its ID and the name the list showed. */
export async function pickFolderAction(
  _previous: ActionState,
  form: FormData,
): Promise<ActionState> {
  const id = form.get("folder");
  const rawName = form.get("folder_name");
  if (typeof id !== "string" || !FOLDER_ID.test(id)) {
    return { ok: false, folder: "", message: "Choose one of the listed folders first." };
  }
  const name = typeof rawName === "string" ? rawName.slice(0, FOLDER_NAME_MAX).trim() : "";
  const outcome = await chooseFolder(id, name || undefined);
  if (!outcome.ok) return { ok: false, folder: id, message: outcome.message };
  refresh();
  return {
    ok: true,
    folder: id,
    message: `Watching “${name || id}”. The next poll imports the receipts in it, those already there included.`,
  };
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
