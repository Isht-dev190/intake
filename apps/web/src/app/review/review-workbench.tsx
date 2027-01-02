"use client";

import Link from "next/link";
import { useEffect, useEffectEvent, useMemo, useRef, useState, useTransition, type Ref } from "react";
import { flushSync } from "react-dom";

import { buttonClass, panelInputClass, primaryButtonClass } from "@/components/controls";
import { SignInAgain } from "@/components/sign-in-again";
import { RuleDetail } from "@/components/rule-detail";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { matchedWithOcrTolerance } from "@/lib/field-boxes";
import { pageImagesUnread, toReceipt, type Receipt } from "@/lib/receipt";
import type { FieldProblem, ReviewFailure, TaskDetail } from "@/lib/review";
import {
  REVIEWER_MAX_LENGTH,
  REVIEWER_PATTERN,
  isReviewerName,
} from "@/lib/reviewer";
import { DECISION_MARK, POSITION_LABEL, RULE_MARK, taskStatusMark } from "@/lib/status";

import {
  approveAction,
  nextTaskAction,
  rejectAction,
  reloadTaskAction,
  saveEditsAction,
} from "./actions";
import {
  changedValue,
  diff,
  editedPaths,
  focusAfterRemoval,
  inputPaths,
  pathLabel,
  problemsAfterRemoval,
  problemsInDraft,
  refAfterDiscard,
  refAfterRemoval,
  refAfterSave,
  refEditPath,
  refValue,
  refVerdictPath,
  toDraft,
  withoutRow,
  type Draft,
  type FieldRef,
  type RowRef,
} from "./draft";
import { PageViewer } from "./page-viewer";
import { ReceiptPanel } from "./receipt-panel";

const REVIEWER_RULE = "Use 1–64 letters, digits, or . _ @ - (no spaces).";

type Action = "next" | "reload" | "save" | "approve" | "reject";
type Notice =
  | { tone: "ok"; text: string }
  | { tone: "failure"; failure: ReviewFailure; during: Action };

const PENDING_TEXT: Record<Action, string> = {
  next: "Claiming the next task…",
  reload: "Reloading the task…",
  save: "Saving your edits…",
  approve: "Approving…",
  reject: "Rejecting…",
};

/** The API's 409 messages (review.py) in plain words. */
function conflictText(message: string): string {
  if (message.startsWith("stale generation")) {
    return "The document was reprocessed since this task was shown, so this review no longer applies.";
  }
  if (message.includes("claimed by another reviewer")) {
    return "Another reviewer holds this task now.";
  }
  const decided = /^review task already (\w+)$/.exec(message);
  if (decided) return `This task was already ${decided[1]}.`;
  return message;
}

// The hint sets its own text colour: inside a primary button it would otherwise inherit the
// button's (text-background on its surface background, an empty box; follow-up 520).
function Kbd({ children }: { children: string }) {
  return (
    <kbd className="rounded-control border border-border bg-surface px-1 font-mono text-small text-foreground">
      {children}
    </kbd>
  );
}

// Signed in, the API records the account, so the browser sends no name: `claimedAs` is then ""
// (never a valid name, so a lapsed session can't turn it into a self-reported one).
const ACCOUNT = "";

export function ReviewWorkbench({
  initialReviewer,
  signedIn,
}: {
  initialReviewer: string;
  signedIn: boolean;
}) {
  const [name, setName] = useState(initialReviewer);
  const [nameError, setNameError] = useState<string | null>(null);
  const [claimedAs, setClaimedAs] = useState<string | null>(null);
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [queueEmpty, setQueueEmpty] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [problems, setProblems] = useState<FieldProblem[]>([]);
  // The field outlined on the page image (follow-up 299), for one task and generation only.
  const [picked, setPicked] = useState<{ scope: string; ref: FieldRef } | null>(null);
  const [reason, setReason] = useState("");
  const [reasonError, setReasonError] = useState<string | null>(null);
  const [pending, setPending] = useState<Action | null>(null);
  const [isPending, startTransition] = useTransition();

  const nameInput = useRef<HTMLInputElement>(null);
  const reasonInput = useRef<HTMLInputElement>(null);
  const firstField = useRef<HTMLInputElement>(null);
  const taskHeading = useRef<HTMLHeadingElement>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const editForm = useRef<HTMLFormElement>(null);
  // Where the keyboard focus goes when the form's controls changed under it: a disabled or
  // removed control drops it to the page (follow-up 974).
  const focusNext = useRef<"edit" | "form" | null>(null);

  const task = detail?.task ?? null;
  const receipt = task ? toReceipt(task.receipt) : null;
  const decided = task !== null && task.status !== "open";
  const blocked =
    notice?.tone === "failure" &&
    notice.during !== "next" &&
    (notice.failure.kind === "conflict" || notice.failure.kind === "not_found");
  const actionable = task !== null && !decided && !detail?.stale && !blocked;
  const canNext = !isPending && !actionable;
  const editing = draft !== null;
  const scope = task ? `${task.id}:${task.generation}` : null;
  const selectedRef = picked !== null && picked.scope === scope ? picked.ref : null;

  function pick(ref: FieldRef | null) {
    setPicked(ref === null || scope === null ? null : { scope, ref });
  }

  // Move focus to the task when a new one arrives or its status changes, so it is announced.
  const focusKey = task ? `${task.id}:${task.status}` : null;
  useEffect(() => {
    if (focusKey) taskHeading.current?.focus();
  }, [focusKey]);

  useEffect(() => {
    if (editing) firstField.current?.focus();
  }, [editing]);

  // After a save or a discard: back to Edit fields; after a refused save, to the first field
  // with a problem, else to Save. Only once the controls are enabled again.
  useEffect(() => {
    if (isPending || focusNext.current === null) return;
    const to = focusNext.current;
    focusNext.current = null;
    if (document.activeElement !== document.body) return; // the reviewer has moved on
    const form = editForm.current;
    const target =
      to === "edit"
        ? editButton.current
        : (form?.querySelector<HTMLElement>('[aria-invalid="true"]') ??
          form?.querySelector<HTMLElement>('button[type="submit"]'));
    target?.focus();
  }, [isPending, editing]);

  function run(action: Action, work: () => Promise<void>) {
    setPending(action);
    startTransition(async () => {
      try {
        await work();
      } catch (cause) {
        // The web server itself didn't answer the action (stopped, or the network dropped).
        console.error(cause);
        setNotice({
          tone: "failure",
          during: action,
          failure: { kind: "unreachable", message: "The web server didn’t answer the request." },
        });
      } finally {
        setPending(null);
      }
    });
  }

  function showTask(next: TaskDetail, reviewer: string | null) {
    setDetail(next);
    if (reviewer !== null) setClaimedAs(reviewer);
    setDraft(null);
    setProblems([]);
    setReason("");
    setReasonError(null);
  }

  function next() {
    if (!signedIn && !isReviewerName(name)) {
      setNameError(REVIEWER_RULE);
      nameInput.current?.focus();
      return;
    }
    setNameError(null);
    const reviewer = signedIn ? ACCOUNT : name;
    run("next", async () => {
      const out = await nextTaskAction(reviewer);
      if (!out.ok) {
        setNotice({ tone: "failure", failure: out.failure, during: "next" });
        return;
      }
      setNotice(null);
      if (out.data.task === null) {
        setDetail(null);
        setQueueEmpty(true);
      } else {
        setQueueEmpty(false);
        showTask(out.data.task, reviewer);
      }
    });
  }

  function reload() {
    if (!task) return;
    const id = task.id;
    run("reload", async () => {
      const out = await reloadTaskAction(id);
      if (!out.ok) {
        setNotice({ tone: "failure", failure: out.failure, during: "reload" });
        return;
      }
      setNotice(null);
      showTask(out.data, null);
    });
  }

  function startEditing() {
    if (!actionable || !receipt || editing) return;
    setProblems([]);
    setDraft(toDraft(receipt));
  }

  function save() {
    if (!task || !receipt || !draft || claimedAs === null) return;
    const edits = diff(receipt, draft);
    if (edits.length === 0) {
      focusNext.current = "edit";
      if (selectedRef) pick(refAfterSave(selectedRef, receipt, draft));
      setDraft(null);
      setProblems([]);
      setNotice({ tone: "ok", text: "No changes to save." });
      return;
    }
    const { id, generation } = task;
    const reviewer = claimedAs;
    run("save", async () => {
      focusNext.current = "form";
      const out = await saveEditsAction(id, generation, reviewer, edits);
      if (!out.ok) {
        if (out.failure.kind === "invalid") {
          setProblems(problemsInDraft(out.failure.problems, receipt, draft));
        }
        setNotice({ tone: "failure", failure: out.failure, during: "save" });
        return;
      }
      focusNext.current = "edit";
      // The one outlined now: "Show on page" can be pressed while a save is on its way.
      setPicked((now) => {
        const ref = now?.scope === scope ? refAfterSave(now.ref, receipt, draft) : null;
        return ref === null || scope === null ? null : { scope, ref };
      });
      showTask(out.data, null);
      const n = edits.length;
      setNotice({ tone: "ok", text: `Saved ${n} ${n === 1 ? "change" : "changes"}.` });
    });
  }

  /** The refusal's notice goes once nothing it named is left in the form. */
  function clearProblems() {
    setProblems([]);
    if (notice?.tone === "failure" && notice.failure.kind === "invalid") setNotice(null);
  }

  function discard() {
    focusNext.current = "edit";
    if (draft && selectedRef) pick(refAfterDiscard(selectedRef, draft));
    setDraft(null);
    clearProblems();
  }

  function removeRow(row: RowRef) {
    if (!draft) return;
    setDraft(withoutRow(draft, row));
    if (selectedRef) pick(refAfterRemoval(selectedRef, row));
    const left = problemsAfterRemoval(problems, row);
    if (problems.length > 0 && left.length === 0) clearProblems();
    else setProblems(left);
  }

  function approve() {
    if (!actionable || editing || !task || claimedAs === null) return;
    const { id, generation } = task;
    const reviewer = claimedAs;
    run("approve", async () => {
      const out = await approveAction(id, generation, reviewer);
      if (!out.ok) {
        setNotice({ tone: "failure", failure: out.failure, during: "approve" });
        return;
      }
      showTask(out.data, null);
      setNotice({ tone: "ok", text: "Approved." });
    });
  }

  function reject() {
    if (!actionable || editing || !task || claimedAs === null) return;
    const text = reason.trim();
    if (text === "") {
      setReasonError("Give a reason for the rejection.");
      reasonInput.current?.focus();
      return;
    }
    setReasonError(null);
    const { id, generation } = task;
    const reviewer = claimedAs;
    run("reject", async () => {
      const out = await rejectAction(id, generation, reviewer, text);
      if (!out.ok) {
        if (out.failure.kind === "invalid") {
          setReasonError(out.failure.problems.map((p) => p.message).join("; "));
        }
        setNotice({ tone: "failure", failure: out.failure, during: "reject" });
        return;
      }
      showTask(out.data, null);
      setNotice({ tone: "ok", text: "Rejected." });
    });
  }

  // Single-key shortcuts; never while typing in a field, with a modifier, or mid-request.
  const onKey = useEffectEvent((event: KeyboardEvent) => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    if (
      target instanceof HTMLElement &&
      target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])")
    ) {
      return;
    }
    // A modal dialog (the palette, the ? help) has the keys while it is open.
    if (isPending || document.querySelector("dialog[open]")) return;
    switch (event.key) {
      case "n":
        if (canNext) {
          event.preventDefault();
          next();
        }
        break;
      case "e":
        if (actionable && !editing) {
          event.preventDefault();
          startEditing();
        }
        break;
      case "a":
        if (actionable && !editing) {
          event.preventDefault();
          approve();
        }
        break;
      case "r":
        if (actionable && !editing) {
          event.preventDefault();
          reasonInput.current?.focus();
        }
        break;
    }
  });
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  // Problems with no input on screen (a whole line, the list, or the request) go in the notice.
  const shownPaths = inputPaths(draft);
  const loose = problems.filter((p) => p.path === null || !shownPaths.has(p.path) || !editing);

  return (
    <div className="flex flex-col gap-6">
      <section
        aria-label="Reviewer"
        className="flex flex-col gap-3 rounded-panel border border-border bg-surface px-4 py-3"
      >
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (canNext) next();
          }}
        >
          {signedIn ? null : (
            <span className="flex flex-col gap-1">
              <label htmlFor="reviewer" className="font-medium">
                Your name
              </label>
              <input
                id="reviewer"
                ref={nameInput}
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={actionable || isPending}
                required
                maxLength={REVIEWER_MAX_LENGTH}
                pattern={REVIEWER_PATTERN}
                autoComplete="username"
                aria-invalid={nameError !== null || undefined}
                aria-describedby={nameError ? "reviewer-hint reviewer-error" : "reviewer-hint"}
                className={`${panelInputClass} font-mono`}
              />
            </span>
          )}
          <button
            type="submit"
            disabled={!canNext}
            aria-keyshortcuts="n"
            className={primaryButtonClass}
          >
            Next task <Kbd>n</Kbd>
          </button>
          <p id="reviewer-hint" className="basis-full text-small text-muted">
            {signedIn
              ? "You are signed in: your account is recorded with each edit and decision. "
              : "Without an account (local development only), this name is recorded with each edit and decision; this browser remembers it. "}
            {actionable ? "Decide the current task to take another." : null}
          </p>
          {nameError ? (
            <p id="reviewer-error" className="basis-full text-small text-danger">
              <span aria-hidden="true">✗ </span>
              {nameError}
            </p>
          ) : null}
        </form>
        <dl
          aria-label="Keyboard shortcuts"
          className="flex flex-wrap gap-x-4 gap-y-1 text-small text-muted"
        >
          {(
            [
              ["n", "next task"],
              ["e", "edit fields"],
              ["Enter", "save edits (while editing)"],
              ["a", "approve"],
              ["r", "reject: type a reason"],
            ] as const
          ).map(([key, what]) => (
            <div key={key} className="flex items-baseline gap-1">
              <dt>
                <Kbd>{key}</Kbd>
              </dt>
              <dd>{what}</dd>
            </div>
          ))}
          <div className="flex items-baseline gap-1">
            <dt className="sr-only">Note</dt>
            <dd>Single keys work when no text field has focus.</dd>
          </div>
        </dl>
      </section>

      {/* One live region, always present, so every progress and success message is announced. */}
      <p role="status" className={pending || notice?.tone !== "ok" ? "text-muted" : "text-ok"}>
        {pending ? (
          PENDING_TEXT[pending]
        ) : notice?.tone === "ok" ? (
          <>
            <span aria-hidden="true">✓ </span>
            {notice.text}
          </>
        ) : (
          ""
        )}
      </p>

      {notice?.tone === "failure" ? (
        <NoticeView
          notice={notice}
          loose={loose}
          canNext={canNext}
          hasTask={task !== null}
          onNext={next}
          onReload={reload}
          busy={isPending}
        />
      ) : null}

      {detail && receipt ? (
        <TaskView
          detail={detail}
          receipt={receipt}
          headingRef={taskHeading}
          actionable={actionable}
          busy={isPending}
          draft={draft}
          onDraft={setDraft}
          onRemove={removeRow}
          selectedRef={selectedRef}
          onPick={pick}
          problems={problems}
          firstField={firstField}
          editButton={editButton}
          editForm={editForm}
          onEdit={startEditing}
          onSave={save}
          onDiscard={discard}
          onApprove={approve}
          reason={reason}
          onReason={setReason}
          reasonError={reasonError}
          reasonInput={reasonInput}
          onReject={reject}
        />
      ) : queueEmpty ? (
        <section aria-labelledby="empty-heading" className="flex flex-col gap-2">
          <h2 id="empty-heading" className="text-heading font-semibold">
            No documents need review
          </h2>
          <p className="text-muted">
            Validation sends a receipt here when a rule fails or a value isn’t found in the parsed
            text. Check again later with Next task.
          </p>
        </section>
      ) : notice === null && !isPending ? (
        <p className="text-muted">
          {signedIn ? "Press" : "Give your name and press"} Next task to claim the oldest receipt
          waiting for review.
        </p>
      ) : null}
    </div>
  );
}

function NoticeView({
  notice,
  loose,
  canNext,
  hasTask,
  onNext,
  onReload,
  busy,
}: {
  notice: Extract<Notice, { tone: "failure" }>;
  loose: FieldProblem[];
  canNext: boolean;
  hasTask: boolean;
  onNext: () => void;
  onReload: () => void;
  busy: boolean;
}) {
  const { failure, during } = notice;
  let title: string;
  let body: string = failure.message;
  let hint: string | null = null;
  switch (failure.kind) {
    case "unreachable":
    case "unavailable":
      title = "Can’t reach the Intake API";
      hint =
        during === "next"
          ? "Start it with uv run intake-api in apps/api, then press Next task again."
          : "Nothing was changed. Your edits on this screen are kept; try again once the API is back.";
      break;
    case "signed_out":
      title = "Your session ended";
      hint = "Nothing was changed. Sign in again, then take the next task.";
      break;
    case "timeout":
      title = "The Intake API didn’t answer in time";
      hint =
        during === "next" || during === "reload"
          ? "Try again."
          : "The change may or may not have been saved. Reload the task to see its current state.";
      break;
    case "conflict":
      title = "This task can’t be changed";
      body = conflictText(failure.message);
      hint = "Nothing was saved. Take the next task.";
      break;
    case "not_found":
      title = "This review task no longer exists";
      hint = "Take the next task.";
      break;
    case "invalid":
      title = "The change was refused";
      hint = loose.length > 0 ? null : "The fields with a problem are marked below.";
      break;
    case "failed":
      title = "The Intake API answered with an error";
      hint = "Nothing was changed. The web server log has the details.";
      break;
  }
  const showReload =
    hasTask && (failure.kind === "timeout" || failure.kind === "conflict") && during !== "next";
  const showNext = canNext && failure.kind !== "invalid" && failure.kind !== "signed_out";
  const showSignIn = failure.kind === "signed_out";
  return (
    <section
      role="alert"
      aria-labelledby="notice-heading"
      className="flex flex-col gap-2 rounded-panel border border-danger bg-surface px-4 py-3"
    >
      <h2 id="notice-heading" className="font-semibold text-danger">
        <span aria-hidden="true">✗ </span>
        {title}
      </h2>
      <p>{body}</p>
      {loose.length > 0 ? (
        <ul className="list-disc pl-6">
          {loose.map((p, i) => (
            <li key={i}>
              {p.path ? pathLabel(p.path) : null}
              {p.path ? ": " : null}
              {p.message}
            </li>
          ))}
        </ul>
      ) : null}
      {hint ? <p className="text-muted">{hint}</p> : null}
      {showSignIn ? (
        <div className="flex flex-wrap gap-3">
          <SignInAgain className={buttonClass} />
        </div>
      ) : null}
      {showReload || showNext ? (
        <div className="flex flex-wrap gap-3">
          {showNext ? (
            <button
              type="button"
              onClick={onNext}
              disabled={busy}
              aria-keyshortcuts="n"
              className={buttonClass}
            >
              Next task <Kbd>n</Kbd>
            </button>
          ) : null}
          {showReload ? (
            <button type="button" onClick={onReload} disabled={busy} className={buttonClass}>
              Reload task
            </button>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

function TaskView({
  detail,
  receipt,
  headingRef,
  actionable,
  busy,
  draft,
  onDraft,
  onRemove,
  selectedRef,
  onPick,
  problems,
  firstField,
  editButton,
  editForm,
  onEdit,
  onSave,
  onDiscard,
  onApprove,
  reason,
  onReason,
  reasonError,
  reasonInput,
  onReject,
}: {
  detail: TaskDetail;
  receipt: Receipt;
  headingRef: Ref<HTMLHeadingElement>;
  actionable: boolean;
  busy: boolean;
  draft: Draft | null;
  onDraft: (draft: Draft) => void;
  onRemove: (row: RowRef) => void;
  selectedRef: FieldRef | null;
  onPick: (ref: FieldRef | null) => void;
  problems: FieldProblem[];
  firstField: Ref<HTMLInputElement>;
  editButton: Ref<HTMLButtonElement>;
  editForm: Ref<HTMLFormElement>;
  onEdit: () => void;
  onSave: () => void;
  onDiscard: () => void;
  onApprove: () => void;
  reason: string;
  onReason: (reason: string) => void;
  reasonError: string | null;
  reasonInput: Ref<HTMLInputElement>;
  onReject: () => void;
}) {
  const { task, result, edits, stale } = detail;
  const validation = result.validation;
  const rules = validation?.verdict.rules ?? [];
  const failed = rules.filter((r) => r.status === "fail");
  const toCheck = Object.entries(validation?.verdict.fields ?? {})
    .filter(([, state]) => state === "untrusted")
    .map(([path]) => path);
  const edited = useMemo(() => editedPaths(edits), [edits]);
  const extracted = result.extraction?.output.line_items;
  const linesMatchExtraction =
    Array.isArray(extracted) && extracted.length === receipt.line_items.length;
  const editing = draft !== null;
  const selection =
    selectedRef === null
      ? null
      : {
          path: refEditPath(selectedRef),
          label: selectedRef.label,
          value: refValue(selectedRef, receipt, draft),
          // Follow-up 460: validate trusted this value only with OCR tolerance.
          ocrTolerant: matchedWithOcrTolerance(
            rules,
            refVerdictPath(selectedRef),
            refValue(selectedRef, receipt, draft),
            result.extraction ? refValue(selectedRef, toReceipt(result.extraction.output), null) : null,
          ),
        };

  /** The focus, which the pressed button held, goes to the row that took the removed one's
   * place (`focusAfterRemoval`). */
  function remove(row: RowRef) {
    if (!draft) return;
    flushSync(() => onRemove(row));
    document.getElementById(focusAfterRemoval(withoutRow(draft, row), row))?.focus();
  }

  return (
    <article aria-labelledby="task-heading" className="flex flex-col gap-8">
      <header className="flex flex-col gap-1">
        <h2
          id="task-heading"
          ref={headingRef}
          tabIndex={-1}
          className="flex flex-wrap items-baseline gap-3 text-title font-semibold tracking-tight"
        >
          <span className="break-all">{result.filename}</span>
          <span className="text-body font-normal">
            <StatusMark mark={taskStatusMark(task.status)} />
          </span>
        </h2>
        <p className="font-mono text-small text-muted">{task.document_id}</p>
        <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
          <dt className="text-muted">Generation</dt>
          <dd className="tabular-nums">{task.generation}</dd>
          <dt className="text-muted">Claimed</dt>
          <dd>
            {task.claimed_by && task.claimed_at ? (
              <>
                by <span className="font-mono">{task.claimed_by}</span>,{" "}
                <Timestamp iso={task.claimed_at} />. A claim lapses after 15 minutes; another
                reviewer can then take the task.
              </>
            ) : (
              <span className="text-muted">not claimed</span>
            )}
          </dd>
          <dt className="text-muted">In the queue since</dt>
          <dd>
            <Timestamp iso={task.created_at} />
          </dd>
        </dl>
        <p>
          <Link href={`/documents/${task.document_id}`}>Open the document’s result page</Link>
        </p>
      </header>

      {/* D16's split view (U4): the page image beside the form, the form on the right. */}
      <div className="grid gap-8 lg:grid-cols-2 lg:items-start">
        <div className="min-w-0 lg:sticky lg:top-4">
          <PageViewer
            key={`${task.document_id}:${task.generation}`}
            documentId={task.document_id}
            generation={task.generation}
            filename={result.filename}
            selection={selection}
            onClearSelection={() => onPick(null)}
          />
        </div>
        <div className="flex min-w-0 flex-col gap-8">
          {stale ? (
            <p role="alert" className="text-warn">
              <span aria-hidden="true">! </span>
              The document was reprocessed after this task was created (now generation{" "}
              {result.generation}, at “{POSITION_LABEL[result.position] ?? result.position}”). This task
              can no longer be decided.
            </p>
          ) : null}

          {task.status !== "open" ? (
            <section aria-labelledby="outcome-heading" className="flex flex-col gap-1">
              <h3 id="outcome-heading" className="text-heading font-semibold">
                <StatusMark mark={taskStatusMark(task.status)} />
              </h3>
              <p>
                {task.status === "superseded"
                  ? "Closed by a reprocess of the document, not decided by a person"
                  : taskStatusMark(task.status).label}
                {task.decided_by ? (
                  <>
                    {" "}
                    by <span className="font-mono">{task.decided_by}</span>
                  </>
                ) : null}
                {task.decided_at ? (
                  <>
                    , <Timestamp iso={task.decided_at} />
                  </>
                ) : null}
                . The document is now at “{POSITION_LABEL[result.position] ?? result.position}”.
              </p>
              {task.reason ? (
                <p>
                  Reason: <span className="whitespace-pre-wrap">{task.reason}</span>
                </p>
              ) : null}
            </section>
          ) : null}

          <section aria-labelledby="why-heading" className="flex flex-col gap-2">
            <h3 id="why-heading" className="text-heading font-semibold">
              Why it needs review
            </h3>
            {validation === null ? (
              <p className="text-muted">The document has no validation result to explain it.</p>
            ) : (
              <>
                <p className="text-muted">
                  Decision <StatusMark mark={DECISION_MARK[validation.decision]} /> by rules{" "}
                  <code>{validation.rules_version}</code>, <Timestamp iso={validation.created_at} />.
                </p>
                {failed.length > 0 ? (
                  <ul className="flex flex-col gap-2">
                    {failed.map((rule, i) => (
                      <li key={i} className="flex flex-col">
                        <span className="flex flex-wrap items-baseline gap-2">
                          <StatusMark mark={RULE_MARK.fail} />
                          <code>{rule.rule}</code>
                          {rule.fields.length > 0 ? (
                            <span className="font-mono text-small text-muted break-all">
                              {rule.fields.join(", ")}
                            </span>
                          ) : null}
                        </span>
                        <span className="text-muted">
                          <RuleDetail rule={rule} output={result.extraction?.output} />
                        </span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p>No rule failed.</p>
                )}
                {toCheck.length > 0 ? (
                  <p>
                    Values to check against the document (not found in the parsed text, or covered by a
                    failed rule): <span className="font-mono break-all">{toCheck.join(", ")}</span>
                  </p>
                ) : null}
                <details className="rounded-panel border border-border bg-surface">
                  <summary className="cursor-pointer px-3 py-2">
                    All rule results: {rules.length} run, {failed.length} failed
                  </summary>
                  <div className="relative overflow-x-auto">
                    <table className="w-full border-collapse text-left">
                      <caption className="sr-only">All rule results</caption>
                      <thead className="text-muted">
                        <tr className="border-y border-border">
                          <th scope="col" className="px-3 py-2 font-medium">
                            Rule
                          </th>
                          <th scope="col" className="px-3 py-2 font-medium">
                            Result
                          </th>
                          <th scope="col" className="px-3 py-2 font-medium">
                            Fields
                          </th>
                          <th scope="col" className="px-3 py-2 font-medium">
                            Detail
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {rules.map((rule, i) => (
                          <tr key={i} className="border-b border-border last:border-b-0">
                            <th scope="row" className="px-3 py-2 font-mono font-normal">
                              {rule.rule}
                            </th>
                            <td className="px-3 py-2">
                              <StatusMark mark={RULE_MARK[rule.status]} />
                            </td>
                            <td className="px-3 py-2 font-mono break-all">{rule.fields.join(", ")}</td>
                            <td className="px-3 py-2 text-muted">
                              <RuleDetail rule={rule} output={result.extraction?.output} />
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </details>
              </>
            )}
          </section>

          <section aria-labelledby="receipt-heading" className="flex flex-col gap-3">
            <div className="flex flex-wrap items-baseline justify-between gap-3">
              <h3 id="receipt-heading" className="text-heading font-semibold">
                {task.corrected ? "Receipt, as corrected in review" : "Receipt, as extracted"}
              </h3>
              {!editing ? (
                <button
                  ref={editButton}
                  type="button"
                  onClick={onEdit}
                  disabled={!actionable || busy}
                  aria-keyshortcuts="e"
                  className={buttonClass}
                >
                  Edit fields <Kbd>e</Kbd>
                </button>
              ) : null}
            </div>
            <p className="text-small text-muted">
              Validation marks refer to the model’s extraction. Edited values are the reviewer’s; the
              model’s output stays unchanged on the document’s result page.
            </p>
            <form
              ref={editForm}
              className="flex flex-col gap-4"
              onSubmit={(e) => {
                e.preventDefault();
                onSave();
              }}
            >
              {pageImagesUnread(rules) !== null ? (
                <p className="text-warn">
                  <span aria-hidden="true">! </span>
                  The model may have read only the parsed text, so “Trusted” below says only that a
                  value is in that text. Compare every value with the original document.
                </p>
              ) : null}
              <ReceiptPanel
                receipt={receipt}
                validation={validation}
                editedPaths={edited}
                linesMatchExtraction={linesMatchExtraction}
                draft={draft}
                onDraft={onDraft}
                onRemove={remove}
                problems={problems}
                firstInput={firstField}
                disabled={busy}
                selected={selectedRef}
                onSelect={onPick}
              />
              {editing ? (
                <div className="flex flex-wrap items-center gap-3">
                  <button type="submit" disabled={busy} className={primaryButtonClass}>
                    Save edits <Kbd>Enter</Kbd>
                  </button>
                  <button type="button" onClick={onDiscard} disabled={busy} className={buttonClass}>
                    Discard edits
                  </button>
                  <span className="text-small text-muted">
                    An empty field means the receipt doesn’t print it. Values are kept exactly as typed.
                  </span>
                </div>
              ) : null}
            </form>
          </section>

          {edits.length > 0 ? (
            <section aria-labelledby="history-heading" className="flex flex-col gap-2">
              <h3 id="history-heading" className="text-heading font-semibold">
                Changes in this review
              </h3>
              <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
                <table className="w-full border-collapse text-left align-top">
                  <caption className="sr-only">Field changes, oldest first</caption>
                  <thead className="text-muted">
                    <tr className="border-b border-border">
                      <th scope="col" className="px-3 py-2 font-medium">
                        Field
                      </th>
                      <th scope="col" className="px-3 py-2 font-medium">
                        Was
                      </th>
                      <th scope="col" className="px-3 py-2 font-medium">
                        Now
                      </th>
                      <th scope="col" className="px-3 py-2 font-medium">
                        By
                      </th>
                      <th scope="col" className="px-3 py-2 font-medium">
                        When
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {edits.map((edit, i) => (
                      <tr key={i} className="border-b border-border align-top last:border-b-0">
                        <th scope="row" className="px-3 py-2 font-normal">
                          {pathLabel(edit.field_path)}
                        </th>
                        {[edit.old_value, edit.new_value].map((value, j) => (
                          <td key={j} className="px-3 py-2">
                            {changedValue(edit.field_path, value)?.map((line, k) => (
                              <span
                                key={k}
                                className="block max-w-md pl-4 -indent-4 font-mono break-words whitespace-pre-wrap"
                              >
                                {line}
                              </span>
                            )) ?? <span className="text-muted italic">not printed</span>}
                          </td>
                        ))}
                        <td className="px-3 py-2 font-mono break-words">{edit.editor}</td>
                        <td className="px-3 py-2 text-muted">
                          <Timestamp iso={edit.created_at} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          ) : null}

          {task.status === "open" ? (
            <section aria-labelledby="decide-heading" className="flex flex-col gap-3">
              <h3 id="decide-heading" className="text-heading font-semibold">
                Decide
              </h3>
              {editing ? (
                <p className="text-muted">Save or discard your edits before deciding.</p>
              ) : null}
              <div>
                <button
                  type="button"
                  onClick={onApprove}
                  disabled={!actionable || editing || busy}
                  aria-keyshortcuts="a"
                  className={primaryButtonClass}
                >
                  Approve <Kbd>a</Kbd>
                </button>
                <p className="pt-1 text-small text-muted">
                  Accepts the receipt as shown
                  {task.corrected ? ", with the reviewer’s corrections" : ""}: the document moves to
                  “Accepted”.
                </p>
              </div>
              <form
                className="flex flex-wrap items-end gap-3"
                onSubmit={(e) => {
                  e.preventDefault();
                  onReject();
                }}
              >
                <span className="flex min-w-0 flex-1 flex-col gap-1">
                  <label htmlFor="reject-reason" className="font-medium">
                    Reason for rejecting <span className="text-muted">(required)</span>{" "}
                    <Kbd>r</Kbd>
                  </label>
                  <input
                    id="reject-reason"
                    ref={reasonInput}
                    value={reason}
                    onChange={(e) => onReason(e.target.value)}
                    disabled={!actionable || editing || busy}
                    maxLength={500}
                    aria-required="true"
                    aria-keyshortcuts="r"
                    aria-invalid={reasonError !== null || undefined}
                    aria-describedby={reasonError ? "reject-reason-error" : undefined}
                    className={`w-full ${panelInputClass}`}
                  />
                  {reasonError ? (
                    <span id="reject-reason-error" className="text-small text-danger">
                      <span aria-hidden="true">✗ </span>
                      {reasonError}
                    </span>
                  ) : null}
                </span>
                <button
                  type="submit"
                  disabled={!actionable || editing || busy}
                  className={buttonClass}
                >
                  Reject
                </button>
              </form>
            </section>
          ) : null}
        </div>
      </div>
    </article>
  );
}
