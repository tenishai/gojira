"""Copy Gojira's whole database from one database to another.

The one-time move of a running Gojira off its SQLite file and onto Postgres:

    GOJIRA_COPY_FROM=sqlite:////data/gojira.db \\
    GOJIRA_COPY_TO=postgresql://gojira:...@host/gojira \\
    python -m gojira.copy_db

The target gets its tables first, by the same step Gojira takes at boot, and
must then be empty unless ``--replace`` is given. The source is only read; it
has to carry every column this version maps, which it does once this version
has started against it. The target is written in one transaction and read back
before the commit: a copy that does not match row for row leaves the target as
it was.

``--check`` reads the source alone and reports what Postgres would refuse that
SQLite never did: a NUL byte in text, a value longer than its column, and a row
that points at a row that is gone (SQLite does not enforce references unless
asked). Values are never printed, only tables, columns and counts. A copy
refuses a source with findings; ``--drop-orphans`` leaves the pointing rows
behind and says how many.

Both URLs come from the environment and never the command line: a database URL
carries a password, and a command line is readable by every process.

Exit status: 0 copied and verified (or the check found nothing), 1 the check
found something or the copy did not verify, 2 it never started.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import String, Table, create_engine, func, insert, inspect, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from gojira.config import Config, DatabaseConfig
from gojira.db import init_db, make_engine
from gojira.models import Base

FROM_ENV = "GOJIRA_COPY_FROM"
TO_ENV = "GOJIRA_COPY_TO"
_BATCH = 500

Say = Callable[[str], None]


class CopyRefused(RuntimeError):
    """The copy did not start. The message says why, and never holds a URL."""


def _tables() -> list[Table]:
    return list(Base.metadata.sorted_tables)


def _count(conn: Connection, table: Table) -> int:
    return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _key(table: Table, row: dict[str, Any]) -> str:
    # Ordered here and not by the database: SQLite sorts text by byte and
    # Postgres by its collation.
    return repr([row[c.name] for c in table.primary_key.columns])


def _missing(conn: Connection) -> list[str]:
    """Mapped tables and columns the source does not have."""
    insp = inspect(conn)
    have = set(insp.get_table_names())
    gaps = []
    for table in _tables():
        if table.name not in have:
            gaps.append(table.name)
            continue
        columns = {c["name"] for c in insp.get_columns(table.name)}
        gaps += [f"{table.name}.{c.name}" for c in table.columns if c.name not in columns]
    return gaps


def _read(conn: Connection) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Every mapped table's rows, parents before children, with the rows that
    point at a missing parent set aside. Returns (kept rows, orphans per
    ``table.column``). A row whose parent was itself set aside goes with it."""
    kept: dict[str, list[dict[str, Any]]] = {}
    orphans: dict[str, int] = {}
    for table in _tables():
        rows = [dict(row) for row in conn.execute(select(table)).mappings()]
        for fk in sorted(table.foreign_keys, key=lambda fk: fk.parent.name):
            parents = {row[fk.column.name] for row in kept[fk.column.table.name]}
            child = fk.parent.name
            ok = [row for row in rows if row[child] is None or row[child] in parents]
            if len(ok) != len(rows):
                orphans[f"{table.name}.{child}"] = len(rows) - len(ok)
                rows = ok
        kept[table.name] = rows
    return kept, orphans


def _text_findings(conn: Connection) -> list[str]:
    """Text Postgres would refuse, one line per column. A question for a SQLite
    file only: a Postgres source refused both when the rows were written."""
    if conn.dialect.name != "sqlite":
        return []
    found = []
    for table in _tables():
        for column in table.columns:
            if not isinstance(column.type, String):
                continue
            nul = conn.execute(
                select(func.count())
                .select_from(table)
                .where(func.instr(column, func.char(0)) > 0)
            ).scalar_one()
            if nul:
                found.append(f"NUL byte: {table.name}.{column.name} in {nul} value(s)")
            if not column.type.length:
                continue
            long = conn.execute(
                select(func.count())
                .select_from(table)
                .where(func.length(column) > column.type.length)
            ).scalar_one()
            if long:
                found.append(
                    f"too long: {table.name}.{column.name} holds {long} value(s) "
                    f"over {column.type.length} characters"
                )
    return found


def _require_columns(conn: Connection) -> None:
    gaps = _missing(conn)
    if gaps:
        raise CopyRefused(
            "the source is missing "
            + ", ".join(gaps)
            + "; start this version of Gojira against it once, then run this again"
        )


def check(source: Engine, say: Say = print) -> int:
    """What the target would refuse, counted. Returns how many findings."""
    with source.connect() as conn:
        _require_columns(conn)
        mapped = {t.name for t in _tables()}
        for name in sorted(set(inspect(conn).get_table_names()) - mapped):
            say(f"note: table {name} is not one Gojira maps and is not copied")
        findings = _text_findings(conn)
        findings += [
            f"orphan: {where} points at a row that is gone in {count} row(s)"
            for where, count in _read(conn)[1].items()
        ]
    for line in findings:
        say(line)
    return len(findings)


def _reset_sequences(conn: Connection) -> None:
    """A copied id did not come from the sequence, so the sequence still starts
    at 1 and the next insert would collide with a copied row."""
    for table in _tables():
        keys = list(table.primary_key.columns)
        if len(keys) != 1 or keys[0].type.python_type is not int:
            continue
        name = keys[0].name
        conn.execute(
            text(
                f"SELECT setval(pg_get_serial_sequence('{table.name}', '{name}'), "
                f"(SELECT MAX({name}) FROM {table.name})) "
                f"WHERE (SELECT MAX({name}) FROM {table.name}) IS NOT NULL "
                f"AND pg_get_serial_sequence('{table.name}', '{name}') IS NOT NULL"
            )
        )


def copy(
    source: Engine,
    target: Engine,
    *,
    replace: bool = False,
    drop_orphans: bool = False,
    say: Say = print,
) -> bool:
    """Copy every table, then read the target back and compare it row for row.
    True when every table matches; False leaves the target as it was."""
    with source.connect() as src, target.connect() as dst:
        full = [t.name for t in _tables() if _count(dst, t)]
        if full and not replace:
            raise CopyRefused(
                "the target already holds rows in: "
                + ", ".join(full)
                + " (--replace empties it first)"
            )
        _require_columns(src)
        refused = _text_findings(src)
        if refused:
            raise CopyRefused("the target would refuse: " + "; ".join(refused))
        kept, orphans = _read(src)
        if orphans and not drop_orphans:
            raise CopyRefused(
                "the source holds rows that point at rows that are gone ("
                + ", ".join(f"{where}: {count}" for where, count in orphans.items())
                + "); --drop-orphans leaves them behind"
            )
        for where, count in orphans.items():
            say(f"left behind {count} row(s) whose {where} points at a row that is gone")
        for table in reversed(_tables()):
            if table.name in full:
                dst.execute(table.delete())
        for table in _tables():
            rows = kept[table.name]
            for start in range(0, len(rows), _BATCH):
                dst.execute(insert(table), rows[start:start + _BATCH])
            say(f"copied {table.name}: {len(rows)}")
        if dst.dialect.name == "postgresql":
            _reset_sequences(dst)
        same = True
        for table in _tables():
            wrote = sorted(kept[table.name], key=lambda row: _key(table, row))
            found = sorted(
                (dict(row) for row in dst.execute(select(table)).mappings()),
                key=lambda row: _key(table, row),
            )
            if wrote != found:
                same = False
                say(f"MISMATCH {table.name}: sent {len(wrote)} row(s), target holds {len(found)}")
        if not same:
            dst.rollback()
            say("nothing was kept: the target is as it was")
            return False
        dst.commit()
    say(f"verified {len(_tables())} tables row for row")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gojira.copy_db", description=(__doc__ or "").split("\n\n")[0]
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="read the source only and report what the target would refuse",
    )
    parser.add_argument(
        "--replace", action="store_true", help="empty a target that already holds rows"
    )
    parser.add_argument(
        "--drop-orphans",
        action="store_true",
        help="leave behind rows that point at a row that is gone",
    )
    args = parser.parse_args(argv)

    source_url = os.environ.get(FROM_ENV)
    if not source_url:
        print(f"set {FROM_ENV} to the database to read")
        return 2
    source = create_engine(source_url, poolclass=NullPool)
    try:
        if args.check:
            findings = check(source)
            print("nothing the target would refuse" if not findings else f"{findings} finding(s)")
            return 1 if findings else 0
        target_url = os.environ.get(TO_ENV)
        if not target_url:
            print(f"set {TO_ENV} to the database to write")
            return 2
        with source.connect() as conn:
            _require_columns(conn)
        # The same step Gojira takes at boot, so the target's tables are the
        # ones this version runs on and there is no second command to forget.
        target = make_engine(Config(database=DatabaseConfig(url=target_url)))
        init_db(target)
        copied = copy(source, target, replace=args.replace, drop_orphans=args.drop_orphans)
    except CopyRefused as exc:
        print(str(exc))
        return 2
    return 0 if copied else 1


if __name__ == "__main__":
    sys.exit(main())
