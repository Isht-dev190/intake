"use client";

import { useActionState, useEffect, useRef, useState, useTransition } from "react";

import { buttonClass, inputClass, primaryButtonClass } from "@/components/controls";

import {
  chooseFolderAction,
  disconnectAction,
  listFoldersAction,
  pickFolderAction,
  retryAction,
  type ActionState,
} from "./actions";
import type { FolderListOutcome } from "./drive-api";
import { EMPTY_LIST, TRUNCATED_LIST, type DriveFolder } from "./folders";

// The longest input the action reads (actions.ts MAX_INPUT): an ID or a folder URL.
const FOLDER_INPUT_MAX = 512;

function Outcome({ state, id }: { state: ActionState; id: string }) {
  if (state.message === null) return null;
  return state.ok ? (
    <p id={id} role="status" className="text-ok">
      <span aria-hidden="true">✓ </span>
      {state.message}
    </p>
  ) : (
    <p id={id} role="alert" className="text-danger">
      <span aria-hidden="true">× </span>
      {state.message}
    </p>
  );
}

/** The list of folders to pick from, once listed: a radio group (arrow keys move between
 * folders), then one button. The name goes with the ID, for the status to show back. */
function FolderChoices({
  folders,
  current,
  truncated,
}: {
  folders: DriveFolder[];
  current: string | null;
  truncated: boolean;
}) {
  const [state, action, pending] = useActionState(pickFolderAction, {
    ok: null,
    message: null,
    folder: current ?? "",
  });
  const initial = folders.some((f) => f.id === state.folder) ? state.folder : "";
  const [picked, setPicked] = useState(initial);
  const pickedName = folders.find((f) => f.id === picked)?.name ?? "";
  return (
    <form action={action} className="flex flex-col gap-2">
      <fieldset className="flex flex-col gap-2" aria-describedby="drive-pick-hint">
        <legend className="font-medium">Folders at the top of My Drive</legend>
        <span id="drive-pick-hint" className="text-small text-muted">
          Every receipt in the folder is imported, the ones already there included: pick a
          folder kept for receipts.
        </span>
        <ul className="flex max-h-96 flex-col gap-1 overflow-auto">
          {folders.map((folder) => (
            <li key={folder.id}>
              <label className="flex items-baseline gap-2">
                <input
                  type="radio"
                  name="folder"
                  value={folder.id}
                  checked={picked === folder.id}
                  disabled={pending}
                  onChange={() => setPicked(folder.id)}
                />
                <span>
                  {folder.name}
                  {folder.id === current ? (
                    <span className="text-small text-muted"> (watched now)</span>
                  ) : null}
                </span>
              </label>
            </li>
          ))}
        </ul>
      </fieldset>
      <input type="hidden" name="folder_name" value={pickedName} />
      {truncated ? <p className="text-small text-muted">{TRUNCATED_LIST}</p> : null}
      <div>
        <button
          type="submit"
          disabled={pending || picked === "" || picked === current}
          className={primaryButtonClass}
        >
          {pending ? "Saving…" : current ? "Watch this folder instead" : "Watch this folder"}
        </button>
      </div>
      <Outcome state={state} id="drive-pick-outcome" />
    </form>
  );
}

/** Pick the watched folder by name: the API lists the account's top-level folders at Google.
 * `initial` is the list the page fetched (right after connecting, before any folder is
 * chosen); otherwise the person asks for it. Loading, error, empty and success each say so in
 * words; the list's arrival is announced. */
export function FolderPicker({
  initial,
  current,
}: {
  initial: FolderListOutcome | null;
  current: string | null;
}) {
  const [outcome, setOutcome] = useState<FolderListOutcome | null>(initial);
  const [pending, startTransition] = useTransition();
  const list = () =>
    startTransition(async () => {
      setOutcome(await listFoldersAction());
    });
  const folders = outcome?.ok ? outcome.list.folders : null;
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-baseline gap-2">
        <button type="button" onClick={list} disabled={pending} className={buttonClass}>
          {pending ? "Listing…" : outcome === null ? "List my folders" : "List again"}
        </button>
        <p role="status" className="text-small text-muted">
          {pending
            ? "Asking Google for the folders…"
            : folders === null
              ? null
              : `${folders.length} folder${folders.length === 1 ? "" : "s"} listed.`}
        </p>
      </div>
      {outcome !== null && !outcome.ok && !pending ? (
        <p role="alert" className="text-danger">
          <span aria-hidden="true">× </span>
          {outcome.message}
          {outcome.reconnect ? " Disconnect below, then connect the account again." : null}
        </p>
      ) : null}
      {folders !== null && folders.length === 0 ? <p>{EMPTY_LIST}</p> : null}
      {folders !== null && folders.length > 0 && outcome?.ok ? (
        <FolderChoices folders={folders} current={current} truncated={outcome.list.truncated} />
      ) : null}
    </div>
  );
}

/** Choose the watched folder by its ID (or its pasted Drive URL). */
export function FolderForm({ current }: { current: string | null }) {
  const [state, action, pending] = useActionState(chooseFolderAction, {
    ok: null,
    message: null,
    folder: current ?? "",
  });
  return (
    <form action={action} className="flex flex-col gap-2">
      <label htmlFor="drive-folder" className="font-medium">
        Folder ID
      </label>
      <span className="flex flex-wrap items-baseline gap-2">
        <input
          id="drive-folder"
          name="folder"
          // React resets the form after each submission: the field then shows the saved ID,
          // or what was typed when it was refused.
          defaultValue={state.folder}
          required
          maxLength={FOLDER_INPUT_MAX}
          spellCheck={false}
          autoComplete="off"
          aria-describedby={`drive-folder-hint${state.message ? " drive-folder-outcome" : ""}`}
          aria-invalid={state.ok === false ? true : undefined}
          className={`${inputClass} min-w-0 flex-1 font-mono`}
        />
        <button type="submit" disabled={pending} className={primaryButtonClass}>
          {pending ? "Saving…" : current ? "Change folder" : "Watch folder"}
        </button>
      </span>
      <span id="drive-folder-hint" className="text-small text-muted">
        The last part of the folder’s URL, <code>drive.google.com/drive/folders/&lt;ID&gt;</code>;
        pasting the whole URL works too. Every receipt in the folder is imported, the ones already
        there included: use a folder kept for receipts.
      </span>
      <Outcome state={state} id="drive-folder-outcome" />
    </form>
  );
}

/** Poll now; for a stopped connection, re-arm it. Either way refused files are tried again. */
export function RetryButton({ stopped }: { stopped: boolean }) {
  const [state, action, pending] = useActionState(retryAction, {
    ok: null,
    message: null,
    folder: "",
  });
  return (
    <form action={action} className="flex flex-col gap-2">
      <div>
        <button type="submit" disabled={pending} className={buttonClass}>
          {pending ? "Asking…" : stopped ? "Retry now" : "Poll now"}
        </button>
      </div>
      <Outcome state={state} id="drive-retry-outcome" />
    </form>
  );
}

/** Disconnect, behind a confirmation step; focus moves to Confirm, and back on Cancel. */
export function DisconnectButton() {
  const [confirming, setConfirming] = useState(false);
  const [state, action, pending] = useActionState(disconnectAction, {
    ok: null,
    message: null,
    folder: "",
  });
  const confirmRef = useRef<HTMLButtonElement>(null);
  const startRef = useRef<HTMLButtonElement>(null);
  const [returnFocus, setReturnFocus] = useState(false);

  useEffect(() => {
    if (confirming) confirmRef.current?.focus();
    else if (returnFocus) startRef.current?.focus();
  }, [confirming, returnFocus]);

  return (
    <form action={action} className="flex flex-col gap-2">
      {confirming ? (
        <div
          role="group"
          aria-labelledby="drive-disconnect-question"
          className="flex flex-col gap-2"
        >
          <p id="drive-disconnect-question">
            Stop polling and revoke Intake’s access to this Google account? Imported documents
            stay. While a Google Sheets export is connected, the access is not revoked at Google
            (it would end the export too); only the Drive token is deleted.
          </p>
          <span className="flex flex-wrap gap-2">
            <button
              ref={confirmRef}
              type="submit"
              disabled={pending}
              className={`${buttonClass} text-danger`}
            >
              {pending ? "Disconnecting…" : "Confirm disconnect"}
            </button>
            <button
              type="button"
              disabled={pending}
              onClick={() => {
                setReturnFocus(true);
                setConfirming(false);
              }}
              className={buttonClass}
            >
              Cancel
            </button>
          </span>
        </div>
      ) : (
        <div>
          <button
            ref={startRef}
            type="button"
            onClick={() => setConfirming(true)}
            className={buttonClass}
          >
            Disconnect…
          </button>
        </div>
      )}
      <Outcome state={state} id="drive-disconnect-outcome" />
    </form>
  );
}
