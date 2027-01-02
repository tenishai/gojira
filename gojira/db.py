"""Database engine and session factory. SQLite by default, Postgres by database.url."""

import logging
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from gojira.config import Config
from gojira.models import Base

log = logging.getLogger(__name__)


def make_engine(config: Config):
    url = config.database.url
    kwargs: dict[str, Any] = {}
    if url.startswith("sqlite"):
        # FastAPI handlers may touch the session from different threads
        kwargs["connect_args"] = {"check_same_thread": False}
    elif url.startswith("postgresql"):
        # Every timestamp column holds UTC with no zone. A session in another
        # zone would shift each one on the way in, so the session is pinned,
        # keeping whatever options the URL already carries.
        options = make_url(url).query.get("options", "")
        kwargs["connect_args"] = {"options": f"{options} -c timezone=UTC".strip()}
        # A managed database closes idle connections; find out before a request does.
        kwargs["pool_pre_ping"] = True
    log.debug("creating engine for %s", url.split("://")[0])
    return create_engine(url, **kwargs)


def make_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine) -> None:
    """Create all tables. Idempotent.

    create_all only creates tables that don't exist yet — it never alters an
    existing table's columns, so a DB provisioned before a column was added
    to models.py would otherwise 500 on the first query that touches it. This
    is a lightweight, dialect-agnostic (SQLite + Postgres) backfill for that
    case; add a line here whenever a column is added to an existing table.
    """
    Base.metadata.create_all(engine)
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("apps")}
    if "auto_merge_setup_pr" not in cols:
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE apps ADD COLUMN auto_merge_setup_pr BOOLEAN NOT NULL DEFAULT FALSE"
            ))
        log.info("migrated apps table: added auto_merge_setup_pr")
    if "handed_over" not in cols:
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE apps ADD COLUMN handed_over BOOLEAN NOT NULL DEFAULT FALSE"
            ))
        log.info("migrated apps table: added handed_over")
    if "run_identity_json" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE apps ADD COLUMN run_identity_json TEXT"))
        log.info("migrated apps table: added run_identity_json")
    if "setup_seed_json" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE apps ADD COLUMN setup_seed_json TEXT"))
        log.info("migrated apps table: added setup_seed_json")
    if "contract" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE apps ADD COLUMN contract TEXT"))
        log.info("migrated apps table: added contract")
    if "base_files_json" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE apps ADD COLUMN base_files_json TEXT"))
        log.info("migrated apps table: added base_files_json")
    if not _nullable(insp, "apps", "repo_full_name"):
        _relax_repo_full_name(engine)
        log.info("migrated apps table: repo_full_name is nullable")
    cluster_cols = {c["name"] for c in insp.get_columns("clusters")}
    if "access" not in cluster_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE clusters ADD COLUMN access VARCHAR(16) NOT NULL DEFAULT 'dns'"))
        log.info("migrated clusters table: added access")
    if "autopilot" not in cluster_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE clusters ADD COLUMN autopilot BOOLEAN"))
        log.info("migrated clusters table: added autopilot")
    log.info("database initialized")


def _nullable(insp, table: str, column: str) -> bool:
    return next(c["nullable"] for c in insp.get_columns(table) if c["name"] == column)


def _relax_repo_full_name(engine) -> None:
    """An app deployed from a contract has no repository (issue #198), so the
    column that was NOT NULL since the first schema becomes nullable; the
    unique constraint on it stays (NULLs are distinct). Postgres alters the
    column in place. SQLite cannot, so the table is rebuilt from the model:
    rename, create, copy every column both have, drop. The rename must not
    rewrite the other tables' foreign keys (legacy_alter_table), and the
    PRAGMAs take effect only outside a transaction."""
    apps = Base.metadata.tables["apps"]
    if engine.dialect.name != "sqlite":
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE apps ALTER COLUMN repo_full_name DROP NOT NULL"))
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        try:
            old_cols = [c["name"] for c in inspect(conn).get_columns("apps")]
            conn.exec_driver_sql("ALTER TABLE apps RENAME TO apps_old")
            apps.create(conn)
            cols = ", ".join(c for c in old_cols if c in apps.c)
            conn.exec_driver_sql(f"INSERT INTO apps ({cols}) SELECT {cols} FROM apps_old")
            conn.exec_driver_sql("DROP TABLE apps_old")
        finally:
            conn.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
