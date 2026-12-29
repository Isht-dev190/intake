/**
 * A sweep marker in the stage-run list (follow-up 282): when the sweeper finds a stage waiting
 * with no live job and its last run already finished (succeeded, duplicate or superseded), it
 * inserts a `dead` run with error class `SweptDead`, started and finished by the sweep itself
 * (`maintenance._close_run_dead`, migration 0025), so a manual retry counts attempts from there.
 * It is a mark, not an attempt the stage ran: its attempt number and its near-zero duration are
 * the sweep's. The list says so instead of showing them as an attempt and a timing.
 * No value imports, so `scripts/sweep-marker.test.mjs` loads this file as it is.
 */

/** The error class `maintenance.SweptDead` writes (`SweptDead.__name__`). */
export const SWEPT_DEAD = "SweptDead";

/** Whether a stage run is the sweeper's marker rather than an attempt. */
export function isSweepMarker(run: { outcome: string; error_class: string | null }): boolean {
  return run.outcome === "dead" && run.error_class === SWEPT_DEAD;
}
