"""IMAP mailbox intake (S6.3, ADR 0022 amendment; follow-up 99): the cursor of each configured
mailbox and the messages its poller took or refused.

- `imap_mailboxes`: one row per mailbox the poller's config names (`intake_api.imap`; the
  config file, the server, the account and its password live in the poller's credentials
  folder, never here). It holds the cursor, `uidvalidity` and `last_uid` (RFC 3501: a UID is
  meaningful only with its folder's UIDVALIDITY; a change resets the cursor), `source_hash`
  (SHA-256 of the server, port, account and folder the cursor belongs to: a config pointing the
  same name elsewhere resets it too), and the poll schedule and outcome as `drive_connections`
  has them: `next_poll_at`, `poll_lease` (a crashed pass's claim lapses when `next_poll_at`
  passes), `consecutive_failures`, `last_error_class`, `status` (`active`, or `failed`: the
  dead letter, re-armed by `python -m intake_api.imap retry`). No address, no subject, no
  account name: a mailbox is its config's slug.
- `imap_messages`: one row per message a pass decided on, keyed by (mailbox, UIDVALIDITY, UID):
  `taken` (at least one document created), `replayed` (every attachment already a document) or
  `refused` with a reason (`intake_api.imap.RefusedReason`). The message is identified by
  `message_key`, the same `m-<sha256 of the Message-ID>` or `r-<sha256 of the message>` that
  its documents' idempotency keys carry (ADR 0022), and its size; after a UIDVALIDITY reset a
  message with a known key and size is skipped without fetching it again, so a refused message
  is recorded once. Nothing from the message itself is kept.

Both tables are tenant-owned: RLS forced, the tenant policy, `api_not_public_samples` (migration
0009) and a CHECK refusing the public-samples tenant; messages link to their mailbox by a
composite tenant key (migration 0011's rule). Only `api` has rights (the poller is the API
service's process, as the Drive poller is): no DELETE on either, and no definer function: the
poller knows its mailboxes' tenants from its config, so it never lists across tenants.

Revision ID: 0023
Revises: 0022
"""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
NAME = "^[a-z0-9][a-z0-9-]{0,62}$"  # intake_api.imap.MAILBOX_NAME
MESSAGE_KEY = "^[mr]-[0-9a-f]{64}$"  # intake_api.imap.message_key
OUTCOMES = ("taken", "replayed", "refused")
REASONS = (  # intake_api.imap.RefusedReason
    "too_large",
    "header_too_large",
    "unparseable",
    "over_limit",
    "no_attachments",
    "no_accepted_attachment",
    "key_clash",
    "sender_not_allowed",
)
UINT32 = "4294967295"  # RFC 3501: UIDs and UIDVALIDITY are 32-bit unsigned
TABLES = ["imap_mailboxes", "imap_messages"]
MAILBOX_UPDATE = (
    "source_hash, uidvalidity, last_uid, status, next_poll_at, poll_lease, consecutive_failures,"
    " last_error_class, cursor_resets, messages_taken, messages_refused, documents_created,"
    " updated_at, last_polled_at, last_success_at"
)
GRANTS = [
    "GRANT SELECT, INSERT ON imap_mailboxes TO api",
    f"GRANT UPDATE ({MAILBOX_UPDATE}) ON imap_mailboxes TO api",
    "GRANT SELECT, INSERT ON imap_messages TO api",
]


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE imap_mailboxes (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          name text NOT NULL CHECK (name ~ '{NAME}'),
          source_hash bytea CHECK (octet_length(source_hash) = 32),
          uidvalidity bigint CHECK (uidvalidity BETWEEN 1 AND {UINT32}),
          last_uid bigint NOT NULL DEFAULT 0 CHECK (last_uid BETWEEN 0 AND {UINT32}),
          status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'failed')),
          next_poll_at timestamptz NOT NULL DEFAULT now(),
          poll_lease uuid,
          consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          cursor_resets integer NOT NULL DEFAULT 0 CHECK (cursor_resets >= 0),
          messages_taken integer NOT NULL DEFAULT 0 CHECK (messages_taken >= 0),
          messages_refused integer NOT NULL DEFAULT 0 CHECK (messages_refused >= 0),
          documents_created integer NOT NULL DEFAULT 0 CHECK (documents_created >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_polled_at timestamptz,
          last_success_at timestamptz,
          CONSTRAINT imap_mailboxes_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          UNIQUE (tenant_id, name),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(f"""
        CREATE TABLE imap_messages (
          tenant_id uuid NOT NULL,
          mailbox_id uuid NOT NULL,
          uidvalidity bigint NOT NULL CHECK (uidvalidity BETWEEN 1 AND {UINT32}),
          uid bigint NOT NULL CHECK (uid BETWEEN 1 AND {UINT32}),
          message_key text CHECK (message_key ~ '{MESSAGE_KEY}'),
          size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
          outcome text NOT NULL CHECK (outcome IN ({_in(OUTCOMES)})),
          reason text CHECK (reason IN ({_in(REASONS)})),
          documents_created integer NOT NULL DEFAULT 0 CHECK (documents_created >= 0),
          parts_skipped integer NOT NULL DEFAULT 0 CHECK (parts_skipped >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT imap_messages_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT imap_messages_refused_has_reason
            CHECK ((outcome = 'refused') = (reason IS NOT NULL)),
          PRIMARY KEY (tenant_id, mailbox_id, uidvalidity, uid),
          CONSTRAINT imap_messages_tenant_id_mailbox_id_fkey
            FOREIGN KEY (tenant_id, mailbox_id) REFERENCES imap_mailboxes (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX imap_messages_key ON imap_messages (tenant_id, mailbox_id, message_key)"
        " WHERE message_key IS NOT NULL"
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_isolation ON {table}
              USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
        """)
        op.execute(f"""
            CREATE POLICY api_not_public_samples ON {table} AS RESTRICTIVE FOR ALL TO api
              USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
              WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
        """)
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE imap_messages")
    op.execute("DROP TABLE imap_mailboxes")
