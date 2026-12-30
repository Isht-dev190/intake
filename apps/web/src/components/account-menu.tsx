"use client";

import Link from "next/link";
import { useEffect, useId, useRef, useState } from "react";

import { smallButtonClass } from "@/components/controls";
import { SignOutButton } from "@/components/sign-out-button";
import { accountKey, accountLabel, type WhoAmI } from "@/lib/whoami";

/**
 * The signed-in account in the header (U9): a button naming the account (and the workspace,
 * when the API names it) that opens a small panel with the details and Sign out. A disclosure,
 * not an ARIA menu: Tab moves through the panel, Escape closes it and returns focus to the
 * button, and clicking or tabbing outside closes it. `who` is null when the API couldn't say
 * who is signed in: the panel says so and still offers Sign out.
 */
export function AccountMenu({ who }: { who: WhoAmI | null }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const panelId = useId();

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      if (root.current && !root.current.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      // Handled inside the panel already (the sign-out warning closes itself on Escape and
      // marks the event): the panel stays open. React's root listener and this one both sit
      // on document, so stopPropagation there can't keep this one from running.
      if (event.defaultPrevented) return;
      if (event.key === "Escape") {
        event.preventDefault();
        setOpen(false);
        button.current?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const label = who ? accountLabel(who) : "Signed in";
  return (
    <div
      ref={root}
      className="relative"
      onBlur={(event) => {
        if (open && !event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false);
      }}
    >
      <button
        ref={button}
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((v) => !v)}
        className={`${smallButtonClass} flex max-w-sidebar items-baseline gap-1`}
      >
        <span className="sr-only">Account: </span>
        <span className="truncate">{label}</span>
        {who?.tenantName ? (
          <span className="truncate text-muted">
            <span aria-hidden="true">· </span>
            <span className="sr-only">, workspace </span>
            {who.tenantName}
          </span>
        ) : null}
        <span aria-hidden="true">{open ? "▴" : "▾"}</span>
      </button>
      <div
        id={panelId}
        hidden={!open}
        // At most the window less the header's side padding (px-6 on each side, 12 steps), so on
        // a narrow window the panel, anchored at the button's right edge, stays on screen.
        className={`${open ? "flex" : "hidden"} absolute right-0 top-full z-10 mt-1 w-max min-w-sidebar max-w-[min(var(--container-dialog),calc(100vw-var(--spacing)*12))] flex-col gap-3 rounded-panel border border-border bg-surface px-4 py-3`}
      >
        {who ? (
          <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
            <dt className="text-muted">Signed in as</dt>
            <dd className="break-all">{label}</dd>
            {who.tenantName ? (
              <>
                <dt className="text-muted">Workspace</dt>
                <dd className="break-all">{who.tenantName}</dd>
              </>
            ) : null}
            <dt className="text-muted">Workspace ID</dt>
            <dd className="font-mono text-small break-all">{who.tenantId}</dd>
          </dl>
        ) : (
          <p>
            Can’t show your account: the Intake API didn’t answer. You can still sign out.
          </p>
        )}
        <div className="flex flex-wrap items-center gap-3">
          {/* Keyed by `open`: a reopened panel starts without the sign-out warning shown. */}
          <SignOutButton
            key={open ? "open" : "closed"}
            owner={who ? accountKey({ kind: "signed_in", who }) : null}
          />
          <Link href="/sign-in" onClick={() => setOpen(false)}>
            Session details
          </Link>
        </div>
      </div>
    </div>
  );
}
