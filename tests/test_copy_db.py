"""The copy that moves Gojira off its SQLite file: what it promises an operator."""
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from gojira import copy_db
from gojira.db import init_db
from gojira.models import (
    AgentToken,
    App,
    Cluster,
    Environment,
    Event,
    SizingRecommendation,
    UsageProfileRow,
)


def _engine(tmp_path, name):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _fill(engine):
    with Session(engine) as s:
        cluster = Cluster(
            name="dev", gcp_project="example-project", location="us-central1",
            gke_cluster="dev", ar_repo="apps",
        )
        app = App(
            name="orders", repo_full_name="example/orders", installation_id=7,
            workload_class="standard",
        )
        s.add_all([cluster, app])
        s.flush()
        profile = UsageProfileRow(
            app_id=app.id, environment="dev", window_days=7, samples=10,
            cpu_json="{}", memory_json="{}", reported_by="agent",
            reported_at=datetime(2026, 1, 2, 14, 0, 0),
        )
        s.add_all([
            Environment(app_id=app.id, name="dev", cluster_id=cluster.id, namespace="orders"),
            AgentToken(cluster_id=cluster.id, token_sha256="a" * 64),
            Event(app_id=app.id, type="connected", payload_json='{"by": "someone"}'),
            profile,
        ])
        s.flush()
        s.add(SizingRecommendation(
            app_id=app.id, environment="dev", kind="resources", current_json="{}",
            proposed_json="{}", justification="because", based_on_profile_id=profile.id,
        ))
        s.commit()


def _rows(engine, table):
    with engine.connect() as conn:
        return [tuple(row) for row in conn.execute(text(f"SELECT * FROM {table} ORDER BY id"))]


def test_a_copy_carries_every_row_and_says_it_verified(tmp_path):
    source, target = _engine(tmp_path, "from.db"), _engine(tmp_path, "to.db")
    _fill(source)
    said = []

    assert copy_db.copy(source, target, say=said.append) is True

    for table in ("clusters", "apps", "environments", "usage_profiles",
                  "sizing_recommendations", "agent_tokens", "events"):
        assert _rows(target, table) == _rows(source, table), table
    assert said[-1] == "verified 10 tables row for row"


def test_a_target_that_holds_rows_is_refused_unless_replaced(tmp_path):
    source, target = _engine(tmp_path, "from.db"), _engine(tmp_path, "to.db")
    _fill(source)
    _fill(target)

    with pytest.raises(copy_db.CopyRefused, match="already holds rows"):
        copy_db.copy(source, target, say=lambda _: None)
    assert copy_db.copy(source, target, replace=True, say=lambda _: None) is True


def test_the_check_names_what_postgres_would_refuse_and_the_copy_refuses_it(tmp_path):
    source, target = _engine(tmp_path, "from.db"), _engine(tmp_path, "to.db")
    _fill(source)
    with source.begin() as conn:
        # SQLite takes all three; Postgres takes none of them.
        conn.execute(text("UPDATE apps SET workload_class = :v"), {"v": "x" * 17})
        conn.execute(text("UPDATE events SET payload_json = :v"), {"v": "a\x00b"})
        conn.execute(text("DELETE FROM usage_profiles"))
    said = []

    assert copy_db.check(source, say=said.append) == 3
    assert said == [
        "too long: apps.workload_class holds 1 value(s) over 16 characters",
        "NUL byte: events.payload_json in 1 value(s)",
        "orphan: sizing_recommendations.based_on_profile_id points at a row that is gone"
        " in 1 row(s)",
    ]
    with pytest.raises(copy_db.CopyRefused, match="would refuse"):
        copy_db.copy(source, target, say=lambda _: None)
    assert _rows(target, "apps") == []


def test_orphans_stay_behind_only_when_asked(tmp_path):
    source, target = _engine(tmp_path, "from.db"), _engine(tmp_path, "to.db")
    _fill(source)
    with source.begin() as conn:
        conn.execute(text("DELETE FROM apps"))

    with pytest.raises(copy_db.CopyRefused, match="--drop-orphans"):
        copy_db.copy(source, target, say=lambda _: None)
    assert copy_db.copy(source, target, drop_orphans=True, say=lambda _: None) is True
    # The recommendation pointed at a profile that went with the app.
    assert _rows(target, "sizing_recommendations") == []
    assert len(_rows(target, "clusters")) == 1


def test_the_urls_come_from_the_environment_only(monkeypatch, capsys):
    monkeypatch.delenv(copy_db.FROM_ENV, raising=False)
    assert copy_db.main([]) == 2
    assert copy_db.FROM_ENV in capsys.readouterr().out
