/**
 * The self-reported reviewer name, used without a session (the loopback dev tenant; review.py
 * `Reviewer`). Signed in, the account is the reviewer and no name is sent. Shared by
 * the review page (server), its actions and the browser form, so all three check the same rule.
 */

export const REVIEWER_COOKIE = "intake_reviewer";
export const REVIEWER_MAX_LENGTH = 64;
// The API's pattern: letters, digits and . _ @ -
export const REVIEWER_PATTERN = "[A-Za-z0-9._@\\-]+";

const REVIEWER = new RegExp(`^${REVIEWER_PATTERN}$`);

export function isReviewerName(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.length >= 1 &&
    value.length <= REVIEWER_MAX_LENGTH &&
    REVIEWER.test(value)
  );
}
