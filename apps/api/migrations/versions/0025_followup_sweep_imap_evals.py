"""Follow-up sweep: IMAP per-mailbox write limits and copy check, eval result withdrawal, the
model's context window in extraction runs, and two backlog ages for the maintenance alert.

- `rate_limits.scope` (follow-up 200) also admits `imap:<mailbox name>` (migration 0023's
  mailbox slug): the IMAP poller charges each message's writes to its mailbox's counter as well
  as the tenant's (`intake_api.imap.MailboxPoller._store`, `ratelimit.check_write`), so one busy
  mailbox can't use the tenant's whole write budget. A downgrade deletes those counter rows
  (counters only, rolled over every window) before the narrower CHECK comes back.
- `eval_results.withdrawn_at` and `withdrawn_reason` (follow-up 204): a published result later
  found wrong is withdrawn, never deleted or changed. `importer` (the publish CLI) may UPDATE
  those two columns only (`python -m intake_evals unpublish RUN_ID --reason`); a trigger refuses
  any update of a row already withdrawn, so a withdrawal and its reason are final. The reason is
  bounded plain text (1 to 500 characters, no control, zero-width or bidi-control characters,
  no leading or trailing space). `GET /runs/evals` hides withdrawn rows unless asked for them.
  A downgrade is refused while any row is withdrawn: dropping the columns would put a withdrawn
  result back on the page as if it stood.
- `imap_messages.header_hash` (follow-up 212): SHA-256 of the message's Date and From headers
  from the header-only fetch (`intake_api.imap.header_hash`), never the headers themselves. A
  message whose key and size match a recorded one is skipped as a copy only if the hashes also
  match (or the recorded row, from before this migration, has none). The message key and the
  documents' idempotency keys are unchanged (ADR 0022).
- `extraction_runs.context_tokens` (follow-up 249): the context window sent with the call
  (Ollama's `num_ctx`); NULL where none is sent (Gemini, the rules baseline).
- `intake_imap_due_age()` and `intake_sheets_pending_age()` (follow-ups 197 and 173): for the
  maintenance worker's queue-age alert (`intake_api.maintenance.queue_age`), across tenants by
  design, returning a count and the oldest age only: no tenant, mailbox, target or document.
  Only `maintenance` may call them; a policy lets their owner (`migrator`) read
  `imap_mailboxes` (`sheet_exports` has one already, migration 0021).
- `maintenance` may INSERT into `stage_runs` (follow-up 140, fixer review of 2026-12-27): when
  the sweeper or the stalled-job handler ends a stage dead whose last attempt ended `succeeded`,
  `duplicate` or `superseded` (a stale run), that run stays as it was and a separate `dead`
  marker run (`SweptDead`) is inserted after it (`intake_api.maintenance._close_run_dead`), so
  the history `GET /runs/summary` aggregates is never rewritten. The tenant policy applies, as
  to every role. A downgrade revokes the right and keeps the marker rows (valid rows).

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
MAILBOX = "[a-z0-9][a-z0-9-]{0,62}"  # migration 0023, intake_api.imap.MAILBOX_NAME
SCOPE_0015 = rf"^(tenant|dev|key:[a-z2-7]{{8}}|user:{UUID})$"
SCOPE = rf"^(tenant|dev|key:[a-z2-7]{{8}}|user:{UUID}|imap:{MAILBOX})$"

# intake_evals.publish.WITHDRAWN_REASON_MAX and its character check.
REASON_MAX = 500
# Control characters, zero-width characters, line and paragraph separators, bidi controls and
# the BOM (Postgres ARE escapes).
REASON_REFUSED = r"[[:cntrl:]\u200B-\u200F\u2028\u2029\u202A-\u202E\u2060-\u2069\uFEFF]"

WITHDRAWAL_FUNCTION = """
CREATE FUNCTION eval_results_withdrawal_is_final()
  RETURNS trigger
  LANGUAGE plpgsql
  SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
  IF OLD.withdrawn_at IS NOT NULL THEN
    RAISE EXCEPTION 'eval result % is withdrawn; a withdrawal is final', OLD.run_id
      USING ERRCODE = '55000';
  END IF;
  RETURN NEW;
END
$$
"""

IMAP_AGE_SIGNATURE = "intake_imap_due_age()"
IMAP_AGE_FUNCTION = """
CREATE FUNCTION intake_imap_due_age()
  RETURNS TABLE (due bigint, oldest interval)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT pg_catalog.count(*), pg_catalog.max(pg_catalog.now() - m.next_poll_at)
  FROM public.imap_mailboxes m
  WHERE m.status = 'active' AND m.next_poll_at <= pg_catalog.now()
$$
"""

SHEETS_AGE_SIGNATURE = "intake_sheets_pending_age()"
SHEETS_AGE_FUNCTION = """
CREATE FUNCTION intake_sheets_pending_age()
  RETURNS TABLE (pending bigint, oldest interval)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT pg_catalog.count(*), pg_catalog.max(pg_catalog.now() - e.created_at)
  FROM public.sheet_exports e
  WHERE e.status = 'pending'
$$
"""


def upgrade() -> None:
    # 200: the IMAP mailbox's own write counter.
    op.execute("ALTER TABLE rate_limits DROP CONSTRAINT rate_limits_scope_check")
    op.execute(
        f"ALTER TABLE rate_limits ADD CONSTRAINT rate_limits_scope_check CHECK (scope ~ '{SCOPE}')"
    )

    # 204: withdrawal of a published eval result.
    op.execute(f"""
        ALTER TABLE eval_results
          ADD COLUMN withdrawn_at timestamptz,
          ADD COLUMN withdrawn_reason text,
          ADD CONSTRAINT eval_results_withdrawn_together
            CHECK ((withdrawn_at IS NULL) = (withdrawn_reason IS NULL)),
          ADD CONSTRAINT eval_results_withdrawn_after_publish
            CHECK (withdrawn_at >= published_at),
          ADD CONSTRAINT eval_results_withdrawn_reason_check
            CHECK (char_length(withdrawn_reason) BETWEEN 1 AND {REASON_MAX}
              AND withdrawn_reason = btrim(withdrawn_reason)
              AND withdrawn_reason !~ '{REASON_REFUSED}')
    """)
    op.execute(WITHDRAWAL_FUNCTION)
    op.execute("REVOKE EXECUTE ON FUNCTION eval_results_withdrawal_is_final() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER eval_results_withdrawal_is_final BEFORE UPDATE ON eval_results
          FOR EACH ROW EXECUTE FUNCTION eval_results_withdrawal_is_final()
    """)
    op.execute("GRANT UPDATE (withdrawn_at, withdrawn_reason) ON eval_results TO importer")

    # 212: the Date and From hash beside the message key.
    op.execute(
        "ALTER TABLE imap_messages ADD COLUMN header_hash bytea"
        " CHECK (octet_length(header_hash) = 32)"
    )

    # 249: the context window sent with a model call.
    op.execute(
        "ALTER TABLE extraction_runs ADD COLUMN context_tokens integer CHECK (context_tokens > 0)"
    )

    # 197 and 173: backlog ages for the maintenance alert.
    op.execute(
        "CREATE POLICY owner_reads_due_age ON imap_mailboxes FOR SELECT TO migrator USING (true)"
    )
    op.execute(IMAP_AGE_FUNCTION)
    op.execute(SHEETS_AGE_FUNCTION)
    for signature in (IMAP_AGE_SIGNATURE, SHEETS_AGE_SIGNATURE):
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO maintenance")

    # 140: the sweeper's marker run after a stale last attempt.
    op.execute("GRANT INSERT ON stage_runs TO maintenance")


def downgrade() -> None:
    # A withdrawn result must not come back on the page as if it stood. Checked before anything
    # is dropped, so a refused downgrade changes nothing even outside one transaction.
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM eval_results WHERE withdrawn_at IS NOT NULL) THEN
            RAISE EXCEPTION 'eval_results has withdrawn rows: a downgrade would show them as'
              ' published again; refused' USING ERRCODE = '55000';
          END IF;
        END
        $$
    """)

    op.execute("REVOKE INSERT ON stage_runs FROM maintenance")

    op.execute(f"DROP FUNCTION {SHEETS_AGE_SIGNATURE}")
    op.execute(f"DROP FUNCTION {IMAP_AGE_SIGNATURE}")
    op.execute("DROP POLICY owner_reads_due_age ON imap_mailboxes")

    op.execute("ALTER TABLE extraction_runs DROP COLUMN context_tokens")
    op.execute("ALTER TABLE imap_messages DROP COLUMN header_hash")

    op.execute("REVOKE UPDATE (withdrawn_at, withdrawn_reason) ON eval_results FROM importer")
    op.execute("DROP TRIGGER eval_results_withdrawal_is_final ON eval_results")
    op.execute("DROP FUNCTION eval_results_withdrawal_is_final()")
    op.execute("""
        ALTER TABLE eval_results
          DROP CONSTRAINT eval_results_withdrawn_reason_check,
          DROP CONSTRAINT eval_results_withdrawn_after_publish,
          DROP CONSTRAINT eval_results_withdrawn_together,
          DROP COLUMN withdrawn_reason,
          DROP COLUMN withdrawn_at
    """)

    # The mailbox counters go (rolled over every window anyway): the narrower CHECK refuses them.
    op.execute("ALTER TABLE rate_limits NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM rate_limits WHERE scope LIKE 'imap:%'")
    op.execute("ALTER TABLE rate_limits FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE rate_limits DROP CONSTRAINT rate_limits_scope_check")
    op.execute(
        "ALTER TABLE rate_limits ADD CONSTRAINT rate_limits_scope_check"
        f" CHECK (scope ~ '{SCOPE_0015}')"
    )
