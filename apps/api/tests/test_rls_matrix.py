"""Row-level security matrix (5.3; ADR 0017), generated from the catalog rather than hand-listed.

For every table with RLS, every service role, and every privilege that role holds on it, with two
fresh tenants A and B (each with rows synthesised from the table's own columns and constraints):
- SELECT under A shows none of B's rows; UPDATE and DELETE under A change none of B's rows;
- INSERT of B's row under A fails the policy's WITH CHECK;
- with no tenant set, or an empty one, SELECT returns no rows and INSERT fails (fail closed);
and every privilege the role does not hold is refused with "permission denied". A table added by
a later migration is covered without editing this file. A table added without forced RLS fails
`test_every_table_has_forced_rls_or_is_a_named_exception`.

Also here: the SECURITY DEFINER functions with cross-tenant input, known gaps written as passing
tests that show what they expose (ADR 0017's chosen tenant, follow-up 65), and the composite
tenant foreign keys (follow-up 42, closed by migration 0011). The rows this module synthesises
are deleted when it ends.
"""

import importlib
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb

from intake_api.dbadmin import bootstrap, libpq_dsn, migrate, with_database
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import TEST_DATABASE, Db, SecretUrl

SERVICE_ROLES = ("api", "parse_driver", "extract", "validate", "deliver", "importer", "maintenance")
DML = ("SELECT", "INSERT", "UPDATE", "DELETE")
# Privileges no service role should hold on a tenant table: TRUNCATE ignores RLS entirely, and
# the others let a role build objects or run maintenance that RLS does not govern.
NEVER_HELD = ("TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
# Tables without tenant policies, each with the reason (ADR 0017's named exceptions; the global
# tables from provider_pauses down are named in its amendment of 2026-12-27).
NON_TENANT_TABLES = {
    "tenants": "the tenant list; only maintenance reads it",
    "alembic_version": "migration bookkeeping; no service has any right on it",
    "procrastinate_jobs": "the job queue: IDs and generations only (ADR 0017 known exception)",
    "procrastinate_events": "job status events (same exception)",
    "procrastinate_workers": "worker heartbeats (same exception)",
    "procrastinate_periodic_defers": "maintenance's periodic task bookkeeping",
    # Migration 0014 (S2.3): one row per model provider, global by nature; no tenant data.
    "provider_pauses": "the provider pause: provider health is one fact for every tenant",
    # Migration 0022 (S2.3): a provider's slots and the per-day spend cap are global too.
    "provider_slots": "the per-provider bulkhead's slot leases, shared by every extract worker",
    "model_spend_reservations": "holds on the global per-day spend cap; no tenant data",
    # Migration 0024 (S4.6): the /runs accuracy panel's published eval summaries.
    "eval_results": "published eval summaries of public-dataset runs; project-level, no tenant "
    "data (migration 0024)",
}
# Follow-up 42, closed by migration 0011: these keys named only the parent's `id`, which
# Postgres checks with RLS off, so a row could link to another tenant's row. Now composite.
FOLLOW_UP_42 = {
    ("extraction_runs", "stage_run_id"),
    ("extraction_runs", "parse_artefact_id"),
    ("validation_results", "stage_run_id"),
    ("validation_results", "extraction_run_id"),
    ("validation_results", "parse_artefact_id"),
    ("review_tasks", "stage_run_id"),
    ("review_tasks", "validation_result_id"),
}
SET_TENANT = "SELECT set_config('app.tenant_id', %s, true)"
NO_TENANT = object()  # nothing set on the connection, as opposed to an empty string


def _q(name: str) -> sql.Identifier:
    return sql.Identifier(name)


# -- the catalog ----------------------------------------------------------------------------


@dataclass
class Column:
    name: str
    typname: str
    category: str
    typmod: int
    notnull: bool
    omitted: bool  # has a default, or is generated or an identity: the insert leaves it out
    enum_labels: list[str]


@dataclass
class Table:
    name: str
    columns: dict[str, Column]
    # Foreign keys: (local columns, referenced table, referenced columns).
    foreign_keys: list[tuple[list[str], str, list[str]]]
    # CHECK constraints: name -> (columns, definition).
    checks: dict[str, tuple[list[str], str]]
    primary_key: list[str]


@dataclass
class Catalog:
    rls_tables: dict[str, Table]
    # (role, table) -> privileges held, of DML and NEVER_HELD.
    held: dict[tuple[str, str], set[str]]
    # (role, table) -> columns the role may UPDATE.
    update_columns: dict[tuple[str, str], set[str]]
    selectable_columns: dict[tuple[str, str], set[str]]

    def holds(self, role: str, table: str, privilege: str) -> bool:
        return privilege in self.held[(role, table)]


def _tuples(conn: psycopg.Connection[Any]) -> psycopg.Cursor[tuple[Any, ...]]:
    return conn.cursor(row_factory=tuple_row)


def _load_table(conn: psycopg.Connection[Any], name: str) -> Table:
    columns = {
        r[0]: Column(r[0], r[1], r[2], r[3], r[4], r[5], list(r[6] or []))
        for r in _tuples(conn).execute(
            """
            SELECT a.attname, t.typname, t.typcategory, a.atttypmod, a.attnotnull,
                   a.atthasdef OR a.attgenerated <> '' OR a.attidentity <> '',
                   CASE WHEN t.typtype = 'e' THEN ARRAY(
                     SELECT e.enumlabel::text FROM pg_enum e WHERE e.enumtypid = t.oid
                     ORDER BY e.enumsortorder) END
            FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
            WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
            """,
            (name,),
        )
    }
    constraints = (
        _tuples(conn)
        .execute(
            """
            SELECT c.conname, c.contype,
                   ARRAY(SELECT a.attname::text FROM unnest(c.conkey) WITH ORDINALITY k(n, i)
                         JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.n
                         ORDER BY k.i),
                   c.confrelid::regclass::text,
                   ARRAY(SELECT a.attname::text FROM unnest(c.confkey) WITH ORDINALITY k(n, i)
                         JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.n
                         ORDER BY k.i),
                   pg_get_constraintdef(c.oid)
            FROM pg_constraint c WHERE c.conrelid = %s::regclass
            ORDER BY c.conname
            """,
            (name,),
        )
        .fetchall()
    )
    return Table(
        name=name,
        columns=columns,
        foreign_keys=[(r[2], r[3], r[4]) for r in constraints if r[1] == "f"],
        checks={r[0]: (r[2], r[5]) for r in constraints if r[1] == "c"},
        primary_key=next((r[2] for r in constraints if r[1] == "p"), []),
    )


def _load_catalog(conn: psycopg.Connection[Any]) -> Catalog:
    names = [
        r[0]
        for r in _tuples(conn).execute(
            "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
            " AND relkind IN ('r', 'p') AND relrowsecurity ORDER BY relname"
        )
    ]
    tables = {n: _load_table(conn, n) for n in names}
    held: dict[tuple[str, str], set[str]] = {}
    update_columns: dict[tuple[str, str], set[str]] = {}
    selectable: dict[tuple[str, str], set[str]] = {}
    for role in SERVICE_ROLES:
        for name, table in tables.items():
            privileges = set()
            for privilege in DML + NEVER_HELD:
                # SELECT, INSERT and UPDATE can be granted per column; any column counts as held.
                check = (
                    "has_any_column_privilege"
                    if privilege in ("SELECT", "INSERT", "UPDATE")
                    else "has_table_privilege"
                )
                row = (
                    _tuples(conn)
                    .execute(f"SELECT {check}(%s, %s, %s)", (role, f"public.{name}", privilege))
                    .fetchone()
                )
                if row and row[0]:
                    privileges.add(privilege)
            held[(role, name)] = privileges
            for privilege, into in (("UPDATE", update_columns), ("SELECT", selectable)):
                into[(role, name)] = {
                    column
                    for column in table.columns
                    if _tuples(conn)
                    .execute(
                        "SELECT has_column_privilege(%s, %s, %s, %s)",
                        (role, f"public.{name}", column, privilege),
                    )
                    .fetchone()
                    == (True,)
                }
    return Catalog(tables, held, update_columns, selectable)


# -- rows synthesised from the catalog ------------------------------------------------------


def _scalar_default(column: Column) -> object:
    by_name: dict[str, Callable[[], object]] = {
        "uuid": uuid4,
        "jsonb": lambda: Jsonb({}),
        "json": lambda: Jsonb({}),
        "bool": lambda: False,
        "timestamptz": lambda: datetime.now(UTC),
        "timestamp": lambda: datetime.now(UTC).replace(tzinfo=None),
        "date": date.today,
    }
    if column.typname in by_name:
        return by_name[column.typname]()
    if column.category == "N":
        return 1  # satisfies the `>= 0`, `> 0` and `>= 1` checks in the schema
    raise AssertionError(
        f"test_rls_matrix can't synthesise a {column.typname} value for column {column.name}:"
        " add it to _scalar_default"
    )


def _literals(definition: str) -> list[str]:
    found = [m.replace("''", "'") for m in re.findall(r"'((?:[^']|'')*)'::", definition)]
    return list(dict.fromkeys(found))


def _sizes(definition: str) -> list[int]:
    """The numbers a check names outside its quoted literals: candidate lengths."""
    bare = re.sub(r"'(?:[^']|'')*'", "", definition)
    return [n for n in map(int, re.findall(r"\b(\d+)\b", bare)) if 0 < n <= 4096]


_SRE: Any = importlib.import_module("re._parser")  # the stdlib's regex parser, for examples


def _example(items: Any) -> str:
    """The shortest string a (simple) regex matches: first choice of every class and branch."""
    out = []
    for op, arg in items:
        kind = str(op)
        if kind == "LITERAL":
            out.append(chr(arg))
        elif kind == "ANY":
            out.append("a")
        elif kind == "IN":
            first_kind, first = arg[0]
            if str(first_kind) == "LITERAL":
                out.append(chr(first))
            elif str(first_kind) == "RANGE":
                out.append(chr(first[0]))
            elif str(first_kind) == "CATEGORY":
                out.append("0" if "DIGIT" in str(first) else "a")
            else:
                raise ValueError(kind)
        elif kind in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            low, _high, sub = arg
            out.append(_example(sub) * low)
        elif kind == "SUBPATTERN":
            out.append(_example(arg[-1]))
        elif kind == "BRANCH":
            out.append(_example(arg[1][0]))
        elif kind != "AT":
            raise ValueError(kind)
    return "".join(out)


def _regex_examples(column: str, definition: str) -> list[str]:
    examples = []
    for pattern in re.findall(rf"\b{column} ~\*? '((?:[^']|'')*)'::text", definition):
        try:
            examples.append(_example(_SRE.parse(pattern.replace("''", "'"))))
        except (ValueError, re.error):
            continue  # too clever for _example: the other candidates may still pass
    return examples


def _candidates(column: Column, checks: list[str]) -> list[object]:
    """Values to try for a column, most likely first, from its type and the checks on it."""
    literals = [v for d in checks for v in _literals(d)]
    sizes = [n for d in checks for n in _sizes(d)]
    values: list[object]
    if column.enum_labels:
        values = list(column.enum_labels)
    elif column.category == "S":
        # 64 hex digits fit the sha256 and prompt-hash checks; a varchar(n) gets n of them.
        longest = 64 if column.typmod < 4 else min(64, column.typmod - 4)
        regex = [e for d in checks for e in _regex_examples(column.name, d)]
        values = [*regex, "0" * longest, *literals, *("0" * n for n in sizes)]
    elif column.typname == "bytea":
        values = [*(bytes(n) for n in sizes), b"\x00"]
    elif column.category == "A":
        values = [*([v] for v in literals), []]
    else:
        values = [_scalar_default(column)]
    unique: dict[str, object] = {}
    for value in values:
        unique.setdefault(repr(value), value)
    return list(unique.values())


@dataclass
class Rows:
    """One row per (table, tenant), built from the catalog: NOT NULL columns get a value of their
    type, a CHECK that fails moves its columns to the literals it names (an odometer), and a
    required foreign key gets a row of the referenced table for the same tenant."""

    admin: psycopg.Connection[dict[str, Any]]
    tables: dict[str, Table]
    rows: dict[tuple[str, UUID], dict[str, Any]] = field(default_factory=dict)
    specs: dict[tuple[str, UUID], dict[str, Any]] = field(default_factory=dict)
    created: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def table(self, name: str) -> Table:
        if name not in self.tables:
            self.tables[name] = _load_table(self.admin, name)
        return self.tables[name]

    def row(self, name: str, tenant: UUID, depth: int = 0) -> dict[str, Any]:
        key = (name, tenant)
        if key not in self.rows:
            assert depth < 10, f"foreign-key cycle through {name}"
            self.rows[key] = self._insert(self.table(name), tenant, depth)
        return self.rows[key]

    def spec(self, name: str, tenant: UUID) -> dict[str, Any]:
        self.row(name, tenant)
        return dict(self.specs[(name, tenant)])

    def _insert(self, table: Table, tenant: UUID, depth: int) -> dict[str, Any]:
        fixed: dict[str, object] = {}
        if "tenant_id" in table.columns:
            fixed["tenant_id"] = tenant
        for local, referenced, ref_columns in table.foreign_keys:
            required = any(table.columns[c].notnull and not table.columns[c].omitted for c in local)
            if not required:
                continue
            if referenced == "tenants":
                fixed.update({c: tenant for c in local})
                continue
            parent = self.row(referenced, tenant, depth + 1)
            fixed.update({c: parent[r] for c, r in zip(local, ref_columns, strict=True)})

        candidates: dict[str, list[object]] = {}
        for column in table.columns.values():
            if column.name in fixed:
                candidates[column.name] = [fixed[column.name]]
            elif not column.omitted:
                checks = [d for cols, d in table.checks.values() if column.name in cols]
                options = _candidates(column, checks)
                candidates[column.name] = options if column.notnull else [None, *options]
        index = dict.fromkeys(candidates, 0)

        for _ in range(200):
            values = {c: candidates[c][index[c]] for c in candidates}
            values = {c: v for c, v in values.items() if v is not None}
            if "object_key" in values:  # migration 0018's CHECK: the key its tenant and hash give
                values["object_key"] = f"{values['tenant_id']}/{values['sha256']}"
            statement = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING *").format(
                _q(table.name),
                sql.SQL(", ").join(map(_q, values)),
                sql.SQL(", ").join(sql.Placeholder() * len(values)),
            )
            try:
                with self.admin.transaction():
                    row = self.admin.execute(statement, list(values.values())).fetchone()
            except errors.CheckViolation as e:
                name = e.diag.constraint_name or ""
                columns = [c for c in table.checks.get(name, ([], ""))[0] if c in candidates]
                for col in columns:  # the odometer: advance one column, carry over the rest
                    if index[col] + 1 < len(candidates[col]):
                        index[col] += 1
                        break
                    index[col] = 0
                else:
                    raise AssertionError(f"can't satisfy {table.name}.{name}") from e
                continue
            assert row is not None
            self.specs[(table.name, tenant)] = values
            self.created.append((table.name, row))
            return row
        raise AssertionError(f"no row found that satisfies the checks on {table.name}")

    def detached_spec(self, name: str, tenant: UUID) -> dict[str, Any]:
        """A row's values whose row is then deleted again: its parents stay, so the same values
        can be inserted once more without meeting a unique constraint."""
        values = self.spec(name, tenant)
        row = self.rows.pop((name, tenant))
        key = self.table(name).primary_key
        assert key, f"{name} has no primary key"
        self.admin.execute(
            sql.SQL("DELETE FROM {} WHERE ({}) = ({})").format(
                _q(name),
                sql.SQL(", ").join(map(_q, key)),
                sql.SQL(", ").join(sql.Placeholder() * len(key)),
            ),
            [row[c] for c in key],
        )
        return values

    def delete_all(self) -> None:
        for name, row in reversed(self.created):
            key = self.table(name).primary_key or list(row)
            self.admin.execute(
                sql.SQL("DELETE FROM {} WHERE {}").format(
                    _q(name),
                    sql.SQL(" AND ").join(
                        sql.SQL("{} IS NOT DISTINCT FROM {}").format(_q(c), sql.Placeholder())
                        for c in key
                    ),
                ),
                [row[c] for c in key],
            )


# -- fixtures -------------------------------------------------------------------------------


@dataclass
class World:
    catalog: Catalog
    rows: Rows
    a: UUID
    b: UUID
    conns: dict[str, psycopg.Connection]
    admin: psycopg.Connection[dict[str, Any]]

    extra_tenants: list[UUID] = field(default_factory=list)

    def new_tenant(self) -> UUID:
        tenant = uuid4()
        _create_tenant(self.admin, tenant)
        self.extra_tenants.append(tenant)
        return tenant

    def count(self, table: str, tenant: UUID) -> int:
        row = self.admin.execute(
            sql.SQL("SELECT count(*) AS n FROM {} WHERE tenant_id = %s").format(_q(table)),
            (tenant,),
        ).fetchone()
        assert row is not None
        return int(row["n"])


def _tenant_name(tenant: UUID) -> str:
    """Each tenant its own name: names are unique (migration 0032)."""
    return f"rls matrix {tenant.hex[:12]}"


def _create_tenant(admin: psycopg.Connection[Any], tenant: UUID) -> None:
    admin.execute(
        "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
        (tenant, f"rls-{tenant.hex[:12]}", _tenant_name(tenant)),
    )


@pytest.fixture(scope="module")
def world(db: Db) -> Iterator[World]:
    with psycopg.connect(libpq_dsn(db.admin), autocommit=True, row_factory=dict_row) as admin:
        catalog = _load_catalog(admin)
        world = World(catalog, Rows(admin, dict(catalog.rls_tables)), uuid4(), uuid4(), {}, admin)
        try:
            for tenant in (world.a, world.b):
                _create_tenant(admin, tenant)
            for name in catalog.rls_tables:
                world.rows.row(name, world.a)
                world.rows.row(name, world.b)
            for role in SERVICE_ROLES:
                conn = world.conns[role] = psycopg.connect(libpq_dsn(db.url(role)))
                # ADR 0017: every RLS test runs as the role it tests, which bypasses nothing.
                check = conn.execute(
                    "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles"
                    " WHERE rolname = current_user"
                ).fetchone()
                conn.rollback()
                assert check == (role, False, False)
            yield world
        finally:
            for conn in world.conns.values():
                conn.close()
            world.rows.delete_all()
            tenants = [world.a, world.b, *world.extra_tenants]
            admin.execute("DELETE FROM tenants WHERE id = ANY(%s)", (tenants,))


@contextmanager
def as_tenant(conn: psycopg.Connection, tenant: object) -> Iterator[psycopg.Connection]:
    """One transaction under a tenant, always rolled back."""
    try:
        if tenant is not NO_TENANT:
            conn.execute(SET_TENANT, (str(tenant),))
        yield conn
    finally:
        conn.rollback()


def _insert(table: str, values: dict[str, Any]) -> sql.Composed:
    return sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        _q(table),
        sql.SQL(", ").join(map(_q, values)),
        sql.SQL(", ").join(sql.Placeholder() * len(values)),
    )


def _refused(conn: psycopg.Connection, tenant: object, statement: Any, params: Any = ()) -> str:
    """'' if the statement is refused by RLS's WITH CHECK, else what happened instead."""
    with as_tenant(conn, tenant):
        try:
            conn.execute(statement, params)
        except errors.InsufficientPrivilege as e:
            return "" if "row-level security" in str(e) else f"refused otherwise: {e}"
        except psycopg.Error as e:
            return f"{type(e).__name__}: {e}"
    return "accepted"


def _matrix(world: World, privilege: str) -> list[tuple[str, str]]:
    return [
        (role, table)
        for table in world.catalog.rls_tables
        for role in SERVICE_ROLES
        if world.catalog.holds(role, table, privilege)
    ]


# -- the catalog itself ---------------------------------------------------------------------


def test_every_table_has_forced_rls_or_is_a_named_exception(world: World) -> None:
    """Extends test_catalog.py's check (tables with a `tenant_id` column) to every table: a new
    table must either carry forced RLS or be added above with its reason. Views would run with
    their owner's rights, so there must be none (or only `security_invoker` ones)."""
    rows = world.admin.execute("""
        SELECT c.relname, c.relkind, c.relrowsecurity AND c.relforcerowsecurity AS forced,
               coalesce('security_invoker=true' = ANY(c.reloptions), false) AS invoker
        FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
    """).fetchall()
    unprotected = [
        r["relname"]
        for r in rows
        if r["relkind"] in ("r", "p") and not r["forced"] and r["relname"] not in NON_TENANT_TABLES
    ]
    assert unprotected == []
    assert [
        r["relname"] for r in rows if r["relkind"] in ("v", "m", "f") and not r["invoker"]
    ] == []
    # And an exception never quietly gains tenant rows.
    tenant_columns = world.admin.execute(
        "SELECT table_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND column_name = 'tenant_id' AND table_name = ANY(%s)",
        (list(NON_TENANT_TABLES),),
    ).fetchall()
    assert tenant_columns == []


def test_the_matrix_covers_every_rls_table(world: World) -> None:
    tables = world.catalog.rls_tables
    assert set(tables) >= {
        "documents",
        "artefacts",
        "stage_runs",
        "extraction_runs",
        "validation_results",
    }
    for name, table in tables.items():
        assert "tenant_id" in table.columns, f"{name} has RLS but no tenant_id: add its rule here"
        assert world.count(name, world.a) >= 1 and world.count(name, world.b) >= 1, name
    cells = {p: len(_matrix(world, p)) for p in DML}
    # Every RLS table is reachable by at least one service role, or it would be dead weight.
    assert all(any(world.catalog.held[(r, t)] for r in SERVICE_ROLES) for t in tables)
    print(
        f"\nRLS matrix: {len(tables)} tables ({', '.join(tables)}) x {len(SERVICE_ROLES)} roles;"
        f" held cells {cells}; refused cells"
        f" {len(tables) * len(SERVICE_ROLES) * (len(DML) + 1) - sum(cells.values())}"
    )


def test_no_service_role_holds_truncate_references_trigger_or_maintain(world: World) -> None:
    held = [
        (role, table, p)
        for (role, table), privileges in world.catalog.held.items()
        for p in NEVER_HELD
        if p in privileges
    ]
    assert held == []


def test_no_service_role_can_change_a_rows_tenant(world: World) -> None:
    movers = [k for k, columns in world.catalog.update_columns.items() if "tenant_id" in columns]
    assert movers == []


# -- privileges held: scoped to the tenant set ----------------------------------------------


def test_select_shows_only_the_current_tenants_rows(world: World) -> None:
    problems = []
    for role, table in _matrix(world, "SELECT"):
        conn = world.conns[role]
        with as_tenant(conn, world.a):
            count = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(_q(table))).fetchone()
            if count != (world.count(table, world.a),):
                problems.append(f"{role} {table}: count {count}")
            if "tenant_id" in world.catalog.selectable_columns[(role, table)]:
                seen = conn.execute(
                    sql.SQL("SELECT DISTINCT tenant_id FROM {}").format(_q(table))
                ).fetchall()
                if seen != [(world.a,)]:
                    problems.append(f"{role} {table}: saw tenants {seen}")
                b_rows = conn.execute(
                    sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(_q(table)),
                    (world.b,),
                ).fetchone()
                if b_rows != (0,):
                    problems.append(f"{role} {table}: {b_rows} of B's rows")
    assert problems == []


def _blind_update(world: World, role: str, table: str) -> tuple[sql.Composed, list[Any]]:
    """`UPDATE t SET c = <A's own value>`, with no WHERE and no column read. A statement that
    reads columns also gets the SELECT policies applied, which would hide a too-wide UPDATE
    policy; this one is governed by the UPDATE policies alone. Each tenant has one row per
    table here, so on A's row it changes nothing."""
    column = sorted(world.catalog.update_columns[(role, table)])[0]
    value = world.rows.row(table, world.a)[column]
    if world.catalog.rls_tables[table].columns[column].typname in ("json", "jsonb"):
        value = Jsonb(value)
    statement = sql.SQL("UPDATE {} SET {} = %s").format(_q(table), _q(column))
    return statement, [value]


def test_update_changes_only_the_current_tenants_rows(world: World) -> None:
    problems = []
    for role, table in _matrix(world, "UPDATE"):
        conn = world.conns[role]
        statement, params = _blind_update(world, role, table)
        with as_tenant(conn, world.a):
            try:
                changed = conn.execute(statement, params).rowcount
                if changed != world.count(table, world.a):
                    problems.append(f"{role} {table}: a blind update changed {changed} rows")
            except psycopg.Error as e:  # A's value written onto B's row breaks a constraint
                problems.append(f"{role} {table}: a blind update reached B's row: {e}")
        if "tenant_id" in world.catalog.selectable_columns[(role, table)]:
            with as_tenant(conn, world.a):
                aimed = conn.execute(
                    statement + sql.SQL(" WHERE tenant_id = %s"), [*params, world.b]
                ).rowcount
                if aimed != 0:
                    problems.append(f"{role} {table}: an update aimed at B changed {aimed} rows")
    assert problems == []


def test_delete_removes_only_the_current_tenants_rows(world: World) -> None:
    problems = []
    for role, table in _matrix(world, "DELETE"):
        conn = world.conns[role]
        with as_tenant(conn, world.a):  # blind, like the update above
            try:
                gone = conn.execute(sql.SQL("DELETE FROM {}").format(_q(table))).rowcount
                if gone != world.count(table, world.a):
                    problems.append(f"{role} {table}: a blind delete removed {gone} rows")
            except errors.ForeignKeyViolation as e:
                # Expected only for A's referenced row: say which tenant's row it was.
                if str(world.b) in str(e.diag.message_detail or ""):
                    problems.append(f"{role} {table}: a blind delete reached B's row: {e}")
        if "tenant_id" in world.catalog.selectable_columns[(role, table)]:
            with as_tenant(conn, world.a):
                try:
                    aimed = conn.execute(
                        sql.SQL("DELETE FROM {} WHERE tenant_id = %s").format(_q(table)),
                        (world.b,),
                    ).rowcount
                except errors.ForeignKeyViolation as e:
                    problems.append(f"{role} {table}: a delete aimed at B reached its row: {e}")
                    continue
                if aimed != 0:
                    problems.append(f"{role} {table}: a delete aimed at B removed {aimed} rows")
    assert problems == []


def test_insert_of_another_tenants_row_fails_the_with_check(world: World) -> None:
    problems = []
    for role, table in _matrix(world, "INSERT"):
        b_row = world.rows.spec(table, world.b)
        outcome = _refused(world.conns[role], world.a, _insert(table, b_row), list(b_row.values()))
        if outcome:
            problems.append(f"{role} {table}: B's row under A was {outcome}")
    assert problems == []


def test_no_tenant_fails_closed(world: World) -> None:
    """Nothing set, and an empty string (what a transaction-local setting leaves behind on a
    pooled connection): no rows, no error, and no insert. A malformed tenant is an error."""
    problems = []
    for role, table in _matrix(world, "SELECT"):
        conn = world.conns[role]
        for tenant in (NO_TENANT, ""):
            with as_tenant(conn, tenant):
                count = conn.execute(
                    sql.SQL("SELECT count(*) FROM {}").format(_q(table))
                ).fetchone()
                if count != (0,):
                    problems.append(f"{role} {table} tenant {tenant!r}: {count} rows")
        with as_tenant(conn, "not-a-uuid"), pytest.raises(errors.InvalidTextRepresentation):
            conn.execute(sql.SQL("SELECT count(*) FROM {}").format(_q(table)))
    for role, table in _matrix(world, "INSERT"):
        a_row = world.rows.spec(table, world.a)
        for tenant in (NO_TENANT, ""):
            outcome = _refused(
                world.conns[role], tenant, _insert(table, a_row), list(a_row.values())
            )
            if outcome:
                problems.append(f"{role} {table} tenant {tenant!r}: insert was {outcome}")
    for role, table in _matrix(world, "UPDATE"):
        statement, params = _blind_update(world, role, table)
        with as_tenant(world.conns[role], NO_TENANT) as conn:
            if (changed := conn.execute(statement, params).rowcount) != 0:
                problems.append(f"{role} {table}: an update with no tenant changed {changed}")
    for role, table in _matrix(world, "DELETE"):
        with as_tenant(world.conns[role], NO_TENANT) as conn:
            delete = sql.SQL("DELETE FROM {}").format(_q(table))
            if (gone := conn.execute(delete).rowcount) != 0:
                problems.append(f"{role} {table}: a delete with no tenant removed {gone}")
    assert problems == []


# -- privileges not held: refused -----------------------------------------------------------


def test_every_privilege_not_held_is_refused(world: World) -> None:
    statements = {
        "SELECT": "SELECT count(*) FROM {}",
        "INSERT": "INSERT INTO {} (tenant_id) VALUES (%s)",
        "UPDATE": "UPDATE {} SET tenant_id = tenant_id",
        "DELETE": "DELETE FROM {}",
        "TRUNCATE": "TRUNCATE {}",
    }
    problems = []
    refused = 0
    for table in world.catalog.rls_tables:
        for role in SERVICE_ROLES:
            for privilege, statement in statements.items():
                if world.catalog.holds(role, table, privilege):
                    continue
                conn = world.conns[role]
                params = (world.a,) if "%s" in statement else ()
                with as_tenant(conn, world.a):
                    try:
                        conn.execute(sql.SQL(statement).format(_q(table)), params)
                        problems.append(f"{role} {privilege} {table}: allowed")
                    except errors.InsufficientPrivilege as e:
                        if "permission denied" not in str(e):
                            problems.append(f"{role} {privilege} {table}: {e}")
                        refused += 1
    assert problems == []
    assert refused > 0


def test_update_outside_the_granted_columns_is_refused(world: World) -> None:
    problems = []
    for role, table in _matrix(world, "UPDATE"):
        allowed = world.catalog.update_columns[(role, table)]
        for column in world.catalog.rls_tables[table].columns:
            if column in allowed:
                continue
            conn = world.conns[role]
            with as_tenant(conn, world.a):
                try:
                    conn.execute(
                        sql.SQL("UPDATE {} SET {} = {}").format(_q(table), _q(column), _q(column))
                    )
                    problems.append(f"{role} {table}.{column}: allowed")
                except errors.InsufficientPrivilege:
                    pass
                except errors.GeneratedAlways:
                    pass  # a generated column (is_public_sample) can't be set by anyone
                except errors.SyntaxError:
                    pass  # also how Postgres refuses to SET a generated column
    assert problems == []


# -- SECURITY DEFINER functions -------------------------------------------------------------


def _can_execute(world: World, role: str, function: str) -> bool:
    row = world.admin.execute(
        "SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE') AS ok", (role, function)
    ).fetchone()
    return bool(row and row["ok"])


def _can_read_jobs(world: World, role: str) -> bool:
    row = world.admin.execute(
        "SELECT has_table_privilege(%s, 'public.procrastinate_jobs', 'SELECT') AS ok", (role,)
    ).fetchone()
    return bool(row and row["ok"])


def _check_enqueue(world: World, function: str) -> list[str]:
    """Enqueues only for a document of the tenant the caller set, and writes that tenant into
    the job itself."""
    problems = []
    a_doc = world.rows.row("documents", world.a)
    b_doc = world.rows.row("documents", world.b)
    for role in SERVICE_ROLES:
        if not _can_execute(world, role, function):
            continue
        conn = world.conns[role]
        call = "SELECT intake_enqueue_stage('parse', %s, %s)"
        with as_tenant(conn, world.a):
            try:
                conn.execute(call, (b_doc["id"], b_doc["generation"]))
                problems.append(f"{role}: enqueued B's document under A")
            except errors.NoDataFound:
                pass
        with as_tenant(conn, NO_TENANT):
            try:
                conn.execute(call, (a_doc["id"], a_doc["generation"]))
                problems.append(f"{role}: enqueued with no tenant set")
            except errors.InsufficientPrivilege:
                pass
        with as_tenant(conn, world.a):  # the positive control
            row = conn.execute(call, (a_doc["id"], a_doc["generation"])).fetchone()
            if row is None or row[0] is None:
                problems.append(f"{role}: A's own document was not enqueued")
            elif _can_read_jobs(world, role):
                args = conn.execute(
                    "SELECT args->>'tenant_id' FROM procrastinate_jobs WHERE id = %s", (row[0],)
                ).fetchone()
                if args != (str(world.a),):
                    problems.append(f"{role}: job carries tenant {args}")
    return problems


def _check_spend(world: World, function: str) -> list[str]:
    """Takes no input and returns one number across every tenant, by design (migration 0003:
    the per-day cap is global). Only `extract` may call it, and the tenant set changes nothing."""
    problems = []
    for role in SERVICE_ROLES:
        conn = world.conns[role]
        if not _can_execute(world, role, function):
            with as_tenant(conn, world.a), pytest.raises(errors.InsufficientPrivilege):
                conn.execute("SELECT intake_model_spend_today()")
            continue
        values = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(conn, tenant):
                values.add(conn.execute("SELECT intake_model_spend_today()").fetchone())
        if len(values) != 1:
            problems.append(f"{role}: spend depends on the tenant set: {values}")
    return problems


def _check_spend_holds(world: World, function: str) -> list[str]:
    """Migration 0022 (follow-up 38): holds on the global per-day cap. Only `extract` may call
    either function; they take no tenant input and hold no tenant data, so the tenant set
    changes nothing (a hold taken under A is settled under B)."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["extract"]:
        problems.append(f"{function} callers: {callers}")
    reserve = "SELECT intake_reserve_model_spend(0, 1000000000, 60)"
    for role in SERVICE_ROLES:
        if role in callers:
            continue
        with as_tenant(world.conns[role], world.a), pytest.raises(errors.InsufficientPrivilege):
            world.conns[role].execute(reserve)
    if "extract" not in callers:
        return problems
    conn = world.conns["extract"]

    def held(hold: object) -> int:
        row = world.admin.execute(
            "SELECT count(*) AS n FROM model_spend_reservations WHERE id = %s", (hold,)
        ).fetchone()
        assert row is not None
        return int(row["n"])

    # Committed, not rolled back like `as_tenant`: a hold has to exist to be settled. A $0 hold.
    try:
        for taken, settled in ((world.a, world.b), (world.b, NO_TENANT), (NO_TENANT, world.a)):
            if taken is not NO_TENANT:
                conn.execute(SET_TENANT, (str(taken),))
            row = conn.execute(reserve).fetchone()
            conn.commit()
            if row is None or row[0] is None or held(row[0]) != 1:
                problems.append(f"no hold under {taken}")
                continue
            if settled is not NO_TENANT:
                conn.execute(SET_TENANT, (str(settled),))
            conn.execute("SELECT intake_settle_model_spend(%s)", (row[0],))
            conn.commit()
            if held(row[0]) != 0:
                problems.append(f"a hold taken under {taken} was not settled under {settled}")
    finally:
        conn.rollback()
    return problems


def _check_retry_public_sample(world: World, function: str) -> list[str]:
    """Migration 0016 (follow-up 63): only `importer` may call it, only with public-samples set,
    and it never revives another tenant's dead document, whatever tenant is named."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["importer"]:
        problems.append(f"callers: {callers}")
    b_doc = world.rows.row("documents", world.b)
    before = world.admin.execute(
        "SELECT stage_status, failed_stage FROM documents WHERE id = %s", (b_doc["id"],)
    ).fetchone()
    world.admin.execute(
        "UPDATE documents SET stage_status = 'dead', failed_stage = 'parse' WHERE id = %s",
        (b_doc["id"],),
    )
    call = "SELECT intake_retry_public_sample(%s, %s) AS stage"
    try:
        for role in callers:
            conn = world.conns[role]
            for tenant in (world.b, world.a, NO_TENANT):
                with as_tenant(conn, tenant):
                    try:
                        conn.execute(call, (b_doc["id"], b_doc["generation"]))
                        problems.append(f"{role}: called it under {tenant}")
                    except errors.InsufficientPrivilege:
                        pass
            with as_tenant(conn, PUBLIC_SAMPLES_TENANT_ID):
                row = conn.execute(call, (b_doc["id"], b_doc["generation"])).fetchone()
                if row is None or row[0] is not None:
                    problems.append(f"{role}: retried B's document under public-samples")
    finally:
        assert before is not None
        world.admin.execute(
            "UPDATE documents SET stage_status = %s, failed_stage = %s WHERE id = %s",
            (before["stage_status"], before["failed_stage"], b_doc["id"]),
        )
    return problems


def _check_reparse_public_sample(world: World, function: str) -> list[str]:
    """Migration 0028 (follow-up 327): only `importer` may call it, only with public-samples
    set, and it never sends another tenant's document back to `received`, whatever tenant is
    named (each call is rolled back)."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["importer"]:
        problems.append(f"callers: {callers}")
    b_doc = world.rows.row("documents", world.b)
    call = "SELECT intake_reparse_public_sample(%s, %s, true) AS generation"
    for role in callers:
        conn = world.conns[role]
        for tenant in (world.b, world.a, NO_TENANT):
            with as_tenant(conn, tenant):
                try:
                    conn.execute(call, (b_doc["id"], b_doc["generation"]))
                    problems.append(f"{role}: called it under {tenant}")
                except errors.InsufficientPrivilege:
                    pass
        with as_tenant(conn, PUBLIC_SAMPLES_TENANT_ID):
            row = conn.execute(call, (b_doc["id"], b_doc["generation"])).fetchone()
            if row is None or row[0] is not None:
                problems.append(f"{role}: re-parsed B's document under public-samples")
    return problems


# -- migration 0017 (follow-up sweep, API intake) ------------------------------------------


def _refused_without_a_real_tenant(
    world: World, role: str, call: str, args: tuple[Any, ...]
) -> list[str]:
    """No tenant set, or the public-samples tenant: refused before any work."""
    problems = []
    for tenant in (NO_TENANT, PUBLIC_SAMPLES_TENANT_ID):
        with as_tenant(world.conns[role], tenant) as conn:
            try:
                conn.execute(call, args)
                problems.append(f"{role}: {call} ran under {tenant}")
            except errors.InsufficientPrivilege:
                pass
    return problems


def _check_cancel_superseded(world: World, function: str) -> list[str]:
    """Follow-up 22: only `api` may call it; it refuses another tenant's document, and touches
    only jobs of the document it was given."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    a_doc = world.rows.row("documents", world.a)
    b_doc = world.rows.row("documents", world.b)
    call = "SELECT intake_cancel_superseded_jobs(%s, %s)"
    for role in callers:
        with as_tenant(world.conns[role], world.a) as conn:
            try:
                conn.execute(call, (b_doc["id"], b_doc["generation"]))
                problems.append(f"{role}: cancelled B's jobs under A")
            except errors.NoDataFound:
                pass
        problems += _refused_without_a_real_tenant(
            world, role, call, (a_doc["id"], a_doc["generation"])
        )
        with as_tenant(world.conns[role], world.a) as conn:  # the positive control
            row = conn.execute(call, (a_doc["id"], a_doc["generation"])).fetchone()
            if row is None or row[0] is None:
                problems.append(f"{role}: A's own document gave no count")
    return problems


def _check_release_key(world: World, function: str) -> list[str]:
    """Follow-up 90: only `api` may call it, and it never frees another tenant's key, however
    old that key is."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    b_doc = world.rows.row("documents", world.b)
    before = world.admin.execute(
        "SELECT idempotency_key, created_at FROM documents WHERE id = %s", (b_doc["id"],)
    ).fetchone()
    key = f"matrix-{uuid4()}"
    world.admin.execute(
        "UPDATE documents SET idempotency_key = %s, created_at = now() - interval '30 days'"
        " WHERE id = %s",
        (key, b_doc["id"]),
    )
    call = "SELECT intake_release_idempotency_key(%s)"
    try:
        for role in callers:
            with as_tenant(world.conns[role], world.a) as conn:
                row = conn.execute(call, (key,)).fetchone()
                if row is None or row[0] is not False:
                    problems.append(f"{role}: released B's key under A")
            problems += _refused_without_a_real_tenant(world, role, call, (key,))
        still = world.admin.execute(
            "SELECT idempotency_key FROM documents WHERE id = %s", (b_doc["id"],)
        ).fetchone()
        if still is None or still["idempotency_key"] != key:
            problems.append("B's key was changed")
    finally:
        assert before is not None
        world.admin.execute(
            "UPDATE documents SET idempotency_key = %s, created_at = %s WHERE id = %s",
            (before["idempotency_key"], before["created_at"], b_doc["id"]),
        )
    return problems


def _check_drive_due(world: World, function: str) -> list[str]:
    """Migration 0019 (ADR 0024): the Drive poller's list of due connections, across tenants by
    design (as the spend total is). Only `api` may call it; it returns tenant and connection IDs
    and nothing else (no token, no folder), and the tenant set changes nothing."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    rows = [world.rows.row("drive_connections", t) for t in (world.a, world.b)]
    ids = [r["id"] for r in rows]
    before = world.admin.execute(
        "SELECT id, status, folder_id, next_poll_at FROM drive_connections WHERE id = ANY(%s)",
        (ids,),
    ).fetchall()
    world.admin.execute(
        "UPDATE drive_connections SET status = 'active', folder_id = 'matrixfolder',"
        " next_poll_at = now() - interval '1 minute' WHERE id = ANY(%s)",
        (ids,),
    )
    try:
        seen = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(world.conns["api"], tenant) as conn:
                cursor = conn.execute("SELECT * FROM intake_drive_due(1000)")
                names = [c.name for c in cursor.description or []]
                if names != ["tenant_id", "connection_id"]:
                    problems.append(f"returns columns {names}")
                found = {(r[0], r[1]) for r in cursor.fetchall()}
                seen.add(frozenset(f for f in found if f[1] in ids))
        if seen != {frozenset({(world.a, ids[0]), (world.b, ids[1])})}:
            problems.append(f"due list depends on the tenant set or misses rows: {seen}")
    finally:
        for row in before:
            world.admin.execute(
                "UPDATE drive_connections SET status = %s, folder_id = %s, next_poll_at = %s"
                " WHERE id = %s",
                (row["status"], row["folder_id"], row["next_poll_at"], row["id"]),
            )
    return problems


def _check_sheets_due(world: World, function: str) -> list[str]:
    """Migration 0021 (ADR 0025): the Sheets exporter's list of due targets, across tenants by
    design (as `intake_drive_due`). Only `deliver` may call it; it returns tenant and target IDs
    only (no token, no sheet), and the tenant set changes nothing."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["deliver"]:
        problems.append(f"callers: {callers}")
    rows = [world.rows.row("sheets_targets", t) for t in (world.a, world.b)]
    ids = [r["id"] for r in rows]
    before = world.admin.execute(
        "SELECT id, status, next_run_at FROM sheets_targets WHERE id = ANY(%s)", (ids,)
    ).fetchall()
    world.admin.execute(
        "UPDATE sheets_targets SET status = 'creating', next_run_at = now() - interval '1 minute'"
        " WHERE id = ANY(%s)",
        (ids,),
    )
    try:
        seen = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(world.conns["deliver"], tenant) as conn:
                cursor = conn.execute("SELECT * FROM intake_sheets_due(1000)")
                names = [c.name for c in cursor.description or []]
                if names != ["tenant_id", "target_id"]:
                    problems.append(f"returns columns {names}")
                found = {(r[0], r[1]) for r in cursor.fetchall()}
                seen.add(frozenset(f for f in found if f[1] in ids))
        if seen != {frozenset({(world.a, ids[0]), (world.b, ids[1])})}:
            problems.append(f"due list depends on the tenant set or misses rows: {seen}")
    finally:
        for row in before:
            world.admin.execute(
                "UPDATE sheets_targets SET status = %s, next_run_at = %s WHERE id = %s",
                (row["status"], row["next_run_at"], row["id"]),
            )
    return problems


def _check_drive_outputs_due(world: World, function: str) -> list[str]:
    """Migration 0036 (ADR 0026): the Drive output exporter's list of due outputs, across
    tenants by design (as `intake_sheets_due`). Only `deliver` may call it; it returns tenant
    and output IDs only, and the tenant set changes nothing."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["deliver"]:
        problems.append(f"callers: {callers}")
    rows = [world.rows.row("drive_outputs", t) for t in (world.a, world.b)]
    ids = [r["id"] for r in rows]
    before = world.admin.execute(
        "SELECT id, status, next_run_at FROM drive_outputs WHERE id = ANY(%s)", (ids,)
    ).fetchall()
    world.admin.execute(
        "UPDATE drive_outputs SET status = 'creating', next_run_at = now() - interval '1 minute'"
        " WHERE id = ANY(%s)",
        (ids,),
    )
    try:
        seen = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(world.conns["deliver"], tenant) as conn:
                cursor = conn.execute("SELECT * FROM intake_drive_outputs_due(1000)")
                names = [c.name for c in cursor.description or []]
                if names != ["tenant_id", "output_id"]:
                    problems.append(f"returns columns {names}")
                found = {(r[0], r[1]) for r in cursor.fetchall()}
                seen.add(frozenset(f for f in found if f[1] in ids))
        if seen != {frozenset({(world.a, ids[0]), (world.b, ids[1])})}:
            problems.append(f"due list depends on the tenant set or misses rows: {seen}")
    finally:
        for row in before:
            world.admin.execute(
                "UPDATE drive_outputs SET status = %s, next_run_at = %s WHERE id = %s",
                (row["status"], row["next_run_at"], row["id"]),
            )
    return problems


# Migrations 0025 and 0040: what each backlog-age function reads, the column it ages by, the
# status that counts, and the columns it returns.
_BACKLOGS = {
    "intake_imap_due_age": ("imap_mailboxes", "next_poll_at", "active", ["due", "oldest"]),
    "intake_sheets_pending_age": ("sheet_exports", "created_at", "pending", ["pending", "oldest"]),
    "intake_drive_files_pending_age": (
        "drive_files",
        "created_at",
        "pending",
        ["pending", "oldest"],
    ),
}


def _check_backlog_age(world: World, function: str) -> list[str]:
    """Migrations 0025 and 0040 (follow-ups 197, 173, 961): the maintenance queue-age alert's
    backlog ages, across tenants by design. Only `maintenance` may call them; each returns a
    count and the oldest age, never a tenant, row or document, and the tenant set changes
    nothing."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["maintenance"]:
        problems.append(f"callers: {callers}")
    name = function.split("(", 1)[0]
    table, aged_by, status, columns = _BACKLOGS[name]
    rows = [world.rows.row(table, t) for t in (world.a, world.b)]
    ids = [r["id"] for r in rows]
    before = world.admin.execute(
        sql.SQL("SELECT id, status, {} AS aged FROM {} WHERE id = ANY(%s)").format(
            _q(aged_by), _q(table)
        ),
        (ids,),
    ).fetchall()
    # A's row has waited 2 hours, B's 3: the oldest age comes from B's, whoever asks.
    for row_id, hours in zip(ids, (2, 3), strict=True):
        world.admin.execute(
            sql.SQL(
                "UPDATE {} SET status = %s, {} = now() - make_interval(hours => %s) WHERE id = %s"
            ).format(_q(table), _q(aged_by)),
            (status, hours, row_id),
        )
    try:
        seen = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(world.conns["maintenance"], tenant) as conn:
                cursor = conn.execute(sql.SQL("SELECT * FROM {}()").format(sql.Identifier(name)))
                names = [c.name for c in cursor.description or []]
                if names != columns:
                    problems.append(f"returns columns {names}")
                [(count, oldest)] = cursor.fetchall()
                seen.add((count >= 2, oldest is not None and oldest >= timedelta(hours=3)))
        if seen != {(True, True)}:
            problems.append(f"ages depend on the tenant set or miss rows: {seen}")
    finally:
        for row in before:
            world.admin.execute(
                sql.SQL("UPDATE {} SET status = %s, {} = %s WHERE id = %s").format(
                    _q(table), _q(aged_by)
                ),
                (row["status"], row["aged"], row["id"]),
            )
    return problems


def _check_tenant_name(world: World, function: str) -> list[str]:
    """Migration 0026 (follow-up 273): the name of the tenant the caller set, nothing for no
    tenant or public-samples. Only `api` may call it; it is as wide as RLS (ADR 0017's known
    limit: the API names the tenant), never a tenant list."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    expected = {
        world.a: _tenant_name(world.a),
        world.b: _tenant_name(world.b),
        PUBLIC_SAMPLES_TENANT_ID: None,
    }
    for tenant, name in [*expected.items(), (NO_TENANT, None), ("", None)]:
        with as_tenant(world.conns["api"], tenant) as conn:
            rows = conn.execute("SELECT intake_current_tenant_name()").fetchall()
        if rows != [(name,)]:
            problems.append(f"tenant {tenant!r}: {rows}")
    return problems


# -- migration 0033 (follow-ups 174, 319, 168) -----------------------------------------------


@contextmanager
def _drive_revokes_queued(world: World, live: UUID | None = None) -> Iterator[list[UUID]]:
    """A's and B's Drive connections disconnected two days ago with a revoke pending and due
    (its stored deadline a day after the disconnect, no poller holding it), except `live`'s,
    left active; restored afterwards. Yields the connection IDs, A's then B's."""
    rows = [world.rows.row("drive_connections", t) for t in (world.a, world.b)]
    ids = [r["id"] for r in rows]
    before = world.admin.execute(
        "SELECT id, status, disconnected_at, revoke_status, revoke_deadline_at, next_poll_at,"
        " poll_lease, last_error_class FROM drive_connections WHERE id = ANY(%s)",
        (ids,),
    ).fetchall()
    for row in rows:
        if row["tenant_id"] == live:
            world.admin.execute(
                "UPDATE drive_connections SET status = 'active', disconnected_at = NULL,"
                " revoke_status = NULL, revoke_deadline_at = NULL WHERE id = %s",
                (row["id"],),
            )
        else:
            world.admin.execute(
                "UPDATE drive_connections SET status = 'disconnected',"
                " disconnected_at = now() - interval '2 days', revoke_status = 'pending',"
                " revoke_deadline_at = now() - interval '1 day',"
                " next_poll_at = now() - interval '1 minute', poll_lease = NULL WHERE id = %s",
                (row["id"],),
            )
    try:
        yield ids
    finally:
        for row in before:
            world.admin.execute(
                "UPDATE drive_connections SET status = %s, disconnected_at = %s,"
                " revoke_status = %s, revoke_deadline_at = %s, next_poll_at = %s,"
                " poll_lease = %s, last_error_class = %s WHERE id = %s",
                (
                    row["status"],
                    row["disconnected_at"],
                    row["revoke_status"],
                    row["revoke_deadline_at"],
                    row["next_poll_at"],
                    row["poll_lease"],
                    row["last_error_class"],
                    row["id"],
                ),
            )


def _check_expire_drive_revokes(world: World, function: str) -> list[str]:
    """Follow-up 174: every tenant's queued Drive revokes past the deadline stored on each row
    (migration 0034), across tenants by design. Only `maintenance` may call it; it takes no
    deadline, returns tenant and connection IDs only (no token), and ends A's and B's alike
    whichever tenant is set (each call rolled back). The 600 s floor is a CHECK on the column,
    tested in test_drive_revoke_deadline."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["maintenance"]:
        problems.append(f"callers: {callers}")
    with _drive_revokes_queued(world) as ids:
        expected = {(world.a, ids[0]), (world.b, ids[1])}
        seen = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(world.conns["maintenance"], tenant) as conn:
                cursor = conn.execute("SELECT * FROM intake_expire_drive_revokes()")
                names = [c.name for c in cursor.description or []]
                if names != ["tenant_id", "connection_id"]:
                    problems.append(f"returns columns {names}")
                seen.add(frozenset((r[0], r[1]) for r in cursor.fetchall() if r[1] in ids))
        if seen != {frozenset(expected)}:
            problems.append(f"expired set depends on the tenant set or misses rows: {seen}")
        left = world.admin.execute(
            "SELECT count(*) AS n FROM drive_connections"
            " WHERE id = ANY(%s) AND revoke_status = 'pending'",
            (ids,),
        ).fetchone()
        if left is None or left["n"] != 2:
            problems.append("a rolled-back expiry was kept")
    return problems


def _check_drive_shares_grant(world: World, function: str) -> list[str]:
    """Follow-up 168: whether the caller's own tenant has a live Drive connection, a boolean
    only. Only `deliver` may call it; another tenant's live connection never answers for the
    caller's, and with no tenant it refuses rather than say "no"."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["deliver"]:
        problems.append(f"callers: {callers}")
    with _drive_revokes_queued(world, live=world.b):  # A disconnected, B live
        for tenant, expected in ((world.a, False), (world.b, True)):
            with as_tenant(world.conns["deliver"], tenant) as conn:
                rows = conn.execute("SELECT intake_drive_shares_grant()").fetchall()
            if rows != [(expected,)]:
                problems.append(f"under {tenant}: {rows}, expected {expected}")
        with as_tenant(world.conns["deliver"], NO_TENANT) as conn:
            try:
                conn.execute("SELECT intake_drive_shares_grant()")
                problems.append("answered with no tenant set")
            except errors.InsufficientPrivilege:
                pass
    return problems


def _check_prune_swept_objects(world: World, function: str) -> list[str]:
    """Follow-up 319: every tenant's `swept_objects` records past the keep, across tenants by
    design. Only `maintenance` may call it; it returns a count only, deletes A's and B's old
    records whichever tenant is set (each call committed, then checked), keeps a record inside
    the guard window, and refuses a keep under it."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["maintenance"]:
        problems.append(f"callers: {callers}")
    young = [world.rows.row("swept_objects", t) for t in (world.a, world.b)]
    young_keys = [(r["tenant_id"], r["bucket"], r["blob_key"]) for r in young]
    swept_at = {
        (r["tenant_id"], r["bucket"], r["blob_key"]): r["swept_at"]
        for r in world.admin.execute(
            "SELECT tenant_id, bucket, blob_key, swept_at FROM swept_objects"
            " WHERE (tenant_id, bucket, blob_key) IN ((%s, %s, %s), (%s, %s, %s))",
            [v for key in young_keys for v in key],
        ).fetchall()
    }
    made: list[str] = []
    conn = world.conns["maintenance"]
    try:
        for tenant in (world.a, world.b, NO_TENANT):
            keys = []
            for owner in (world.a, world.b):
                key = f"{owner}/matrix-{uuid4().hex}"
                world.admin.execute(
                    "INSERT INTO swept_objects (tenant_id, bucket, blob_key, swept_at)"
                    " VALUES (%s, 'uploads', %s, now() - interval '1 hour')",
                    (owner, key),
                )
                keys.append(key)
            made += keys
            world.admin.execute(
                "UPDATE swept_objects SET swept_at = now() WHERE (tenant_id, bucket, blob_key)"
                " IN ((%s, %s, %s), (%s, %s, %s))",
                [v for r in young for v in (r["tenant_id"], r["bucket"], r["blob_key"])],
            )
            if tenant is not NO_TENANT:
                conn.execute(SET_TENANT, (str(tenant),))
            cursor = conn.execute("SELECT * FROM intake_prune_swept_objects(600)")
            names = [c.name for c in cursor.description or []]
            if names != ["intake_prune_swept_objects"]:
                problems.append(f"returns columns {names}")
            conn.commit()
            left = world.admin.execute(
                "SELECT count(*) AS n FROM swept_objects WHERE blob_key = ANY(%s)", (keys,)
            ).fetchone()
            if left is None or left["n"] != 0:
                problems.append(f"under {tenant}: old records kept")
            kept = world.admin.execute(
                "SELECT count(*) AS n FROM swept_objects WHERE blob_key = ANY(%s)",
                ([r["blob_key"] for r in young],),
            ).fetchone()
            if kept is None or kept["n"] != 2:
                problems.append(f"under {tenant}: a record inside the window was deleted")
        try:
            conn.execute("SELECT intake_prune_swept_objects(299)")
            problems.append("a keep under the guard window ran")
        except errors.InvalidParameterValue:
            pass
    finally:
        conn.rollback()
        world.admin.execute("DELETE FROM swept_objects WHERE blob_key = ANY(%s)", (made,))
        for (owner, bucket, blob_key), at in swept_at.items():
            world.admin.execute(
                "UPDATE swept_objects SET swept_at = %s"
                " WHERE tenant_id = %s AND bucket = %s AND blob_key = %s",
                (at, owner, bucket, blob_key),
            )
    return problems


def _check_sheets_queue_revoke(world: World, function: str) -> list[str]:
    """Follow-up 168: moves the caller's own tenant's Sheets token into a pending revoke and
    deletes its own target. Only `api` may call it; it refuses no tenant and public-samples,
    and under A it names A's target and queues A's revoke, never B's (each call rolled back)."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    call = "SELECT * FROM intake_sheets_queue_revoke()"
    targets = {t: world.rows.row("sheets_targets", t)["id"] for t in (world.a, world.b)}
    world.rows.row("sheets_tokens", world.a)
    world.rows.row("sheets_tokens", world.b)
    for role in callers:
        problems += _refused_without_a_real_tenant(world, role, call, ())
        for tenant in (world.a, world.b):
            with as_tenant(world.conns[role], tenant) as conn:
                cursor = conn.execute(call)
                names = [c.name for c in cursor.description or []]
                if names != ["target_id", "revoke_id"]:
                    problems.append(f"returns columns {names}")
                rows = cursor.fetchall()
                if len(rows) != 1 or rows[0][0] != targets[tenant] or rows[0][1] is None:
                    problems.append(f"{role} under {tenant}: {rows}")
                    continue
                owner = conn.execute(
                    "SELECT tenant_id FROM sheets_revokes WHERE id = %s", (rows[0][1],)
                ).fetchall()
                if owner != [(tenant,)]:
                    problems.append(f"{role} under {tenant}: the revoke is {owner}")
                gone = conn.execute(
                    "SELECT count(*) FROM sheets_targets WHERE id = %s", (targets[tenant],)
                ).fetchone()
                if gone != (0,):
                    problems.append(f"{role} under {tenant}: its target was kept")
    left = world.admin.execute(
        "SELECT count(*) AS n FROM sheets_targets WHERE id = ANY(%s)", (list(targets.values()),)
    ).fetchone()
    if left is None or left["n"] != 2:
        problems.append("a rolled-back disconnect deleted a target")
    return problems


def _check_sheets_revokes_due(world: World, function: str) -> list[str]:
    """Follow-up 168: the exporter's list of due revokes, across tenants by design (as
    `intake_sheets_due`). Only `deliver` may call it; it returns tenant and revoke IDs only (no
    token), and the tenant set changes nothing."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["deliver"]:
        problems.append(f"callers: {callers}")
    rows = [world.rows.row("sheets_revokes", t) for t in (world.a, world.b)]
    ids = [r["id"] for r in rows]
    before = world.admin.execute(
        "SELECT id, next_run_at FROM sheets_revokes WHERE id = ANY(%s)", (ids,)
    ).fetchall()
    world.admin.execute(
        "UPDATE sheets_revokes SET next_run_at = now() - interval '1 minute' WHERE id = ANY(%s)",
        (ids,),
    )
    try:
        seen = set()
        for tenant in (world.a, world.b, NO_TENANT):
            with as_tenant(world.conns["deliver"], tenant) as conn:
                cursor = conn.execute("SELECT * FROM intake_sheets_revokes_due(1000)")
                names = [c.name for c in cursor.description or []]
                if names != ["tenant_id", "revoke_id"]:
                    problems.append(f"returns columns {names}")
                seen.add(frozenset((r[0], r[1]) for r in cursor.fetchall() if r[1] in ids))
        if seen != {frozenset({(world.a, ids[0]), (world.b, ids[1])})}:
            problems.append(f"due list depends on the tenant set or misses rows: {seen}")
    finally:
        for row in before:
            world.admin.execute(
                "UPDATE sheets_revokes SET next_run_at = %s WHERE id = %s",
                (row["next_run_at"], row["id"]),
            )
    return problems


def _check_sheets_claim_revoke(world: World, function: str) -> list[str]:
    """Follow-up 168: leases one due revoke of the caller's own tenant and hands over its token.
    Only `deliver` may call it; under A, B's revoke gives nothing (no token), with no tenant it
    refuses, and B's own claim is the positive control (each call rolled back)."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["deliver"]:
        problems.append(f"callers: {callers}")
    revoke = world.rows.row("sheets_revokes", world.b)
    call = "SELECT * FROM intake_sheets_claim_revoke(%s, 60)"
    before = world.admin.execute(
        "SELECT next_run_at FROM sheets_revokes WHERE id = %s", (revoke["id"],)
    ).fetchone()
    world.admin.execute(
        "UPDATE sheets_revokes SET next_run_at = now() - interval '1 minute' WHERE id = %s",
        (revoke["id"],),
    )
    try:
        for role in callers:
            with as_tenant(world.conns[role], world.a) as conn:
                rows = conn.execute(call, (revoke["id"],)).fetchall()
                if rows:
                    problems.append(f"{role}: claimed B's revoke under A")
            with as_tenant(world.conns[role], NO_TENANT) as conn:
                try:
                    conn.execute(call, (revoke["id"],))
                    problems.append(f"{role}: claimed with no tenant set")
                except errors.InsufficientPrivilege:
                    pass
            with as_tenant(world.conns[role], world.b) as conn:  # the positive control
                rows = conn.execute(call, (revoke["id"],)).fetchall()
                if len(rows) != 1 or rows[0][1] != revoke["refresh_token"]:
                    problems.append(f"{role}: B's own claim gave {len(rows)} row(s)")
    finally:
        assert before is not None
        world.admin.execute(
            "UPDATE sheets_revokes SET next_run_at = %s WHERE id = %s",
            (before["next_run_at"], revoke["id"]),
        )
    return problems


def _check_sheets_supersede_revokes(world: World, function: str) -> list[str]:
    """Follow-up 168: a reconnect ends the caller's own tenant's pending revokes. Only `api` may
    call it; it refuses no tenant and public-samples, and the counts say it ends A's one revoke
    under A and B's two under B, never the other tenant's (each call rolled back)."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    world.rows.row("sheets_revokes", world.a)
    world.rows.row("sheets_revokes", world.b)
    extra = world.admin.execute(
        "INSERT INTO sheets_revokes (tenant_id, refresh_token)"
        " VALUES (%s, 'synthetic-matrix-token') RETURNING id",
        (world.b,),
    ).fetchone()
    assert extra is not None
    call = "SELECT * FROM intake_sheets_supersede_revokes()"
    try:
        expected = {
            t: world.admin.execute(
                "SELECT count(*) AS n FROM sheets_revokes WHERE tenant_id = %s"
                " AND status = 'pending'",
                (t,),
            ).fetchone()["n"]
            for t in (world.a, world.b)
        }
        if expected[world.a] == expected[world.b]:
            problems.append(f"the arrangement can't tell the tenants apart: {expected}")
        for role in callers:
            problems += _refused_without_a_real_tenant(world, role, call, ())
            for tenant in (world.a, world.b):
                with as_tenant(world.conns[role], tenant) as conn:
                    cursor = conn.execute(call)
                    names = [c.name for c in cursor.description or []]
                    if names != ["superseded", "in_flight"]:
                        problems.append(f"returns columns {names}")
                    rows = cursor.fetchall()
                if rows != [(expected[tenant], 0)]:
                    problems.append(f"{role} under {tenant}: {rows}, expected {expected[tenant]}")
    finally:
        world.admin.execute("DELETE FROM sheets_revokes WHERE id = %s", (extra["id"],))
    return problems


def _check_prune_sheets_revokes(world: World, function: str) -> list[str]:
    """Migration 0034 (follow-up 168): finished Sheets revokes past the keep window, across
    tenants by design. Only `maintenance` may call it; it returns a count only, the tenant set
    changes nothing (two other tenants' old revokes go whether A, B or no tenant is set), and
    each tenant's newest revoke stays. Review M1: under each tenant set, a pending revoke and
    one inside the window survive though neither is its tenant's newest. Fresh tenants: A's and
    B's synthesised revokes are newer than any arranged here."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["maintenance"]:
        problems.append(f"callers: {callers}")
    insert = (
        "INSERT INTO sheets_revokes (tenant_id, status, created_at, finished_at)"
        " VALUES (%s, 'revoked', now() - make_interval(days => %s),"
        " now() - make_interval(days => %s)) RETURNING id"
    )
    insert_pending = (
        "INSERT INTO sheets_revokes (tenant_id, refresh_token, created_at)"
        " VALUES (%s, 'synthetic-matrix-token', now() - interval '70 days') RETURNING id"
    )
    made: list[UUID] = []
    owners = (world.new_tenant(), world.new_tenant())
    try:
        for tenant in (world.a, world.b, NO_TENANT):
            old, newest, survivors = [], [], []
            for owner in owners:
                for created, finished, into in (
                    (60, 60, old),
                    (50, 10, survivors),
                    (40, 40, newest),
                ):
                    row = world.admin.execute(insert, (owner, created, finished)).fetchone()
                    assert row is not None
                    into.append(row["id"])
                row = world.admin.execute(insert_pending, (owner,)).fetchone()
                assert row is not None
                survivors.append(row["id"])
            made += old + newest + survivors
            conn = world.conns["maintenance"]
            if tenant is not NO_TENANT:
                conn.execute(SET_TENANT, (str(tenant),))
            cursor = conn.execute("SELECT * FROM intake_prune_sheets_revokes(2592000, 10000)")
            names = [c.name for c in cursor.description or []]
            if names != ["intake_prune_sheets_revokes"]:
                problems.append(f"returns columns {names}")
            conn.commit()
            arranged = old + newest + survivors
            left = {
                r["id"]
                for r in world.admin.execute(
                    "SELECT id FROM sheets_revokes WHERE id = ANY(%s)", (arranged,)
                ).fetchall()
            }
            if left != set(newest + survivors):
                problems.append(f"under {tenant}: kept {len(left)} of {len(arranged)}")
    finally:
        world.conns["maintenance"].rollback()
        world.admin.execute("DELETE FROM sheets_revokes WHERE id = ANY(%s)", (made,))
    return problems


def _check_enqueue_export(world: World, function: str) -> list[str]:
    """Migration 0035 (6.6, ADR 0026): only `api` may call it; it enqueues only a queued export
    of the tenant the caller set, and refuses with no tenant set and for public-samples."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    a_export = world.rows.row("exports", world.a)
    b_export = world.rows.row("exports", world.b)
    if a_export["status"] != "queued":
        problems.append(f"the matrix's export row is {a_export['status']}, not queued")
    conn = world.conns["api"]
    call = "SELECT intake_enqueue_export(%s)"
    with as_tenant(conn, world.a):
        try:
            conn.execute(call, (b_export["id"],))
            problems.append("enqueued B's export under A")
        except errors.NoDataFound:
            pass
    for tenant, what in (
        (NO_TENANT, "no tenant set"),
        (PUBLIC_SAMPLES_TENANT_ID, "public-samples"),
    ):
        with as_tenant(conn, tenant):
            try:
                conn.execute(call, (a_export["id"],))
                problems.append(f"enqueued with {what}")
            except errors.InsufficientPrivilege:
                pass
    with as_tenant(conn, world.a):  # the positive control, rolled back
        row = conn.execute(call, (a_export["id"],)).fetchone()
        if row is None or row[0] is None:
            problems.append("A's own export was not enqueued")
    return problems


def _check_end_stalled_export(world: World, function: str) -> list[str]:
    """Migrations 0038 and 0040 (follow-ups 962, 961): only `maintenance` may call it; it
    changes only an export of the tenant the caller set whose own job is `doing`, and refuses
    with no tenant."""
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["maintenance"]:
        problems.append(f"callers: {callers}")
    b_export = world.rows.row("exports", world.b)
    job = world.admin.execute(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status)"
        " VALUES ('export', 'intake.export', %s, 'todo') RETURNING id",
        (Jsonb({"tenant_id": str(world.b), "export_id": str(b_export["id"])}),),
    ).fetchone()
    assert job is not None
    world.admin.execute(
        "UPDATE procrastinate_jobs SET status = 'doing' WHERE id = %s", (job["id"],)
    )
    conn = world.conns["maintenance"]
    call = "SELECT intake_end_stalled_export(%s)"
    try:
        with as_tenant(conn, world.a):
            row = conn.execute(call, (b_export["id"],)).fetchone()
            if row != ("no_job",):
                problems.append(f"B's export under A: {row}")
        with as_tenant(conn, NO_TENANT):
            try:
                conn.execute(call, (b_export["id"],))
                problems.append("ran with no tenant set")
            except errors.InsufficientPrivilege:
                pass
        with as_tenant(conn, world.b):  # the positive control, rolled back
            row = conn.execute(call, (b_export["id"],)).fetchone()
            if row != ("failed",):
                problems.append(f"B's own stalled export: {row}")
        after = world.admin.execute(
            "SELECT status FROM exports WHERE id = %s", (b_export["id"],)
        ).fetchone()
        if after is None or after["status"] != b_export["status"]:
            problems.append(f"B's export changed outside a rolled-back call: {after}")
    finally:
        world.admin.execute("DELETE FROM procrastinate_jobs WHERE id = %s", (job["id"],))
    return problems


def _check_rearm(world: World, function: str) -> list[str]:
    """Migration 0039 (follow-up 968): only `api` may call it; it sets `dead` rows of one of the
    caller's own targets `pending`, no other status, and refuses with no tenant set."""
    table, column = {
        "intake_rearm_sheet_exports": ("sheet_exports", "target_id"),
        "intake_rearm_drive_files": ("drive_files", "output_id"),
    }[function.partition("(")[0]]
    problems = []
    callers = [r for r in SERVICE_ROLES if _can_execute(world, r, function)]
    if callers != ["api"]:
        problems.append(f"callers: {callers}")
    row = world.rows.row(table, world.b)
    conn = world.conns["api"]
    call = f"SELECT {function.partition('(')[0]}(%s)"
    set_status = f"UPDATE {table} SET status = %s WHERE id = %s"  # noqa: S608 (fixed names)
    read_status = f"SELECT status FROM {table} WHERE id = %s"  # noqa: S608

    def called(tenant: Any) -> Any:
        with as_tenant(conn, tenant):  # rolled back
            found = conn.execute(call, (row[column],)).fetchone()
            now = conn.execute(read_status, (row["id"],)).fetchone()
        return found, now

    try:
        world.admin.execute(set_status, ("dead", row["id"]))
        if (got := called(world.a)) != ((0,), None):
            problems.append(f"B's dead row under A: {got}")
        if (got := called(world.b)) != ((1,), ("pending",)):
            problems.append(f"B's own dead row: {got}")
        try:
            called(NO_TENANT)
            problems.append("ran with no tenant set")
        except errors.InsufficientPrivilege:
            pass
        world.admin.execute(set_status, ("pending", row["id"]))
        if (got := called(world.b)) != ((0,), ("pending",)):
            problems.append(f"a pending row: {got}")
        with as_tenant(conn, world.b):
            try:  # what the grant used to allow
                conn.execute(set_status, ("exported", row["id"]))
                problems.append("api still writes the status directly")
            except errors.InsufficientPrivilege:
                pass
    finally:
        world.admin.execute(set_status, (row["status"], row["id"]))
    return problems


DEFINER_CHECKS: dict[str, Callable[[World, str], list[str]]] = {
    "intake_end_stalled_export": _check_end_stalled_export,  # migration 0038
    "intake_enqueue_export": _check_enqueue_export,  # migration 0035
    "intake_rearm_sheet_exports": _check_rearm,  # migration 0039
    "intake_rearm_drive_files": _check_rearm,  # migration 0039
    "intake_current_tenant_name": _check_tenant_name,  # migration 0026
    "intake_enqueue_stage": _check_enqueue,
    "intake_model_spend_today": _check_spend,
    "intake_retry_public_sample": _check_retry_public_sample,  # migration 0016
    "intake_reparse_public_sample": _check_reparse_public_sample,  # migration 0028
    "intake_cancel_superseded_jobs": _check_cancel_superseded,  # migration 0017
    "intake_release_idempotency_key": _check_release_key,  # migration 0017
    "intake_drive_due": _check_drive_due,  # migration 0019
    "intake_sheets_due": _check_sheets_due,  # migration 0021
    "intake_drive_outputs_due": _check_drive_outputs_due,  # migration 0036
    "intake_reserve_model_spend": _check_spend_holds,  # migration 0022
    "intake_settle_model_spend": _check_spend_holds,  # migration 0022
    "intake_imap_due_age": _check_backlog_age,  # migration 0025
    "intake_sheets_pending_age": _check_backlog_age,  # migration 0025
    "intake_drive_files_pending_age": _check_backlog_age,  # migration 0040
    "intake_expire_drive_revokes": _check_expire_drive_revokes,  # migration 0033
    "intake_drive_shares_grant": _check_drive_shares_grant,  # migration 0033
    "intake_prune_swept_objects": _check_prune_swept_objects,  # migration 0033
    "intake_sheets_queue_revoke": _check_sheets_queue_revoke,  # migration 0033
    "intake_sheets_revokes_due": _check_sheets_revokes_due,  # migration 0033
    "intake_sheets_claim_revoke": _check_sheets_claim_revoke,  # migration 0033
    "intake_sheets_supersede_revokes": _check_sheets_supersede_revokes,  # migration 0033
    "intake_prune_sheets_revokes": _check_prune_sheets_revokes,  # migration 0034
}


def test_definer_functions_refuse_or_scope_cross_tenant_input(world: World) -> None:
    definers = world.admin.execute(
        "SELECT p.oid::regprocedure::text AS signature, p.proname AS name FROM pg_proc p"
        " WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef ORDER BY 1"
    ).fetchall()
    unchecked = [d["signature"] for d in definers if d["name"] not in DEFINER_CHECKS]
    assert unchecked == [], "a new SECURITY DEFINER function: add its cross-tenant check here"
    problems = []
    for d in definers:
        problems += DEFINER_CHECKS[d["name"]](world, d["signature"])
    assert problems == []


# -- known gaps, written as passing tests that show what they expose ------------------------


def test_known_limit_a_role_can_set_any_tenant_and_reach_its_rows(world: World) -> None:
    """KNOWN, ACCEPTED LIMIT (ADR 0017, outcome of 1.3), not a fix: `app.tenant_id` is a setting
    the service chooses, so RLS stops a buggy query from crossing tenants, not a process that can
    run SQL as a service role. Any such process names tenant B and gets everything its grants
    allow on B: every SELECT below succeeds, and so does enqueueing B's documents. Follow-up 65
    proposes the fix. If this test starts failing, the limit was closed: update ADR 0017."""
    exposed = []
    for role, table in _matrix(world, "SELECT"):
        conn = world.conns[role]
        with as_tenant(conn, world.b):
            count = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(_q(table))).fetchone()
        assert count == (world.count(table, world.b),), (role, table)
        exposed.append((role, table))
    assert set(exposed) == set(_matrix(world, "SELECT"))  # the whole read surface, every tenant
    b_doc = world.rows.row("documents", world.b)
    with as_tenant(world.conns["api"], world.b) as conn:
        job = conn.execute(
            "SELECT intake_enqueue_stage('parse', %s, %s)", (b_doc["id"], b_doc["generation"])
        ).fetchone()
    assert job is not None and job[0] is not None


def test_api_never_reaches_public_samples(world: World) -> None:
    """Follow-up 65, closed by migration 0009: `api` can set the public-samples tenant (ADR 0017's
    known limit), but a restrictive policy on every tenant table and a check in the enqueue
    definer refuse it: it sees no rows, changes none and can't enqueue their stages. Creating
    documents there stays refused to everyone but `importer`."""
    sample = world.rows.row("documents", PUBLIC_SAMPLES_TENANT_ID)
    api = world.conns["api"]
    for name in world.catalog.rls_tables:
        policies = api.execute(
            "SELECT count(*) FROM pg_policies WHERE tablename = %s"
            " AND policyname = 'api_not_public_samples' AND permissive = 'RESTRICTIVE'",
            (name,),
        ).fetchone()
        assert policies == (1,), f"{name} lacks the api_not_public_samples policy"
    with as_tenant(api, PUBLIC_SAMPLES_TENANT_ID):
        for name in world.catalog.rls_tables:
            if not api.execute(
                "SELECT has_table_privilege('api', %s, 'SELECT')", (name,)
            ).fetchone()[0]:
                continue
            seen = api.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(name)))
            assert seen.fetchone() == (0,), name
        bumped = api.execute(
            "UPDATE documents SET generation = generation + 1 WHERE id = %s", (sample["id"],)
        )
        assert bumped.rowcount == 0
    with as_tenant(api, PUBLIC_SAMPLES_TENANT_ID), pytest.raises(errors.InsufficientPrivilege):
        api.execute(
            "SELECT intake_enqueue_stage('extract', %s, %s)", (sample["id"], sample["generation"])
        )
    # Other roles keep their access: the importer still reads its own documents.
    importer = world.conns["importer"]
    with as_tenant(importer, PUBLIC_SAMPLES_TENANT_ID):
        seen = importer.execute("SELECT count(*) FROM documents WHERE id = %s", (sample["id"],))
        assert seen.fetchone() == (1,)
    new = world.rows.spec("documents", PUBLIC_SAMPLES_TENANT_ID)
    for role, table in _matrix(world, "INSERT"):
        if table != "documents":
            continue
        outcome = _refused(
            world.conns[role], PUBLIC_SAMPLES_TENANT_ID, _insert(table, new), list(new.values())
        )
        if role == "importer":
            assert outcome != "", "importer must be able to create public samples"
        else:
            assert outcome == "", (role, outcome)


EXPORTER_TABLES = {
    "documents",
    "deliveries",
    "stage_runs",
    "extraction_runs",
    "validation_results",
    "review_tasks",
    "review_edits",
}


def test_the_exporter_reads_public_samples_only_and_writes_nothing(world: World, db: Db) -> None:
    """Migration 0026 (follow-up 123): `exporter` is not in the matrix's roles, since it sees no
    row of an ordinary tenant at all. It holds SELECT and nothing else, only on the tables the
    export reads, each with the restrictive public-samples policy: under tenant A or B it sees
    nothing, under public-samples it sees that tenant's rows, and every write is refused."""
    held = world.admin.execute(
        "SELECT table_name, privilege_type FROM information_schema.table_privileges"
        " WHERE grantee = 'exporter' AND table_schema = 'public'"
        " UNION SELECT table_name, privilege_type FROM information_schema.column_privileges"
        " WHERE grantee = 'exporter' AND table_schema = 'public'"
    ).fetchall()
    rls_held = {(r["table_name"], r["privilege_type"]) for r in held}
    rls_held = {(t, p) for t, p in rls_held if t in world.catalog.rls_tables}
    assert rls_held == {(t, "SELECT") for t in EXPORTER_TABLES}
    others = {(r["table_name"], r["privilege_type"]) for r in held} - rls_held
    assert others == {("provider_pauses", "SELECT")}  # provider health, a global table
    for table in EXPORTER_TABLES:
        policies = world.admin.execute(
            "SELECT count(*) AS n FROM pg_policies WHERE tablename = %s AND roles = '{exporter}'"
            " AND policyname = 'exporter_public_samples_only' AND permissive = 'RESTRICTIVE'"
            " AND cmd = 'SELECT'",
            (table,),
        ).fetchone()
        assert policies is not None and policies["n"] == 1, table
    sample = world.rows.row("documents", PUBLIC_SAMPLES_TENANT_ID)
    with psycopg.connect(libpq_dsn(db.url("exporter"))) as conn:
        role = conn.execute(
            "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        conn.rollback()
        assert role == ("exporter", False, False)
        for table in EXPORTER_TABLES:
            for tenant in (world.a, world.b, NO_TENANT):
                with as_tenant(conn, tenant):
                    seen = conn.execute(
                        sql.SQL("SELECT count(tenant_id) FROM {}").format(_q(table))
                    ).fetchone()
                assert seen == (0,), (table, tenant)
        with as_tenant(conn, PUBLIC_SAMPLES_TENANT_ID):
            seen = conn.execute("SELECT count(*) FROM documents WHERE id = %s", (sample["id"],))
            assert seen.fetchone() == (1,)
        for statement in (
            "UPDATE documents SET position = position",
            "DELETE FROM documents",
            "INSERT INTO stage_runs (tenant_id) VALUES (gen_random_uuid())",
            "SELECT count(*) FROM tenants",
            "SELECT count(*) FROM artefacts",
            "SELECT count(*) FROM api_keys",
            "SELECT object_key FROM documents",
        ):
            with (
                as_tenant(conn, PUBLIC_SAMPLES_TENANT_ID),
                pytest.raises(errors.InsufficientPrivilege),
            ):
                conn.execute(statement)


# -- tenant foreign keys (follow-up 42, closed by migration 0011) ---------------------------


def _keys_between_tenant_tables(world: World) -> list[tuple[str, list[str], str, list[str]]]:
    return [
        (name, local, referenced, ref_columns)
        for name, table in world.catalog.rls_tables.items()
        for local, referenced, ref_columns in table.foreign_keys
        if referenced in world.catalog.rls_tables
    ]


def test_every_foreign_key_between_tenant_tables_includes_the_tenant(world: World) -> None:
    """A foreign key checks its parent with RLS off, so between tenant tables it must pair
    `tenant_id` with the parent's `tenant_id`: else a row can link to another tenant's row.
    Found from the catalog, so a key added later is covered."""
    single = [
        (name, local, referenced)
        for name, local, referenced, ref_columns in _keys_between_tenant_tables(world)
        if dict(zip(local, ref_columns, strict=True)).get("tenant_id") != "tenant_id"
    ]
    assert single == []
    composite = {
        (name, column)
        for name, local, _, _ in _keys_between_tenant_tables(world)
        for column in local
        if column != "tenant_id"
    }
    assert composite >= FOLLOW_UP_42


def test_the_database_refuses_a_link_to_another_tenants_row(world: World) -> None:
    """For every foreign key between tenant tables that a service can write: as the writing
    role, a row naming its own tenant's parent is accepted (the control), and the same row
    naming another tenant's parent is refused with a foreign-key violation on that key."""
    refused = set()
    skipped = []
    for name, local, referenced, ref_columns in _keys_between_tenant_tables(world):
        writer = next((r for r, t in _matrix(world, "INSERT") if t == name), None)
        linked = [(c, r) for c, r in zip(local, ref_columns, strict=True) if c != "tenant_id"]
        if writer is None:
            skipped.append(f"{name}.{[c for c, _ in linked]}: no writer")
            continue
        # Two fresh tenants: one with the row's parents but not the row, the other with a
        # parent of its own, so no unique key is in the way.
        tenant, other = world.new_tenant(), world.new_tenant()
        values = world.rows.detached_spec(name, tenant)
        own = world.rows.row(referenced, tenant)
        theirs = world.rows.row(referenced, other)
        conn = world.conns[writer]
        values.update({c: own[r] for c, r in linked})
        with as_tenant(conn, tenant):
            conn.execute(_insert(name, values), list(values.values()))  # the control
        values.update({c: theirs[r] for c, r in linked})
        with as_tenant(conn, tenant), pytest.raises(errors.ForeignKeyViolation) as caught:
            conn.execute(_insert(name, values), list(values.values()))
        # The key that refused it: the detail hides the values from a role that can't read them.
        key = world.admin.execute(
            "SELECT ARRAY(SELECT a.attname::text FROM unnest(c.conkey) WITH ORDINALITY k(n, i)"
            " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.n ORDER BY k.i)"
            " AS columns FROM pg_constraint c WHERE c.conrelid = %s::regclass AND c.conname = %s",
            (name, caught.value.diag.constraint_name),
        ).fetchone()
        assert key is not None and key["columns"] == local, (name, local, key)
        refused.update((name, c) for c, _ in linked)
    print(f"\nlinks to another tenant's row refused: {sorted(refused)}")
    if skipped:
        print(f"not tried: {skipped}")
    assert refused >= FOLLOW_UP_42, (refused, skipped)


def test_migration_0011_stops_on_an_existing_cross_tenant_link(db: Db) -> None:
    """On a scratch database at 0010, a row already linking to another tenant's stage run makes
    the upgrade to 0011 fail with a message naming the key, and leaves the database at 0010
    with its single-column key; without that row the upgrade succeeds."""
    scratch = f"{TEST_DATABASE}_fk42"
    admin = SecretUrl(with_database(db.admin, database=scratch))
    migrator = SecretUrl(with_database(db.url("migrator"), database=scratch))
    bootstrap(db.admin, scratch, recreate=True)
    try:
        migrate(migrator, "0010")
        with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
            a, b = uuid4(), uuid4()
            for tenant in (a, b):
                conn.execute(
                    "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
                    (tenant, f"fk42-{tenant.hex[:12]}", f"fk42 {tenant.hex[:12]}"),
                )
                conn.execute(
                    "INSERT INTO documents (tenant_id, source, filename, content_type,"
                    " size_bytes, sha256, object_key) VALUES (%s, 'upload', 'r.pdf',"
                    " 'application/pdf', 1, %s, %s)",
                    (tenant, "0" * 64, f"k/{tenant}"),
                )
                conn.execute(
                    "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt)"
                    " SELECT tenant_id, id, 1, 'extract', 1 FROM documents WHERE tenant_id = %s",
                    (tenant,),
                )
            row = conn.execute(
                "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id,"
                " provider, model_requested, input_mode, thinking, prompt_hash, schema_version,"
                " pipeline_version, outcome)"
                " SELECT d.tenant_id, d.id, 1, s.id, 'scripted', 'm', 'text', false, %s, 's',"
                " 'p', 'error' FROM documents d, stage_runs s"
                " WHERE d.tenant_id = %s AND s.tenant_id = %s RETURNING id",
                ("0" * 64, a, b),
            ).fetchone()
            assert row is not None
            with pytest.raises(
                RuntimeError, match=r"extraction_runs\.stage_run_id -> stage_runs: 1"
            ):
                migrate(migrator, "0011")
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert version == ("0010",)
            names = conn.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'extraction_runs'::regclass"
                " AND contype = 'f' ORDER BY conname"
            ).fetchall()
            assert ("extraction_runs_stage_run_id_fkey",) in names
            forced = conn.execute(
                "SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE relname = ANY(%s)",
                (["extraction_runs", "validation_results", "review_tasks", "stage_runs"],),
            ).fetchone()
            assert forced == (True,)
            conn.execute("DELETE FROM extraction_runs WHERE id = %s", (row[0],))
            migrate(migrator, "0011")
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert version == ("0011",)
    finally:
        with psycopg.connect(libpq_dsn(db.admin), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(scratch))
            )
