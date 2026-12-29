"""Tenants, for the operator: `intake-tenants create --name <label>` and `intake-tenants list`.

A tenant is one row of `tenants` (migration 0001: `id`, a unique `slug`, a `name`); everything
a tenant owns points at it, and RLS (ADR 0017) does the rest. Until now a tenant other than the
two fixed ones was made by hand-written SQL; this CLI makes one, so an API key (`intake-keys`)
and accounts (`intake-users`) can follow.

It connects as `migrator`, the admin path `intake-keys` and `intake-users` use: `tenants` keeps
no tenant policy and no grant to any service role (ADR 0021; `maintenance` may only read it).

- The id is the database's (`gen_random_uuid()`); there is no `--id`, so neither fixed tenant
  (`public-samples`, which only the importer fills, and `local-dev`, which the loopback API acts
  for with no credential) can be created or taken over here, and their slugs are refused too.
- The slug is unique in the schema, and so is the name by its key (migration 0032's index
  `NAME_KEY_INDEX` on `NAME_KEY_SQL`: NFKC, spaces collapsed, then Postgres `lower()`): two
  tenants with one name would be told apart nowhere (the web header shows the name). Here a
  name already used is refused first, with a message, compared by `name_key` (NFKC, then
  casefold, spaces collapsed): "CORD demo" typed in fullwidth letters (U+FF23 and on) is
  "CORD demo"; and by `NAME_KEY_SQL` in the database, whose `lower()` folds some letters
  `casefold` keeps apart ("İstanbul" is "istanbul" there). A name whose key reads as a fixed
  tenant's slug ("Public samples", whatever `--slug` says) or is a fixed tenant's name
  ("Local development", even before `intake-db setup` makes that tenant) is refused too. The
  table is locked against other inserts for the checks, so two runs can't both pass them; a
  violation of the index still reads as a used name. Lookalikes NFKC keeps apart (a Cyrillic
  letter for a Latin one, "0" for "O") still pass.
- A name is 1 to 100 characters with no control or format characters (no bidi overrides: the
  header shows it); the slug, unless `--slug` names one, is made from it.
"""

import argparse
import logging
import re
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

import psycopg

from intake_api import logs
from intake_api.dbadmin import AdminSettings, libpq_dsn
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID

# migration 0001's CHECK on `tenants.slug`.
SLUG: Final = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")
MAX_NAME: Final = 100
# The fixed tenants (migration 0001, `intake-db setup`): never created here.
FIXED: Final[dict[UUID, str]] = {
    PUBLIC_SAMPLES_TENANT_ID: "public-samples",
    LOCAL_DEV_TENANT_ID: "local-dev",
}
RESERVED_SLUGS: Final = frozenset(FIXED.values())
# Their names (migration 0001, `dbadmin.ensure_dev_tenant`): refused even while the row is
# missing, as `intake-db setup` inserts local-dev later and the name index would then refuse it.
FIXED_NAMES: Final = ("Public dataset samples", "Local development")
# A name's key in SQL, `{}` its column or placeholder: NFKC (fullwidth and compatibility forms,
# and most Unicode spaces, fold), runs of whitespace as one space, trimmed, then `lower()` (the
# database's own case mapping). The expression of migration 0032's unique index on tenant
# names (follow-up 570); `name_key` is the same reading in Python, with `casefold`.
NAME_KEY_SQL: Final = r"lower(btrim(regexp_replace(normalize({}, NFKC), '\s+', ' ', 'g')))"
# The unique index's name, so a violation of it reads as a used name (follow-up 570).
NAME_KEY_INDEX: Final = "tenants_name_key_unique"
# `NAME_KEY_SQL` of the column and of the parameter, spelled out (a test checks they agree).
_SAME_NAME: Final = (
    "SELECT slug FROM tenants WHERE"
    r" lower(btrim(regexp_replace(normalize(name, NFKC), '\s+', ' ', 'g')))"
    r" = lower(btrim(regexp_replace(normalize(%s, NFKC), '\s+', ' ', 'g'))) LIMIT 1"
)


class TenantRefusedError(ValueError):
    """The tenant can't be created as asked; nothing was written."""


@dataclass(frozen=True)
class TenantInfo:
    id: UUID
    slug: str
    name: str
    created_at: datetime

    @property
    def fixed(self) -> bool:
        return self.id in FIXED


def checked_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise TenantRefusedError("a tenant needs a name")
    if len(name) > MAX_NAME:
        raise TenantRefusedError(f"a tenant name is at most {MAX_NAME} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in name):
        raise TenantRefusedError("a tenant name may not hold control or format characters")
    return name


def name_key(name: str) -> str:
    """What two names are compared by: NFKC (fullwidth and compatibility forms fold), then
    casefold, with runs of whitespace as one space."""
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _slug_like(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name_key(name)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")


def slug_for(name: str) -> str:
    """The name in lowercase ASCII letters, digits and single hyphens, cut to the slug limit."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:63].rstrip("-")
    if not SLUG.fullmatch(slug):
        raise TenantRefusedError(
            "no slug can be made from that name (2 or more letters or digits); pass --slug"
        )
    return slug


def checked_slug(slug: str) -> str:
    if not SLUG.fullmatch(slug):
        raise TenantRefusedError(
            "a slug is 2 to 63 lowercase letters, digits or hyphens,"
            " starting with a letter or digit"
        )
    if slug in RESERVED_SLUGS:
        raise TenantRefusedError(f"{slug!r} is a fixed tenant's slug")
    return slug


def create_tenant(migrator_dsn: str, name: str, slug: str | None = None) -> TenantInfo:
    """A new tenant with a database-made id. Raises TenantRefusedError, writing nothing, for a
    bad or reserved name or slug, or one already used."""
    name = checked_name(name)
    slug = checked_slug(slug if slug is not None else slug_for(name))
    if _slug_like(name) in RESERVED_SLUGS:
        raise TenantRefusedError("that name reads as a fixed tenant's")
    key = name_key(name)
    if key in {name_key(fixed) for fixed in FIXED_NAMES}:
        raise TenantRefusedError("that name is a fixed tenant's")
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        # Other inserts wait for this transaction, so the checks below and the insert are one
        # step; reads go on. Every row is read: names are compared by `name_key`, in Python
        # (an operator's table of tenants, not a request path).
        conn.execute("LOCK TABLE tenants IN SHARE ROW EXCLUSIVE MODE")
        rows = conn.execute("SELECT slug, name FROM tenants").fetchall()
        if any(row[0] == slug for row in rows):
            raise TenantRefusedError(f"a tenant with slug {slug!r} exists")
        if any(name_key(row[1]) == key for row in rows):
            raise TenantRefusedError("a tenant with that name exists")
        if conn.execute(_SAME_NAME, (name,)).fetchone() is not None:
            raise TenantRefusedError("a tenant with that name exists")
        row = conn.execute(
            "INSERT INTO tenants (slug, name) VALUES (%s, %s) RETURNING id, slug, name, created_at",
            (slug, name),
        ).fetchone()
    if row is None:
        raise RuntimeError("insert returned no row")
    return TenantInfo(*row)


def list_tenants(migrator_dsn: str) -> list[TenantInfo]:
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        rows = conn.execute(
            "SELECT id, slug, name, created_at FROM tenants ORDER BY created_at, id"
        ).fetchall()
    return [TenantInfo(*r) for r in rows]


def _printable(text: str) -> str:
    """A stored name as one safe line: rows written before this CLI may hold anything."""
    return "".join("?" if unicodedata.category(c) in ("Cc", "Cf") else c for c in text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="intake-tenants", description="Manage tenants")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="create a tenant; prints its id")
    create.add_argument("--name", required=True, help="a label, shown in the web header")
    create.add_argument("--slug", help="the unique short name (default: made from --name)")
    actions.add_parser("list", help="list every tenant")
    args = parser.parse_args(argv)
    # A command a person runs: its output is printed; log lines (its own and its libraries')
    # go through the same redaction backstop as every entry point, as plain text (follow-up 120).
    logs.configure(logging.WARNING, "text")
    dsn = libpq_dsn(AdminSettings().migrator_database_url)

    if args.action == "create":
        try:
            info = create_tenant(dsn, args.name, args.slug)
        except TenantRefusedError as exc:
            print(f"intake-tenants: {exc}", file=sys.stderr)
            return 1
        except psycopg.errors.UniqueViolation as exc:  # a backstop: the checks come first
            used = "name" if exc.diag.constraint_name == NAME_KEY_INDEX else "slug"
            print(f"intake-tenants: a tenant with that {used} exists", file=sys.stderr)
            return 1
        print(f"created tenant {info.slug} ({_printable(info.name)}); its id:", file=sys.stderr)
        print(info.id)
        return 0
    for t in list_tenants(dsn):
        fixed = "  (fixed)" if t.fixed else ""
        print(
            f"{t.id}  {t.slug}  created {t.created_at.isoformat(timespec='seconds')}"
            f"  {_printable(t.name)}{fixed}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
