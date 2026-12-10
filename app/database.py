from datetime import datetime
from typing import Generator, Optional

from sqlalchemy import event, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models import Project, Resource, Task

_engine = None


def get_engine(database_url: str = "sqlite:///trundlr.db"):
    """Create and configure the SQLAlchemy engine.

    For SQLite, enables foreign key constraint enforcement via PRAGMA, and WAL
    journaling with a 30 s lock wait. In the default rollback journal a commit
    locks out readers, so a runner's claim could fail with "database is locked"
    while another runner's log-tail PATCH was committing.
    """
    is_sqlite = database_url.startswith("sqlite")
    connect_args = {"check_same_thread": False, "timeout": 30} if is_sqlite else {}
    engine = create_engine(database_url, connect_args=connect_args)

    if is_sqlite:
        in_memory = ":memory:" in database_url or database_url.rstrip("/") == "sqlite:"

        @event.listens_for(engine, "connect")
        def set_sqlite_pragma(dbapi_conn, connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            if not in_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def create_db_and_tables(engine):
    """Create all tables in the database."""
    SQLModel.metadata.create_all(engine)


def apply_migrations(engine):
    """Run additive schema migrations for columns added after initial creation."""
    with engine.connect() as conn:
        result = conn.execute(text("PRAGMA table_info(project)"))
        project_cols = {row[1] for row in result}
        if "folder" not in project_cols:
            conn.execute(text("ALTER TABLE project ADD COLUMN folder TEXT"))
            conn.commit()
        if "archived" not in project_cols:
            conn.execute(text("ALTER TABLE project ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"))
            conn.commit()

        result = conn.execute(text("PRAGMA table_info(task)"))
        task_cols = {row[1] for row in result}
        if "duration" not in task_cols:
            conn.execute(text("ALTER TABLE task ADD COLUMN duration REAL"))
            conn.commit()

        # Promote date-only strings to full datetime strings so SQLAlchemy's
        # DateTime processor can parse them after the start_date/end_date type
        # was changed from date → datetime.
        if "description" not in task_cols:
            conn.execute(text("ALTER TABLE task ADD COLUMN description TEXT"))
            conn.commit()

        if "pinned" not in task_cols:
            conn.execute(text("ALTER TABLE task ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"))
            conn.commit()

        # Make resource.capacity nullable if the DB was created with the old schema
        # (capacity was NOT NULL). SQLite can't ALTER COLUMN, so we recreate the table.
        result = conn.execute(text("PRAGMA table_info(resource)"))
        resource_info = list(result)
        capacity_row = next((r for r in resource_info if r[1] == "capacity"), None)
        if capacity_row and capacity_row[3] == 1:  # notnull flag == 1 → NOT NULL
            existing_col_names = {r[1] for r in resource_info}
            avail_ddl = (
                ", available_from TEXT, available_to TEXT, available_days INTEGER"
                if "available_from" in existing_col_names else ""
            )
            avail_sel = (
                ", available_from, available_to, available_days"
                if "available_from" in existing_col_names else ""
            )
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(f"""
                CREATE TABLE resource_new (
                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                    name VARCHAR NOT NULL,
                    kind VARCHAR(5) NOT NULL,
                    capacity REAL{avail_ddl}
                )
            """))
            conn.execute(text(
                f"INSERT INTO resource_new (id, name, kind, capacity{avail_sel})"
                f" SELECT id, name, kind, capacity{avail_sel} FROM resource"
            ))
            conn.execute(text("DROP TABLE resource"))
            conn.execute(text("ALTER TABLE resource_new RENAME TO resource"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_resource_name ON resource (name)"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()

        result = conn.execute(text("PRAGMA table_info(resource)"))
        resource_cols = {row[1] for row in result}
        if "runner_env" not in resource_cols:
            conn.execute(text("ALTER TABLE resource ADD COLUMN runner_env TEXT"))
            conn.commit()
        if "max_projects_per_day" not in resource_cols:
            conn.execute(text("ALTER TABLE resource ADD COLUMN max_projects_per_day INTEGER"))
            conn.execute(text("UPDATE resource SET max_projects_per_day = 2 WHERE kind = 'human'"))
            conn.commit()
        if "available_from" not in resource_cols:
            conn.execute(text("ALTER TABLE resource ADD COLUMN available_from TEXT"))
            conn.execute(text("ALTER TABLE resource ADD COLUMN available_to TEXT"))
            conn.execute(text("ALTER TABLE resource ADD COLUMN available_days INTEGER"))
            conn.execute(text(
                "UPDATE resource SET available_from='09:00', available_to='17:00', "
                "available_days=31 WHERE kind='human'"
            ))
            conn.execute(text("UPDATE resource SET capacity=NULL WHERE kind='human'"))
            conn.commit()

        # Backfill any resources still missing availability — covers DBs where the
        # columns exist but were never populated (e.g. cpu/gpu from earlier migrations).
        conn.execute(text(
            "UPDATE resource SET available_from='09:00', available_to='17:00', available_days=31 "
            "WHERE available_from IS NULL AND kind='human'"
        ))
        conn.execute(text(
            "UPDATE resource SET available_from='00:00', available_to='23:59', available_days=127 "
            "WHERE available_from IS NULL AND kind IN ('ai', 'cpu', 'gpu')"
        ))
        conn.commit()

        for col in ("start_date", "end_date"):
            conn.execute(text(
                f"UPDATE task SET {col} = {col} || ' 00:00:00' "
                f"WHERE {col} IS NOT NULL AND length({col}) = 10"
            ))
        conn.commit()

        # The old schema had `load FLOAT NOT NULL` on task. The model no longer
        # has this field, so SQLAlchemy's INSERTs omit it and SQLite raises
        # "NOT NULL constraint failed". Drop it via table recreation (safer than
        # ALTER TABLE DROP COLUMN which requires SQLite ≥ 3.35 and may not be
        # available in all Docker base images).
        result = conn.execute(text("PRAGMA table_info(task)"))
        task_info = list(result)
        load_col = next((r for r in task_info if r[1] == 'load'), None)
        if load_col is not None:
            existing = {r[1] for r in task_info}
            keep = [c for c in [
                'id', 'title', 'description', 'status', 'start_date', 'end_date',
                'duration', 'command', 'exit_code', 'log_tail', 'project_id', 'depends_on_id',
            ] if c in existing]
            cols = ', '.join(keep)
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text("DROP TABLE IF EXISTS task_new"))
            conn.execute(text("""
                CREATE TABLE task_new (
                    id            INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                    title         VARCHAR NOT NULL,
                    description   TEXT,
                    status        VARCHAR(11) NOT NULL,
                    start_date    DATE,
                    end_date      DATE,
                    duration      REAL,
                    command       TEXT,
                    exit_code     INTEGER,
                    log_tail      TEXT,
                    project_id    INTEGER NOT NULL REFERENCES project(id),
                    depends_on_id INTEGER REFERENCES task(id)
                )
            """))
            conn.execute(text(f"INSERT INTO task_new ({cols}) SELECT {cols} FROM task"))
            conn.execute(text("DROP TABLE task"))
            conn.execute(text("ALTER TABLE task_new RENAME TO task"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_project_id ON task (project_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_depends_on_id ON task (depends_on_id)"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()

        # Migrate task.resource_id → taskresource join table (idempotent via INSERT OR IGNORE).
        # The taskresource table is created by create_db_and_tables; this only copies data
        # from the old single-resource FK column on DBs that pre-date multi-resource support.
        result = conn.execute(text("PRAGMA table_info(task)"))
        if "resource_id" in {row[1] for row in result}:
            conn.execute(text("""
                INSERT OR IGNORE INTO taskresource (task_id, resource_id)
                SELECT id, resource_id FROM task WHERE resource_id IS NOT NULL
            """))
            conn.commit()

        result = conn.execute(text("PRAGMA table_info(task)"))
        task_cols3 = {row[1] for row in result}
        if "dependency_broken" not in task_cols3:
            conn.execute(text("ALTER TABLE task ADD COLUMN dependency_broken INTEGER NOT NULL DEFAULT 0"))
            conn.commit()

        # cyclestep.command added after the cycles feature shipped without it.
        result = conn.execute(text("PRAGMA table_info(cyclestep)"))
        cyclestep_cols = {row[1] for row in result}
        if cyclestep_cols and "command" not in cyclestep_cols:
            conn.execute(text("ALTER TABLE cyclestep ADD COLUMN command TEXT"))
            conn.commit()

        # resourcecalblock.uid added after the block-calendar feature shipped.
        # Existing rows keep their original href (block-{id}@trundlr) so already-
        # synced blocks don't churn; new rows store the client's resource name.
        result = conn.execute(text("PRAGMA table_info(resourcecalblock)"))
        rcb_cols = {row[1] for row in result}
        if rcb_cols and "uid" not in rcb_cols:
            conn.execute(text("ALTER TABLE resourcecalblock ADD COLUMN uid TEXT"))
            conn.execute(text(
                "UPDATE resourcecalblock SET uid = 'block-' || id || '@trundlr' WHERE uid IS NULL"
            ))
            conn.commit()

        result = conn.execute(text("PRAGMA table_info(appsettings)"))
        appsettings_cols = {row[1] for row in result}
        if "caldav_default_project_id" not in appsettings_cols:
            conn.execute(text("ALTER TABLE appsettings ADD COLUMN caldav_default_project_id INTEGER REFERENCES project(id)"))
            conn.commit()
        for col, ddl in [
            ("notify_email",  "TEXT"),
            ("smtp_host",     "TEXT"),
            ("smtp_port",     "INTEGER NOT NULL DEFAULT 587"),
            ("smtp_user",     "TEXT"),
            ("smtp_password", "TEXT"),
            ("smtp_from",     "TEXT"),
            ("smtp_tls",      "INTEGER NOT NULL DEFAULT 1"),
            ("runner_folder", "TEXT"),
            ("lane_settle_minutes", "INTEGER NOT NULL DEFAULT 5"),
            ("auto_reflow_minutes", "INTEGER NOT NULL DEFAULT 60"),
            ("age_priority_days", "INTEGER NOT NULL DEFAULT 7"),
        ]:
            if col not in appsettings_cols:
                conn.execute(text(f"ALTER TABLE appsettings ADD COLUMN {col} {ddl}"))
        conn.commit()

        result = conn.execute(text("PRAGMA table_info(project)"))
        project_cols2 = {row[1] for row in result}
        if "priority" not in project_cols2:
            conn.execute(text("ALTER TABLE project ADD COLUMN priority INTEGER NOT NULL DEFAULT 3"))
            conn.commit()
        if "notes" not in project_cols2:
            conn.execute(text("ALTER TABLE project ADD COLUMN notes TEXT"))
            conn.commit()
        if "directory" in project_cols2:
            # Merge directory into folder (folder takes precedence if already set), then drop.
            conn.execute(text(
                "UPDATE project SET folder = directory WHERE folder IS NULL AND directory IS NOT NULL"
            ))
            conn.execute(text("ALTER TABLE project DROP COLUMN directory"))
            conn.commit()

        _migrate_single_dependency(conn)

        result = conn.execute(text("PRAGMA table_info(task)"))
        task_cols2 = {row[1] for row in result}
        if "command" not in task_cols2:
            conn.execute(text("ALTER TABLE task ADD COLUMN command TEXT"))
            conn.commit()
        if "exit_code" not in task_cols2:
            conn.execute(text("ALTER TABLE task ADD COLUMN exit_code INTEGER"))
            conn.commit()
        if "log_tail" not in task_cols2:
            conn.execute(text("ALTER TABLE task ADD COLUMN log_tail TEXT"))
            conn.commit()
        for col in ("eligible_since", "drain_since"):
            if col not in task_cols2:
                conn.execute(text(f"ALTER TABLE task ADD COLUMN {col} DATETIME"))
        if "pool_id" not in task_cols2:
            conn.execute(text("ALTER TABLE task ADD COLUMN pool_id INTEGER REFERENCES resource(id)"))
        if "worked_hours" not in task_cols2:
            conn.execute(text("ALTER TABLE task ADD COLUMN worked_hours REAL"))
        if "notify" not in task_cols2:
            conn.execute(text("ALTER TABLE task ADD COLUMN notify INTEGER NOT NULL DEFAULT 0"))
        if "eligible_since" not in task_cols2:
            _backfill_eligible_since(conn)
        conn.commit()


def _migrate_single_dependency(conn) -> None:
    """Move the old single task.depends_on_id into the taskdependency table.

    The column stays (SQLite can't drop a referenced column cheaply) but is
    emptied once copied, so re-running never re-adds a link removed since.
    """
    tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
    if "taskdependency" not in tables:
        return
    cols = {row[1] for row in conn.execute(text("PRAGMA table_info(task)"))}
    if "depends_on_id" not in cols:
        return
    conn.execute(text("""
        INSERT OR IGNORE INTO taskdependency (task_id, depends_on_id)
        SELECT id, depends_on_id FROM task
        WHERE depends_on_id IS NOT NULL AND depends_on_id IN (SELECT id FROM task)
    """))
    conn.execute(text("UPDATE task SET depends_on_id = NULL WHERE depends_on_id IS NOT NULL"))
    conn.commit()


def _backfill_eligible_since(conn) -> None:
    """Estimate how long each ready todo task has already waited, so age
    priority applies from the first re-flow rather than a week later.

    Tasks have no creation time, but ids only grow and a claimed task's
    start_date is when it actually ran. So a task was created no later than the
    earliest start of any higher-id task that has run: a lower bound on its
    wait. If its dependencies finished later than that, it was ready from then.
    Tasks with no such bound are left for re-flow to stamp with the current time.
    """
    rows = conn.execute(text(
        "SELECT id, status, start_date, end_date FROM task ORDER BY id"
    )).all()
    by_id = {r.id: r for r in rows}
    deps_of: dict[int, list[int]] = {}
    for task_id, dep_id in conn.execute(text("SELECT task_id, depends_on_id FROM taskdependency")):
        deps_of.setdefault(task_id, []).append(dep_id)

    def ts(value):
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    started_after: dict[int, datetime] = {}  # id → earliest run start among higher ids
    earliest = None
    for r in reversed(rows):
        if earliest is not None:
            started_after[r.id] = earliest
        if r.status in ("in_progress", "paused", "done", "error", "failed") and r.start_date:
            start = ts(r.start_date)
            earliest = start if earliest is None else min(earliest, start)

    for r in rows:
        if r.status != "todo" or r.id not in started_after:
            continue
        since = started_after[r.id]
        deps = [by_id.get(d) for d in deps_of.get(r.id, [])]
        if any(dep is None or dep.status != "done" for dep in deps):
            continue
        for dep in deps:
            if dep.end_date:
                since = max(since, ts(dep.end_date))
        conn.execute(text("UPDATE task SET eligible_since = :s WHERE id = :id"),
                     {"s": since.isoformat(sep=" "), "id": r.id})


def get_session(engine) -> Generator[Session, None, None]:
    """FastAPI dependency that yields a database session.

    Usage in routes:
        @app.get("/items")
        def read_items(session: Session = Depends(get_session)):
            ...
    """
    with Session(engine) as session:
        yield session


def init_engine(database_url: str = "sqlite:///trundlr.db"):
    """Initialize the module-level engine used by get_db. Called once on startup."""
    global _engine
    _engine = get_engine(database_url)
    return _engine


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency for route handlers; uses the module-level engine."""
    with Session(_engine) as session:
        yield session
