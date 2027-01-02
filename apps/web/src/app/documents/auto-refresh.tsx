"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import {
  INBOX_POLL_MS,
  RESULT_POLL_MS,
  startPolling,
  type PollEnv,
  type PollState,
} from "@/lib/poll";

import { askServer, type PollAnswer } from "@/lib/poll-request";
import type { Position, StageStatus } from "@/lib/api";

import { stopReason } from "./status-word";

const BROWSER: PollEnv = {
  setTimeout: (run, ms) => window.setTimeout(run, ms),
  clearTimeout: (handle) => window.clearTimeout(handle as number),
  hidden: () => document.visibilityState === "hidden",
  onVisibilityChange: (listener) => {
    document.addEventListener("visibilitychange", listener);
    return () => document.removeEventListener("visibilitychange", listener);
  },
};

function seconds(ms: number): string {
  const s = Math.round(ms / 1000);
  return `${s} ${s === 1 ? "second" : "seconds"}`;
}

/**
 * Polls while `enabled`: each check asks the server for a fingerprint of the page (a GET to
 * the poll route, not a Server Action, so Retry and Reprocess never wait behind it; follow-up
 * 294) and reloads the page (router.refresh, which keeps scroll, focus and client state) only
 * when it changed. Hiding the tab aborts the check in flight and pauses the checks (lib/poll.ts).
 * The line it renders says what it is doing, in words; it is not a live region, since it changes
 * every few seconds, except for the failure text, which is announced once.
 */
function AutoRefresh({
  check,
  fingerprint,
  intervalMs,
  enabled,
  settledText,
}: {
  check: (signal: AbortSignal) => Promise<PollAnswer>;
  fingerprint: string;
  intervalMs: number;
  enabled: boolean;
  settledText: string;
}) {
  const router = useRouter();
  const shown = useRef(fingerprint);
  const checkRef = useRef(check);
  const [state, setState] = useState<PollState>({ kind: "polling" });
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    shown.current = fingerprint;
    checkRef.current = check;
  });

  useEffect(() => {
    if (!enabled) return;
    return startPolling({
      intervalMs,
      env: BROWSER,
      onState: setState,
      tick: async (signal) => {
        const answer = await checkRef.current(signal);
        if (signal.aborted) return "continue"; // dropped by lib/poll.ts
        if (!answer.ok) {
          setProblem(answer.message);
          return "failed";
        }
        setProblem(null);
        const changed = answer.fingerprint !== shown.current;
        if (changed) {
          shown.current = answer.fingerprint;
          router.refresh();
        }
        return answer.settled ? "stop" : { changed, resumeInMs: answer.resumeInMs };
      },
    });
  }, [enabled, intervalMs, router]);

  let text: string;
  if (!enabled || state.kind === "stopped") text = settledText;
  else if (state.kind === "hidden") text = "Automatic checks are paused while this tab is hidden.";
  else if (state.kind === "failing") {
    text = `Couldn’t check for changes (${state.failures} ${state.failures === 1 ? "try" : "tries"} failed); next try in ${seconds(state.nextInMs)}.`;
  } else if (state.kind === "slowed") {
    text = `Nothing has changed for a while, or the document is waiting; next check in ${seconds(state.nextInMs)}.`;
  } else text = `Checks for changes every ${seconds(intervalMs)}.`;

  return (
    <p className="text-small text-muted">
      <span aria-hidden="true" className="font-mono">
        {state.kind === "failing" && enabled
          ? "!"
          : enabled && (state.kind === "polling" || state.kind === "slowed")
            ? "↻"
            : "·"}
      </span>{" "}
      {text}
      <span role="status" className="sr-only">
        {enabled && state.kind === "failing" && problem ? `Couldn’t check for changes: ${problem}.` : ""}
      </span>
      {enabled && state.kind === "failing" && problem ? (
        <span className="block">Last error: {problem}.</span>
      ) : null}
    </p>
  );
}

/** The result page: every 3 s until the document settles (U3), then says why it stopped. */
export function ResultAutoRefresh({
  id,
  fingerprint,
  settled,
  position,
  stageStatus,
}: {
  id: string;
  fingerprint: string;
  settled: boolean;
  position: Position;
  stageStatus: StageStatus;
}) {
  return (
    <AutoRefresh
      check={(signal) => askServer({ document: id }, signal)}
      fingerprint={fingerprint}
      intervalMs={RESULT_POLL_MS}
      enabled={!settled}
      settledText={stopReason(position, stageStatus)}
    />
  );
}

/** The inbox: every 15 s, for the page and filter in the URL (U3). */
export function InboxAutoRefresh({
  search,
  fingerprint,
  enabled = true,
}: {
  search: string;
  fingerprint: string;
  enabled?: boolean;
}) {
  return (
    <AutoRefresh
      check={(signal) => askServer({ inbox: search }, signal)}
      fingerprint={fingerprint}
      intervalMs={INBOX_POLL_MS}
      enabled={enabled}
      settledText="This page doesn’t check for changes (its page link was refused). Reload to see new documents."
    />
  );
}
