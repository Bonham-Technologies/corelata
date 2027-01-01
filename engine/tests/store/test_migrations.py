import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from procrastinate.schema import SchemaManager
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

from corelata.schema import ReviewState
from corelata.store.db import to_libpq_url, to_sqlalchemy_url
from corelata.store.migrate import downgrade, migration_state, upgrade
from corelata.store.models import Base
from corelata.testing.postgres import PROCRASTINATE_TABLES, create_test_database, drop_test_database

OUR_TABLES = {
    "project",
    "source",
    "source_unit",
    "source_digest",
    "run",
    "run_source",
    "stage_result",
    "draft",
    "claim",
    "claim_evidence",
    "audit_finding",
    "llm_call",
    "export",
    "review_event",
    "review_mark",
    "discovery",
    "discovery_source",
    "discovery_candidate",
    "qualification",
}
HEAD = "0019"


def _tables(url):
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


# procrastinate's objects as Postgres sees them, each kind a sorted list of rows: the
# definitions come from pg_get_*def so two schemas built by different SQL compare equal
# exactly when they would behave the same. (Copied from Coglossa.) The indexes leave out the two
# revision 0003 puts on procrastinate_jobs for the orphan sweep, which are Corelata's own.
_PROCRASTINATE_CATALOG = {
    "functions": """
        SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname LIKE 'procrastinate%'
    """,
    "columns": """
        SELECT c.relname, c.relkind::text, a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relname LIKE 'procrastinate%'
          AND c.relkind IN ('r', 'v', 'c')
    """,
    "enums": """
        SELECT t.typname, array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        JOIN pg_enum e ON e.enumtypid = t.oid
        WHERE n.nspname = 'public' AND t.typname LIKE 'procrastinate%'
        GROUP BY t.typname
    """,
    "sequences": """
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname LIKE 'procrastinate%' AND c.relkind = 'S'
    """,
    "constraints": """
        SELECT cl.relname, co.conname, pg_get_constraintdef(co.oid)
        FROM pg_constraint co JOIN pg_class cl ON cl.oid = co.conrelid
        JOIN pg_namespace n ON n.oid = cl.relnamespace
        WHERE n.nspname = 'public' AND cl.relname LIKE 'procrastinate%'
    """,
    "indexes": """
        SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' AND tablename LIKE 'procrastinate%'
          AND indexname NOT IN ('ix_procrastinate_jobs_run_id',
                                'ix_procrastinate_jobs_discovery_id')
    """,
    "triggers": """
        SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid)
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname LIKE 'procrastinate%' AND NOT t.tgisinternal
    """,
}


def _procrastinate_catalog(url) -> dict[str, list[tuple]]:
    with psycopg.connect(to_libpq_url(url)) as conn:
        return {
            kind: sorted(tuple(row) for row in conn.execute(query).fetchall())
            for kind, query in _PROCRASTINATE_CATALOG.items()
        }


def _assert_same_catalog(actual, expected, message):
    for kind in _PROCRASTINATE_CATALOG:
        missing = [row for row in expected[kind] if row not in actual[kind]]
        extra = [row for row in actual[kind] if row not in expected[kind]]
        assert not missing and not extra, f"{message}: {kind} differ\n{missing=}\n{extra=}"


@pytest.fixture(scope="module")
def installed_procrastinate_catalog(pg_admin):
    """procrastinate's objects in a database built from the installed package's schema.sql."""
    url = create_test_database(pg_admin)
    try:
        with psycopg.connect(to_libpq_url(url)) as conn:
            conn.execute(SchemaManager.get_schema())
        return _procrastinate_catalog(url)
    finally:
        drop_test_database(pg_admin, url)


def test_vendored_procrastinate_schema_matches_the_installed_package(
    pg_url, installed_procrastinate_catalog
):
    """Revision 0001 installs procrastinate 3.10.0's schema; later revisions (0011) apply the
    package's migrations since. Together they must build what the installed procrastinate
    expects, so a procrastinate upgrade that brings a new migration fails here until a
    revision applies it."""
    assert installed_procrastinate_catalog["functions"]  # the snapshot found the objects
    _assert_same_catalog(
        _procrastinate_catalog(pg_url),
        installed_procrastinate_catalog,
        "the installed procrastinate's schema differs from the one the migrations build: "
        "add a new Alembic revision that applies procrastinate's migration SQL",
    )


def _function_names(catalog) -> set[str]:
    return {signature.split("(")[0] for signature, _ in catalog["functions"]}


def test_0011_round_trips_procrastinate_3_12(pg_admin, installed_procrastinate_catalog):
    """0011 applies procrastinate 3.11's and 3.12's migrations, and its downgrade puts back
    procrastinate 3.10.0's objects exactly as revision 0001 installed them. A job deferred
    under 3.12 keeps its row across the downgrade."""
    url = create_test_database(pg_admin)
    try:
        upgrade(url, "0010")
        procrastinate_3_10 = _procrastinate_catalog(url)
        upgrade(url, "0011")
        procrastinate_3_12 = _procrastinate_catalog(url)
        _assert_same_catalog(
            procrastinate_3_12, installed_procrastinate_catalog, "0011 does not build 3.12"
        )
        assert _function_names(procrastinate_3_10) - _function_names(procrastinate_3_12) == {
            "procrastinate_defer_jobs_v1",
            "procrastinate_defer_periodic_job_v2",
        }
        assert _function_names(procrastinate_3_12) - _function_names(procrastinate_3_10) == {
            "procrastinate_defer_jobs_v2",
            "procrastinate_defer_periodic_job_v3",
        }
        with psycopg.connect(to_libpq_url(url)) as conn:
            conn.execute(
                "SELECT procrastinate_defer_jobs_v2(ARRAY[ROW('q', 't', 0, 'l', 'l', '{}', "
                "NULL, 'mutex')]::procrastinate_job_to_defer_v2[])"
            )
        downgrade(url, "0010")
        _assert_same_catalog(
            _procrastinate_catalog(url), procrastinate_3_10, "0011's downgrade left a change"
        )
        with psycopg.connect(to_libpq_url(url)) as conn:
            assert conn.execute("SELECT task_name, lock FROM procrastinate_jobs").fetchall() == [
                ("t", "l")
            ]
        upgrade(url)
        assert migration_state(url).up_to_date
        _assert_same_catalog(
            _procrastinate_catalog(url),
            installed_procrastinate_catalog,
            "upgrading again does not build the installed procrastinate's schema",
        )
    finally:
        drop_test_database(pg_admin, url)


def test_upgrade_creates_our_tables_and_the_job_queue(pg_url):
    tables = _tables(pg_url)
    assert tables >= OUR_TABLES
    assert set(PROCRASTINATE_TABLES) <= tables
    assert set(Base.metadata.tables) == OUR_TABLES


def test_migration_state_is_current(pg_url):
    state = migration_state(pg_url)
    assert state.current == state.head == HEAD
    assert state.up_to_date


def test_the_orphan_sweep_indexes_exist(pg_url):
    engine = create_engine(to_sqlalchemy_url(pg_url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            names = set(
                conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'procrastinate_jobs'")
                ).scalars()
            )
    finally:
        engine.dispose()
    assert {"ix_procrastinate_jobs_run_id", "ix_procrastinate_jobs_discovery_id"} <= names


def _run_indexes(conn) -> dict[str, str]:
    return dict(
        conn.execute(
            text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'run'")
        ).all()
    )


def test_the_run_indexes(pg_url):
    """At head `run` has no single-column project index: `ix_run_project_created` serves every
    lookup by project (CRL-58, R-M17-20)."""
    engine = create_engine(to_sqlalchemy_url(pg_url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            names = set(_run_indexes(conn))
    finally:
        engine.dispose()
    assert names == {"run_pkey", "ix_run_state", "ix_run_project_created"}


def test_downgrade_then_upgrade_again(pg_admin):
    url = create_test_database(pg_admin)
    try:
        empty = migration_state(url)
        assert empty.current is None and not empty.up_to_date
        upgrade(url)
        downgrade(url)
        assert not (_tables(url) & (OUR_TABLES | set(PROCRASTINATE_TABLES)))
        upgrade(url)
        assert migration_state(url).up_to_date
    finally:
        drop_test_database(pg_admin, url)


def test_models_match_the_migrations(pg_url):
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    engine = create_engine(to_sqlalchemy_url(pg_url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(
                conn,
                opts={
                    "compare_type": True,
                    "include_name": lambda name, type_, _: (
                        type_ != "table" or name in Base.metadata.tables
                    ),
                },
            )
            assert compare_metadata(context, Base.metadata) == []
    finally:
        engine.dispose()


async def test_deleting_a_project_cascades(db):
    import uuid

    from sqlalchemy import select

    from corelata.store.models import (
        AuditFindingRow,
        DraftRow,
        LLMCall,
        Project,
        Run,
        RunSource,
        SourceRow,
        SourceUnitRow,
        StageResultRow,
    )
    from corelata.store.models import utcnow as now

    async with db.session() as s, s.begin():
        project = Project(name="p")
        s.add(project)
        await s.flush()
        src = SourceRow(
            project_id=project.id,
            kind="file",
            name="a.txt",
            format="txt",
            sha256="x",
            storage_key="k",
            provenance={},
        )
        s.add(src)
        await s.flush()
        s.add(
            SourceUnitRow(
                source_id=src.id,
                ordinal=1,
                unit_id="u1",
                text="t",
                locator="para 1",
                kind="paragraph",
                meta={},
            )
        )
        run = Run(
            project_id=project.id,
            value_statement="v",
            max_iterations=2,
            config_hash="h",
            config_snapshot={},
            pack_name="icd203-base",
            pack_hash="ph",
            pack_snapshot={},
            prompt_versions={},
            corelata_version="0.1.0",
        )
        s.add(run)
        await s.flush()
        s.add(RunSource(run_id=run.id, ordinal=1, source_id=src.id))
        s.add(
            StageResultRow(
                run_id=run.id,
                ordinal=0,
                stage="ingesting",
                iteration=0,
                ok=True,
                started_at=now(),
                finished_at=now(),
            )
        )
        s.add(DraftRow(run_id=run.id, ordinal=0, role="writer", iteration=0, report={}))
        s.add(
            AuditFindingRow(
                run_id=run.id,
                ordinal=0,
                iteration=0,
                rule_id="r",
                verdict="pass",
                severity="minor",
                route_to="writer",
                evidence="e",
            )
        )
        s.add(
            LLMCall(
                run_id=run.id,
                ordinal=0,
                stage="gating",
                role="gate",
                backend="b",
                model="m",
                prompt_id="gate",
                prompt_version=1,
                attempt=1,
                ok=True,
                latency_ms=1,
            )
        )
    async with db.session() as s, s.begin():
        await s.delete(await s.get(Project, project.id))
    async with db.session() as s:
        for model in (
            SourceRow,
            SourceUnitRow,
            Run,
            RunSource,
            StageResultRow,
            DraftRow,
            AuditFindingRow,
            LLMCall,
        ):
            assert (await s.scalars(select(model))).all() == []
    assert uuid.UUID(str(project.id))  # ids are UUIDs


def test_connect_error_is_a_database_unavailable_config_error():
    from corelata.config import ConfigError
    from corelata.store.migrate import DatabaseUnavailable, connect_error

    error = connect_error("postgresql://u:p@h/d", Exception("x"))
    assert isinstance(error, DatabaseUnavailable) and isinstance(error, ConfigError)
    assert "p@" not in str(error)


# A run row as revision 0003 has it (no review_state); every NOT NULL column is given.
_RUN_AT_0003 = (
    "INSERT INTO run (id, project_id, state, value_statement, extra_guidance, max_iterations, "
    "iteration, config_hash, config_snapshot, pack_name, pack_hash, pack_snapshot, "
    "prompt_versions, corelata_version, digests, cancel_requested, attempts, created_at) "
    "VALUES (:id, :project, 'completed', 'v', '', 2, 1, 'h', '{}', 'icd203-base', 'ph', '{}', "
    "'{}', '0.1.0', '[]', false, 1, :at)"
)
_EVENT = (
    "INSERT INTO review_event (run_id, action, note, actor, child_run_id, at) "
    "VALUES (:run, :action, '', :actor, :child, :at)"
)


def test_0004_backfills_review_state_from_the_review_events(pg_admin):
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0003")
        project = uuid.uuid4()
        ids = {k: uuid.uuid4() for k in ("accepted", "returned", "placeholder", "none", "child")}
        t = [datetime(2026, 10, 15, 10, minute, tzinfo=UTC) for minute in range(4)]
        events = [
            ("accepted", "accept", "alice", None, t[0]),
            ("accepted", "accept", "bob", None, t[1]),  # the latest accept wins
            ("returned", "accept", "alice", None, t[0]),
            ("returned", "return", "carol", ids["child"], t[2]),
            ("returned", "accept", "dave", None, t[3]),  # a later accept does not undo a return
            ("placeholder", "return", "erin", None, t[1]),  # its rerun was never linked
        ]
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": t[0]},
            )
            for run_id in ids.values():
                conn.execute(text(_RUN_AT_0003), {"id": run_id, "project": project, "at": t[0]})
            for run, action, actor, child, at in events:
                conn.execute(
                    text(_EVENT),
                    {"run": ids[run], "action": action, "actor": actor, "child": child, "at": at},
                )
        upgrade(url, "0004")
        with engine.connect() as conn:
            stored = dict(conn.execute(text("SELECT id, review_state FROM run")).all())
        assert ReviewState.model_validate(stored[ids["accepted"]]) == ReviewState(
            decision="accepted", at=t[1], actor="bob"
        )
        assert ReviewState.model_validate(stored[ids["returned"]]) == ReviewState(
            decision="returned", at=t[2], actor="carol", child_run_id=str(ids["child"])
        )
        assert ReviewState.model_validate(stored[ids["placeholder"]]) == ReviewState(
            decision="returned", at=t[1], actor="erin"
        )
        assert stored[ids["none"]] is None and stored[ids["child"]] is None
        downgrade(url, "0003")
        assert "review_state" not in {c["name"] for c in inspect(engine).get_columns("run")}
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


# A review event with its note, which revision 0005 keeps in the stored decision.
_NOTED_EVENT = (
    "INSERT INTO review_event (run_id, action, note, actor, child_run_id, at) "
    "VALUES (:run, :action, :note, :actor, :child, :at)"
)


def test_0005_drops_unlinked_returns_and_records_each_reruns_fate(pg_admin):
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0004")
        project = uuid.uuid4()
        ids = {
            k: uuid.uuid4()
            for k in ("failed", "placeholder", "orphan", "live", "after", "done", "gate")
        }
        kids = {k: uuid.uuid4() for k in ("failed", "live", "after", "done", "gate")}
        t = [datetime(2026, 10, 18, 9, minute, tzinfo=UTC) for minute in range(3)]
        ends = {
            "failed": ("failed", "boom"),
            "live": ("drafting", None),
            "after": ("cancelled", None),
            "done": ("completed", None),
            "gate": ("gate_rejected", None),
        }
        events = [
            ("failed", "return", "first", "ana", kids["failed"], t[1]),
            ("placeholder", "accept", "", "ana", None, t[0]),
            ("placeholder", "return", "lost", "bob", None, t[1]),  # never linked: deleted
            ("orphan", "return", "lost", "bob", None, t[1]),  # never linked: deleted
            ("live", "return", "go", "carol", kids["live"], t[1]),
            ("after", "return", "x", "dave", kids["after"], t[1]),
            ("after", "accept", "", "erin", None, t[2]),  # an accept after a cancelled rerun
            ("done", "return", "fine", "fay", kids["done"], t[0]),
            ("done", "accept", "", "gus", None, t[2]),  # a completed rerun: the return still wins
            ("gate", "return", "stop", "hal", kids["gate"], t[1]),  # freed, nothing after it
        ]
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": t[0]},
            )
            for run_id in [*ids.values(), *kids.values()]:
                conn.execute(text(_RUN_AT_0003), {"id": run_id, "project": project, "at": t[0]})
            for name, (state, error) in ends.items():
                conn.execute(
                    text("UPDATE run SET state = :state, error = :error WHERE id = :id"),
                    {"id": kids[name], "state": state, "error": error},
                )
            for run, action, note, actor, child, at in events:
                row = {"run": ids[run], "action": action, "note": note, "actor": actor}
                conn.execute(text(_NOTED_EVENT), {**row, "child": child, "at": at})
            conn.execute(
                text("UPDATE run SET review_state = CAST(:stale AS jsonb) WHERE id = :id"),
                {
                    "stale": '{"decision": "returned", "at": "2026-10-18T09:01:00Z"}',
                    "id": ids["orphan"],
                },
            )
        upgrade(url, "0005")
        with engine.connect() as conn:
            stored = dict(conn.execute(text("SELECT id, review_state FROM run")).all())
            left = conn.execute(text("SELECT count(*) FROM review_event")).scalar_one()
        assert left == len(events) - 2
        assert ReviewState.model_validate(stored[ids["failed"]]) == ReviewState(
            decision="returned",
            at=t[1],
            actor="ana",
            child_run_id=str(kids["failed"]),
            child_state="failed",
            child_error="boom",
            note="first",
        )
        assert ReviewState.model_validate(stored[ids["placeholder"]]) == ReviewState(
            decision="accepted", at=t[0], actor="ana"
        )
        assert stored[ids["orphan"]] is None  # its only event was the unlinked return
        assert ReviewState.model_validate(stored[ids["live"]]) == ReviewState(
            decision="returned", at=t[1], actor="carol", child_run_id=str(kids["live"]), note="go"
        )
        assert ReviewState.model_validate(stored[ids["after"]]) == ReviewState(
            decision="accepted", at=t[2], actor="erin"
        )
        assert ReviewState.model_validate(stored[ids["done"]]) == ReviewState(
            decision="returned",
            at=t[0],
            actor="fay",
            child_run_id=str(kids["done"]),
            child_state="completed",
            note="fine",
        )
        assert ReviewState.model_validate(stored[ids["gate"]]) == ReviewState(
            decision="returned",
            at=t[1],
            actor="hal",
            child_run_id=str(kids["gate"]),
            child_state="gate_rejected",
            note="stop",
        )
        assert all(stored[k] is None for k in kids.values())  # nobody reviewed the reruns
        downgrade(url, "0004")  # the data stays
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM review_event")).scalar_one() == left
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


_RUN_INDEX = text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_run_project_created'")
_FIRST_PAGE = text(
    "EXPLAIN (FORMAT JSON) SELECT * FROM run WHERE project_id = :project "
    "ORDER BY created_at DESC, id DESC LIMIT 101"
)


def _plan_nodes(plan: dict) -> list[str]:
    nodes = [f"{plan['Node Type']}:{plan.get('Index Name', '')}"]
    for child in plan.get("Plans", []):
        nodes += _plan_nodes(child)
    return nodes


def test_0006_adds_the_run_list_index_to_a_0005_database_and_the_downgrade_drops_it(pg_admin):
    """A 0.1.5 database (head 0005) with runs in it: the upgrade adds the index the run list
    reads by, the page query uses it, and the downgrade removes it again (CRL-39, R-M17-5)."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0005")
        project = uuid.uuid4()
        at = datetime(2026, 10, 19, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            for _ in range(3):
                conn.execute(text(_RUN_AT_0003), {"id": uuid.uuid4(), "project": project, "at": at})
            assert conn.execute(_RUN_INDEX).scalar() is None
        upgrade(url, "0006")
        with engine.begin() as conn:
            assert conn.execute(_RUN_INDEX).scalar_one() == (
                "CREATE INDEX ix_run_project_created ON public.run USING btree "
                "(project_id, created_at DESC, id DESC)"
            )
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 3
            conn.execute(text("SET LOCAL enable_seqscan = off"))  # three rows: force the choice
            conn.execute(text("SET LOCAL enable_bitmapscan = off"))
            [[explained]] = conn.execute(_FIRST_PAGE, {"project": project}).all()
            nodes = _plan_nodes(explained[0]["Plan"])
            assert "Index Scan:ix_run_project_created" in nodes
            assert not any(n.startswith("Sort:") for n in nodes)  # no sort: the index's order
        downgrade(url, "0005")
        with engine.connect() as conn:
            assert conn.execute(_RUN_INDEX).scalar() is None
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 3
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


_PROJECT_INDEX = "CREATE INDEX ix_run_project_id ON public.run USING btree (project_id)"


def test_0007_drops_the_project_index_from_a_0006_database_and_the_downgrade_restores_it(
    pg_admin,
):
    """A 0006 database with runs in it: the upgrade drops `ix_run_project_id`, which
    `ix_run_project_created` covers, keeps the runs and the run list's index, and the downgrade
    recreates the dropped index as 0002 made it (CRL-58)."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0006")
        project = uuid.uuid4()
        at = datetime(2026, 11, 9, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            for _ in range(3):
                conn.execute(text(_RUN_AT_0003), {"id": uuid.uuid4(), "project": project, "at": at})
            assert _run_indexes(conn)["ix_run_project_id"] == _PROJECT_INDEX
        upgrade(url, "0007")
        with engine.connect() as conn:
            indexes = _run_indexes(conn)
            assert "ix_run_project_id" not in indexes
            assert "ix_run_project_created" in indexes
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 3
        downgrade(url, "0006")
        with engine.connect() as conn:
            assert _run_indexes(conn)["ix_run_project_id"] == _PROJECT_INDEX
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 3
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def _run_columns(conn) -> dict[str, str]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'run'"
        )
    )
    return {name: nullable for name, nullable in rows}


def test_0008_adds_a_nullable_prior_reports_column_and_the_downgrade_drops_it(pg_admin):
    """A 0007 database with runs in it: the upgrade adds `run.prior_reports` (CRL-97), NULL on
    every existing run, and keeps the runs; the downgrade drops the column."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0007")
        project = uuid.uuid4()
        at = datetime(2026, 11, 17, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": uuid.uuid4(), "project": project, "at": at})
            assert "prior_reports" not in _run_columns(conn)
        upgrade(url, "0008")
        with engine.connect() as conn:
            assert _run_columns(conn)["prior_reports"] == "YES"
            assert conn.execute(text("SELECT prior_reports FROM run")).scalar_one() is None
        downgrade(url, "0007")
        with engine.connect() as conn:
            assert "prior_reports" not in _run_columns(conn)
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0009_adds_run_kind_and_report_source_id_and_the_downgrade_drops_them(pg_admin):
    """A 0008 database with a run in it: the upgrade adds `run.kind`, NOT NULL with the server
    default 'report', so the existing run reads as a report run, and the nullable
    `run.report_source_id` (CRL-94); the downgrade drops both and keeps the run."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0008")
        project = uuid.uuid4()
        at = datetime(2026, 11, 24, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": uuid.uuid4(), "project": project, "at": at})
            assert "kind" not in _run_columns(conn)
        upgrade(url, "0009")
        with engine.connect() as conn:
            columns = _run_columns(conn)
            assert columns["kind"] == "NO" and columns["report_source_id"] == "YES"
            row = conn.execute(text("SELECT kind, report_source_id FROM run")).one()
            assert tuple(row) == ("report", None)
        downgrade(url, "0008")
        with engine.connect() as conn:
            assert not {"kind", "report_source_id"} & set(_run_columns(conn))
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def _columns(conn, table):
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name = :table"
        ),
        {"table": table},
    )
    return {name: nullable for name, nullable in rows}


def test_0010_adds_nullable_stated_columns_and_the_downgrade_drops_them(pg_admin):
    """A 0009 database with a source and a run over it: the upgrade adds `source.stated` and
    `run_source.stated` (CRL-138), NULL on every existing row, which reads as nothing stated; the
    downgrade drops both and keeps the rows."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0009")
        project, source, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        at = datetime(2026, 11, 25, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(
                text(
                    "INSERT INTO source (id, project_id, kind, name, format, sha256, storage_key, "
                    "provenance, created_at) VALUES (:id, :project, 'file', 'a.txt', 'txt', 's', "
                    "'k', '{}', :at)"
                ),
                {"id": source, "project": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": run, "project": project, "at": at})
            conn.execute(
                text("INSERT INTO run_source (run_id, ordinal, source_id) VALUES (:r, 1, :s)"),
                {"r": run, "s": source},
            )
            assert "stated" not in _columns(conn, "source")
        upgrade(url, "0010")
        with engine.connect() as conn:
            assert _columns(conn, "source")["stated"] == "YES"
            assert _columns(conn, "run_source")["stated"] == "YES"
            assert conn.execute(text("SELECT stated FROM source")).scalar_one() is None
            assert conn.execute(text("SELECT stated FROM run_source")).scalar_one() is None
        downgrade(url, "0009")
        with engine.connect() as conn:
            assert "stated" not in _columns(conn, "source")
            assert "stated" not in _columns(conn, "run_source")
            assert conn.execute(text("SELECT count(*) FROM run_source")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0012_adds_review_marks_and_reviewer_findings_and_the_downgrade_drops_them(pg_admin):
    """A 0011 database with a run: the upgrade adds the `review_mark` table and the nullable
    `run.reviewer_findings` (CRL-139), NULL on the existing run, which reads as none; a mark
    cascades with its run; the downgrade drops both and keeps the run."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0011")
        project, run = uuid.uuid4(), uuid.uuid4()
        at = datetime(2026, 11, 26, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": run, "project": project, "at": at})
            assert "reviewer_findings" not in _columns(conn, "run")
        assert "review_mark" not in _tables(url)
        upgrade(url, "0012")
        with engine.begin() as conn:
            assert _columns(conn, "run")["reviewer_findings"] == "YES"
            assert conn.execute(text("SELECT reviewer_findings FROM run")).scalar_one() is None
            conn.execute(
                text(
                    "INSERT INTO review_mark (run_id, claim_id, mark, comment, actor, at) "
                    "VALUES (:r, 'c1', 'checked', '', 'ana', :at)"
                ),
                {"r": run, "at": at},
            )
            conn.execute(text("DELETE FROM project"))
            assert conn.execute(text("SELECT count(*) FROM review_mark")).scalar_one() == 0
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": run, "project": project, "at": at})
        downgrade(url, "0011")
        with engine.connect() as conn:
            assert "reviewer_findings" not in _columns(conn, "run")
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 1
        assert "review_mark" not in _tables(url)
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0013_adds_a_nullable_derived_from_run_id_and_the_downgrade_drops_it(pg_admin):
    """A 0012 database with a run: the upgrade adds the nullable `run.derived_from_run_id`
    (CRL-168), NULL on the existing run; deleting the run it names sets it NULL (the check stays);
    the downgrade drops the column and keeps the runs."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0012")
        project, delivered, check = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        at = datetime(2026, 12, 6, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            for run in (delivered, check):
                conn.execute(text(_RUN_AT_0003), {"id": run, "project": project, "at": at})
            assert "derived_from_run_id" not in _columns(conn, "run")
        upgrade(url, "0013")
        with engine.begin() as conn:
            assert _columns(conn, "run")["derived_from_run_id"] == "YES"
            assert (
                conn.execute(
                    text("SELECT count(*) FROM run WHERE derived_from_run_id IS NULL")
                ).scalar_one()
                == 2
            )
            conn.execute(
                text("UPDATE run SET derived_from_run_id = :d WHERE id = :c"),
                {"d": delivered, "c": check},
            )
            conn.execute(text("DELETE FROM run WHERE id = :d"), {"d": delivered})
            assert conn.execute(text("SELECT derived_from_run_id FROM run")).scalar_one() is None
        downgrade(url, "0012")
        with engine.connect() as conn:
            assert "derived_from_run_id" not in _columns(conn, "run")
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0014_adds_a_nullable_groups_column_and_the_downgrade_drops_it(pg_admin):
    """A 0013 database with a project: the upgrade adds the nullable `project.groups` (CRL-214),
    NULL on the existing project, which reads as open to everyone; nothing is backfilled; the
    downgrade drops the column and keeps the project."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0013")
        project = uuid.uuid4()
        at = datetime(2026, 12, 15, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            assert "groups" not in _columns(conn, "project")
        upgrade(url, "0014")
        with engine.begin() as conn:
            assert _columns(conn, "project")["groups"] == "YES"
            assert conn.execute(text("SELECT groups FROM project")).scalar_one() is None
            conn.execute(text("""UPDATE project SET groups = '["red"]'::jsonb"""))
        downgrade(url, "0013")
        with engine.connect() as conn:
            assert "groups" not in _columns(conn, "project")
            assert conn.execute(text("SELECT count(*) FROM project")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0015_adds_a_nullable_model_wait_column_and_the_downgrade_drops_it(pg_admin):
    """A 0014 database with a run: the upgrade adds the nullable `run.model_wait` (CRL-314), NULL
    on the existing run, which reads as waiting for no model server; nothing is backfilled; the
    downgrade drops the column and keeps the run."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0014")
        project, at = uuid.uuid4(), datetime(2026, 12, 25, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": uuid.uuid4(), "project": project, "at": at})
            assert "model_wait" not in _columns(conn, "run")
        upgrade(url, "0015")
        with engine.connect() as conn:
            assert _columns(conn, "run")["model_wait"] == "YES"
            assert conn.execute(text("SELECT model_wait FROM run")).scalar_one() is None
        downgrade(url, "0014")
        with engine.connect() as conn:
            assert "model_wait" not in _columns(conn, "run")
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0016_adds_the_change_check_columns_and_the_downgrade_drops_them(pg_admin):
    """A 0015 database with a discovery and a run: the upgrade reads the discovery as one that
    proposes statements and adds the nullable columns of a check for changes (CRL-317); nothing is
    backfilled; the downgrade drops the columns and keeps the rows."""
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0015")
        project, at = uuid.uuid4(), datetime(2026, 12, 29, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": project, "at": at},
            )
            conn.execute(text(_RUN_AT_0003), {"id": uuid.uuid4(), "project": project, "at": at})
            conn.execute(
                text(
                    "INSERT INTO discovery (id, project_id, audience_hint, state, llm_calls, "
                    "created_at) VALUES (:id, :project, '', 'completed', '[]', :at)"
                ),
                {"id": uuid.uuid4(), "project": project, "at": at},
            )
        upgrade(url, "0016")
        with engine.connect() as conn:
            columns = _columns(conn, "discovery")
            assert (columns["kind"], columns["reports"], columns["changes"]) == ("NO", "YES", "YES")
            assert _columns(conn, "run")["change_check"] == "YES"
            row = conn.execute(text("SELECT kind, reports, changes FROM discovery")).one()
            assert tuple(row) == ("statements", None, None)
            assert conn.execute(text("SELECT change_check FROM run")).scalar_one() is None
        downgrade(url, "0015")
        with engine.connect() as conn:
            assert not {"kind", "reports", "changes"} & set(_columns(conn, "discovery"))
            assert "change_check" not in _columns(conn, "run")
            assert conn.execute(text("SELECT count(*) FROM discovery")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)


def test_0018_adds_who_columns_and_the_downgrade_drops_them(pg_admin):
    """A 0017 database with a source and a run over it: the upgrade adds nullable columns for who
    started, uploaded and stated (CRL-319), unknown on every existing row; nothing is backfilled;
    the downgrade drops them and keeps the rows."""
    added = {"run": {"started_by"}, "source": {"uploaded_by", "stated_by"}}
    added["run_source"] = {"stated_by"}
    url = create_test_database(pg_admin)
    engine = create_engine(to_sqlalchemy_url(url), poolclass=NullPool)
    try:
        upgrade(url, "0017")
        ids = {"project": uuid.uuid4(), "source": uuid.uuid4(), "run": uuid.uuid4()}
        at = datetime(2026, 12, 30, 9, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO project (id, name, created_at) VALUES (:id, 'p', :at)"),
                {"id": ids["project"], "at": at},
            )
            conn.execute(
                text(
                    "INSERT INTO source (id, project_id, kind, name, format, sha256, storage_key, "
                    "provenance, stated, created_at) VALUES (:source, :project, 'file', 'a.txt', "
                    "'txt', 's', 'k', '{}', '{\"origin\": \"x\"}', :at)"
                ),
                {**ids, "at": at},
            )
            conn.execute(
                text(_RUN_AT_0003), {"id": ids["run"], "project": ids["project"], "at": at}
            )
            conn.execute(
                text(
                    "INSERT INTO run_source (run_id, ordinal, source_id) VALUES (:run, 1, :source)"
                ),
                ids,
            )
            for table, columns in added.items():
                assert not columns & set(_columns(conn, table))
        upgrade(url, "0019")
        with engine.connect() as conn:
            for table, columns in added.items():
                for column in columns:
                    assert _columns(conn, table)[column] == "YES"
                    value = conn.execute(text(f"SELECT {column} FROM {table}")).scalar_one()
                    assert value is None
        downgrade(url, "0017")
        with engine.connect() as conn:
            for table, columns in added.items():
                assert not columns & set(_columns(conn, table))
                assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 1
    finally:
        engine.dispose()
        drop_test_database(pg_admin, url)
