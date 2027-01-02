"use client";

import { useRouter } from "next/navigation";
import { useId, useRef, useState, useTransition } from "react";

import { buttonClass, primaryButtonClass } from "@/components/controls";
import { SignInAgain } from "@/components/sign-in-again";
import { StatusMark } from "@/components/status-mark";
import type { Position, Stage, StageStatus } from "@/lib/api";
import type { WriteOutcome } from "@/lib/documents";

import { reprocessFrom, retryDocument } from "../actions";
import { wasParsed } from "../status-word";

type From = "received" | "parsed";

const FROM_TEXT: Record<From, { label: string; detail: string }> = {
  received: {
    label: "Parse again",
    detail: "Parses the stored file again, then extracts and validates the new text.",
  },
  parsed: {
    label: "Extract again",
    detail: "Keeps the current parse output and runs extraction and validation again.",
  },
};

const STAGE_WORD: Record<Stage, string> = {
  parse: "parse",
  extract: "extraction",
  validate: "validation",
  deliver: "delivery",
};

/** `signIn`: the API refused the session, so the notice offers Sign in (follow-up 320). */
type Notice = { ok: boolean; text: string; signIn: boolean };

/**
 * Retry and reprocess (U2, maintainer decision of 2026-12-27). Retry shows only while a stage is
 * dead and sends the generation on the page; the API refuses a stale one (409), and the refusal
 * is shown in words. Reprocess opens an inline confirm panel (no browser dialog) that asks
 * "parse again" or "extract again" before anything is sent.
 */
export function ResultActions({
  id,
  generation,
  position,
  stageStatus,
  failedStage,
}: {
  id: string;
  generation: number;
  position: Position;
  stageStatus: StageStatus;
  failedStage: Stage | null;
}) {
  const router = useRouter();
  const base = useId();
  const [pending, startTransition] = useTransition();
  // The generation the confirm panel was opened on: it is what gets sent, so a page that
  // refreshed underneath the open panel can't turn the confirm into one for a newer generation
  // (the API refuses the stale one with a 409 instead).
  const [confirming, setConfirming] = useState<number | null>(null);
  const [from, setFrom] = useState<From>("received");
  const [notice, setNotice] = useState<Notice | null>(null);
  const reprocessButton = useRef<HTMLButtonElement>(null);
  const firstChoice = useRef<HTMLInputElement>(null);

  const canExtractAgain = wasParsed(position);
  const dead = stageStatus === "dead";

  const finish = (outcome: WriteOutcome, done: (generation: number) => string) => {
    if (outcome.ok) {
      setNotice({ ok: true, text: done(outcome.document.generation), signIn: false });
    } else {
      const failure = outcome.failure;
      setNotice({ ok: false, text: failure.message, signIn: failure.kind === "signed_out" });
    }
    // Either way the page reloads: a 409 means it is out of date.
    router.refresh();
  };

  const retry = () =>
    startTransition(async () => {
      setNotice(null);
      const outcome = await retryDocument(id, generation);
      finish(
        outcome,
        (g) =>
          `Retry queued: the ${failedStage ? STAGE_WORD[failedStage] : "failed"} stage runs again for generation ${g}.`,
      );
    });

  const openConfirm = () => {
    setNotice(null);
    setFrom(canExtractAgain && failedStage !== "parse" ? "parsed" : "received");
    setConfirming(generation);
    // After the panel renders: focus the chosen option.
    requestAnimationFrame(() => firstChoice.current?.focus());
  };

  const closeConfirm = () => {
    setConfirming(null);
    reprocessButton.current?.focus();
  };

  const reprocess = () =>
    startTransition(async () => {
      if (confirming === null) return;
      const chosen = from;
      const outcome = await reprocessFrom(id, confirming, chosen);
      setConfirming(null);
      finish(
        outcome,
        (g) =>
          `Reprocess queued: generation ${g} starts with ${chosen === "received" ? "parse" : "extraction"}.`,
      );
      reprocessButton.current?.focus();
    });

  return (
    <section aria-labelledby={`${base}-heading`} className="flex flex-col gap-3">
      <h2 id={`${base}-heading`} className="text-heading font-semibold">
        Actions
      </h2>
      <div className="flex flex-wrap items-center gap-3">
        {dead ? (
          <button type="button" className={primaryButtonClass} onClick={retry} disabled={pending}>
            Retry the {failedStage ? STAGE_WORD[failedStage] : "failed"} stage
          </button>
        ) : null}
        <button
          ref={reprocessButton}
          type="button"
          className={buttonClass}
          onClick={confirming !== null ? closeConfirm : openConfirm}
          aria-expanded={confirming !== null}
          aria-controls={`${base}-confirm`}
          disabled={pending}
        >
          Reprocess…
        </button>
        {pending ? (
          <span role="status" className="text-muted">
            Sending…
          </span>
        ) : null}
      </div>
      <p className="text-small text-muted">
        {dead
          ? `Retry runs the failed stage again for generation ${generation}. `
          : "Retry appears when a stage has failed on every attempt. "}
        Reprocess starts a new generation; generation {generation}’s results stay recorded.
      </p>

      {confirming !== null ? (
        <div
          id={`${base}-confirm`}
          role="group"
          aria-labelledby={`${base}-confirm-heading`}
          className="flex flex-col gap-3 rounded-panel border border-control-border bg-surface px-4 py-3"
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              closeConfirm();
            }
          }}
        >
          <h3 id={`${base}-confirm-heading`} className="font-semibold">
            Reprocess this document?
          </h3>
          <fieldset className="flex flex-col gap-2">
            <legend className="text-muted">Run it again from</legend>
            {(["received", "parsed"] as const).map((choice) => {
              const disabled = choice === "parsed" && !canExtractAgain;
              return (
                <label key={choice} className="flex items-baseline gap-2">
                  <input
                    ref={from === choice ? firstChoice : undefined}
                    type="radio"
                    name={`${base}-from`}
                    value={choice}
                    checked={from === choice}
                    disabled={disabled || pending}
                    onChange={() => setFrom(choice)}
                    aria-describedby={`${base}-${choice}-detail`}
                  />
                  <span className="flex flex-col">
                    <span className="font-medium">{FROM_TEXT[choice].label}</span>
                    <span id={`${base}-${choice}-detail`} className="text-small text-muted">
                      {disabled
                        ? "Not possible yet: the document has no parse output."
                        : FROM_TEXT[choice].detail}
                    </span>
                  </span>
                </label>
              );
            })}
          </fieldset>
          <p className="text-small">
            This starts generation {confirming + 1}. Jobs still queued for generation {confirming}{" "}
            are cancelled, and an open review task for it is closed as superseded.
          </p>
          {generation !== confirming ? (
            <p role="alert">
              <StatusMark mark={{ symbol: "!", label: "Changed", tone: "warn" }} /> The document
              moved to generation {generation} while this was open, so the API will refuse this
              confirm. Cancel and look at the page again.
            </p>
          ) : null}
          <div className="flex flex-wrap gap-3">
            <button
              type="button"
              className={primaryButtonClass}
              onClick={reprocess}
              disabled={pending}
            >
              Reprocess: {FROM_TEXT[from].label.toLowerCase()}
            </button>
            <button type="button" className={buttonClass} onClick={closeConfirm} disabled={pending}>
              Cancel
            </button>
          </div>
        </div>
      ) : null}

      <div role="status">
        {notice ? (
          <p>
            <StatusMark
              mark={
                notice.ok
                  ? { symbol: "✓", label: "Done", tone: "ok" }
                  : { symbol: "✗", label: "Not done", tone: "danger" }
              }
            />{" "}
            {notice.text}
          </p>
        ) : null}
        {notice?.signIn ? <SignInAgain className={buttonClass} /> : null}
      </div>
    </section>
  );
}
