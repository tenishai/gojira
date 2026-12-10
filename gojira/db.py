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
    cluster_cols = {c["name"] for c in insp.get_columns("clusters")}
    if "access" not in cluster_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE clusters ADD COLUMN access VARCHAR(16) NOT NULL DEFAULT 'dns'"))
        log.info("migrated clusters table: added access")
    log.info("database initialized")
