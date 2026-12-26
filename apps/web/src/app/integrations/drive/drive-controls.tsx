"use client";

import { useActionState, useEffect, useRef, useState } from "react";

import { buttonClass, inputClass, primaryButtonClass } from "@/components/controls";

import {
  chooseFolderAction,
  disconnectAction,
  retryAction,
  type ActionState,
} from "./actions";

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
