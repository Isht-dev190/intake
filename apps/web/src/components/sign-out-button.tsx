"use client";

import { useEffect, useId, useRef, useState, useSyncExternalStore } from "react";

import { signOutAction } from "@/app/sign-in/actions";
import { buttonClass, primaryButtonClass } from "@/components/controls";
import { signOutWarning } from "@/lib/upload";
import { uploadStore } from "@/lib/upload-store";

/**
 * Sign out, in the header's account panel and on the sign-in page. An explicit sign-out empties
 * this tab's upload rows (`app/sign-in/forget-uploads.tsx`), so while a row is unsent (checking,
 * queued, sending or failed) the first press only says what would be dropped (`signOutWarning`)
 * and offers "Sign out anyway" or "Keep signed in" (follow-up 334). With every row finished it
 * signs out at once. An inline panel, not a browser dialog: focus moves to the warning, Escape
 * or "Keep signed in" closes it and returns focus to Sign out. If the last unsent row finishes
 * while the warning is open, the warning goes and focus moves to the plain Sign out button.
 *
 * `owner` is the signed-in account (`accountKey`): only its rows are counted (`rowsFor`), as
 * the inbox shows them. Null when the API can't say who is signed in: then every row in this
 * tab is counted, since sign-out drops them all and none can be told apart.
 */
export function SignOutButton({ owner }: { owner: string | null }) {
  const base = useId();
  const rows = useSyncExternalStore(
    uploadStore.subscribe,
    uploadStore.getSnapshot,
    uploadStore.getServerSnapshot,
  );
  const warning = signOutWarning(owner === null ? rows : uploadStore.rowsFor(owner));
  const [asking, setAsking] = useState(false);
  const first = useRef<HTMLButtonElement>(null);
  const plain = useRef<HTMLButtonElement>(null);
  const message = useRef<HTMLParagraphElement>(null);
  const cleared = warning === null;

  // The rows finished while the warning was open: it is gone, so close it and keep focus on
  // the Sign out that now signs out at once (review of wave 23).
  useEffect(() => {
    if (!cleared || !asking) return;
    setAsking(false); // eslint-disable-line react-hooks/set-state-in-effect -- reset on an outside change
    plain.current?.focus();
  }, [cleared, asking]);

  if (warning === null) {
    return (
      <form action={signOutAction}>
        <button ref={plain} type="submit" className={buttonClass}>
          Sign out
        </button>
      </form>
    );
  }

  const close = () => {
    setAsking(false);
    requestAnimationFrame(() => first.current?.focus());
  };

  return (
    <div className="flex flex-col gap-2">
      <button
        ref={first}
        type="button"
        className={buttonClass}
        aria-expanded={asking}
        aria-controls={`${base}-confirm`}
        onClick={() => {
          if (asking) {
            close();
            return;
          }
          setAsking(true);
          requestAnimationFrame(() => message.current?.focus());
        }}
      >
        Sign out…
      </button>
      <div
        id={`${base}-confirm`}
        hidden={!asking}
        className={`${asking ? "flex" : "hidden"} max-w-prose flex-col gap-2`}
        onKeyDown={(event) => {
          if (event.key !== "Escape") return;
          // Only this warning closes: preventDefault tells the account panel's document
          // listener the Escape is handled, so the panel stays open (`account-menu.tsx`).
          event.preventDefault();
          event.stopPropagation();
          close();
        }}
      >
        <p ref={message} id={`${base}-warning`} tabIndex={-1}>
          {warning}
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <form action={signOutAction}>
            <button type="submit" className={primaryButtonClass} aria-describedby={`${base}-warning`}>
              Sign out anyway
            </button>
          </form>
          <button type="button" className={buttonClass} onClick={close}>
            Keep signed in
          </button>
        </div>
      </div>
    </div>
  );
}
