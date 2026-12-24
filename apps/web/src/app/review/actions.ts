"use server";

/**
 * Server Actions for the review screen. Each is a public POST endpoint, so every argument is
 * checked here before it reaches the API (which checks it again); the API URL stays server-side.
 * There is no authentication until user accounts exist (S5): the reviewer name is self-reported,
 * as the API documents.
 */

import { cookies } from "next/headers";

import { ITEM_FIELDS, type LineItem } from "@/lib/receipt";
import {
  approveTask,
  claimNext,
  editTask,
  getTask,
  rejectTask,
  type FieldEdit,
  type ReviewOutcome,
  type TaskDetail,
} from "@/lib/review";
import { REVIEWER_COOKIE, isReviewerName } from "@/lib/reviewer";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EDIT_PATH = /^[a-z_]+(\/([a-z_]+|[0-9]{1,4}))*$/;
const MAX_EDITS = 50;
const MAX_REASON = 500;
const YEAR_SECONDS = 60 * 60 * 24 * 365;

function refused<T>(path: string | null, message: string): ReviewOutcome<T> {
  return {
    ok: false,
    failure: { kind: "invalid", message: "Nothing was sent.", problems: [{ path, message }] },
  };
}

const REVIEWER_RULE = "Use 1–64 letters, digits, or . _ @ -";

function badTask(taskId: unknown, generation: unknown): boolean {
  return typeof taskId !== "string" || !UUID.test(taskId) || !Number.isSafeInteger(generation);
}

function isText(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isLineItems(value: unknown): value is LineItem[] {
  return (
    Array.isArray(value) &&
    value.every(
      (item) =>
        typeof item === "object" &&
        item !== null &&
        Object.keys(item).every((k) => ITEM_FIELDS.some(([f]) => f === k)) &&
        ITEM_FIELDS.every(([f]) => isText((item as Record<string, unknown>)[f])),
    )
  );
}

function isEdits(value: unknown): value is FieldEdit[] {
  return (
    Array.isArray(value) &&
    value.length >= 1 &&
    value.length <= MAX_EDITS &&
    value.every(
      (e) =>
        typeof e === "object" &&
        e !== null &&
        typeof e.path === "string" &&
        EDIT_PATH.test(e.path) &&
        (isText(e.value) || isLineItems(e.value)),
    )
  );
}

/** Claim the next task for this reviewer, and remember the name for the next visit. */
export async function nextTaskAction(
  reviewer: unknown,
): Promise<ReviewOutcome<{ task: TaskDetail | null }>> {
  if (!isReviewerName(reviewer)) return refused("reviewer", REVIEWER_RULE);
  const store = await cookies();
  if (store.get(REVIEWER_COOKIE)?.value !== reviewer) {
    store.set(REVIEWER_COOKIE, reviewer, {
      httpOnly: true,
      sameSite: "lax",
      path: "/review",
      maxAge: YEAR_SECONDS,
    });
  }
  return claimNext(reviewer);
}

/** Read the task again (after a timeout, to see whether the last change landed). */
export async function reloadTaskAction(taskId: unknown): Promise<ReviewOutcome<TaskDetail>> {
  if (typeof taskId !== "string" || !UUID.test(taskId)) return refused(null, "Not a task ID");
  return getTask(taskId);
}

export async function saveEditsAction(
  taskId: unknown,
  generation: unknown,
  reviewer: unknown,
  edits: unknown,
): Promise<ReviewOutcome<TaskDetail>> {
  if (badTask(taskId, generation)) return refused(null, "Not a task ID and generation");
  if (!isReviewerName(reviewer)) return refused("reviewer", REVIEWER_RULE);
  if (!isEdits(edits)) return refused(null, `Send 1–${MAX_EDITS} field changes`);
  return editTask(taskId as string, generation as number, reviewer, edits);
}

export async function approveAction(
  taskId: unknown,
  generation: unknown,
  reviewer: unknown,
): Promise<ReviewOutcome<TaskDetail>> {
  if (badTask(taskId, generation)) return refused(null, "Not a task ID and generation");
  if (!isReviewerName(reviewer)) return refused("reviewer", REVIEWER_RULE);
  return approveTask(taskId as string, generation as number, reviewer);
}

export async function rejectAction(
  taskId: unknown,
  generation: unknown,
  reviewer: unknown,
  reason: unknown,
): Promise<ReviewOutcome<TaskDetail>> {
  if (badTask(taskId, generation)) return refused(null, "Not a task ID and generation");
  if (!isReviewerName(reviewer)) return refused("reviewer", REVIEWER_RULE);
  const text = typeof reason === "string" ? reason.trim() : "";
  if (text === "") return refused("reason", "Give a reason for the rejection");
  if (text.length > MAX_REASON) {
    return refused("reason", `Keep the reason to ${MAX_REASON} characters or fewer`);
  }
  return rejectTask(taskId as string, generation as number, reviewer, text);
}
