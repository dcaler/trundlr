"""Projects-per-day cap: a person works on at most N different projects a day,
so re-flow spreads tasks from many projects over several days (a GPU lane has
no cap and keeps packing them)."""

from collections import defaultdict
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.database import apply_migrations, create_db_and_tables, get_db, get_engine
from app.main import app
from app.models import Project, Resource, ResourceKind, Task, TaskResource
from app.scheduling import reflow_schedule


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _person(s, cap=2, kind=ResourceKind.human):
    # A working day, every day of the week, so each 1-hour task sits in one day.
    r = Resource(name="Cale", kind=kind, available_from="09:00", available_to="17:00",
                 available_days=127, max_projects_per_day=cap)
    s.add(r)
    s.commit()
    s.refresh(r)
    return r


def _projects(s, n):
    ps = [Project(name=f"P{i}") for i in range(n)]
    s.add_all(ps)
    s.commit()
    return ps


def _task(s, project, resource, **kw):
    t = Task(title=kw.pop("title", "t"), project_id=project.id, duration=kw.pop("duration", 1.0), **kw)
    s.add(t)
    s.commit()
    s.refresh(t)
    s.add(TaskResource(task_id=t.id, resource_id=resource.id))
    s.commit()
    return t


def _projects_by_day(tasks):
    days = defaultdict(set)
    for t in tasks:
        days[t.start_date.date()].add(t.project_id)
    return days


def test_five_projects_spread_two_a_day(session):
    me = _person(session)
    tasks = [_task(session, p, me) for p in _projects(session, 5)]
    reflow_schedule(session)
    days = _projects_by_day(tasks)
    assert all(len(ps) <= 2 for ps in days.values())
    assert len(days) == 3


def test_more_work_on_a_project_already_that_day_still_fits(session):
    me = _person(session)
    a, b, c = _projects(session, 3)
    tasks = [_task(session, a, me), _task(session, a, me), _task(session, b, me),
             _task(session, a, me)]
    later = _task(session, c, me)
    reflow_schedule(session)
    assert len({t.start_date.date() for t in tasks}) == 1
    assert later.start_date.date() > tasks[0].start_date.date()


def test_no_cap_packs_one_day(session):
    me = _person(session, cap=None)
    tasks = [_task(session, p, me) for p in _projects(session, 5)]
    reflow_schedule(session)
    assert len(_projects_by_day(tasks)) == 1


def test_pinned_tasks_count_and_are_not_moved(session):
    me = _person(session)
    x, y, z = _projects(session, 3)
    day = (datetime.now() + timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
    pins = [_task(session, p, me, pinned=True, start_date=day + timedelta(hours=i),
                  end_date=day + timedelta(hours=i + 1)) for i, p in enumerate((x, y, z))]
    reflow_schedule(session)
    # Three pinned projects on one day: over the cap, but pins stay put.
    assert [p.start_date for p in pins] == [day + timedelta(hours=i) for i in range(3)]
    # Work from x still joins that day; nothing from a fourth project would.
    more_x = _task(session, x, me, title="more x")
    reflow_schedule(session)
    assert more_x.start_date is not None


def test_full_day_pushes_a_third_project_to_the_next_day(session):
    me = _person(session)
    x, y, z = _projects(session, 3)
    day = (datetime.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    # Today and tomorrow are both full with x and y.
    for d in (datetime.now().replace(hour=9, minute=0, second=0, microsecond=0), day):
        _task(session, x, me, pinned=True, start_date=d, end_date=d + timedelta(hours=1))
        _task(session, y, me, pinned=True, start_date=d + timedelta(hours=1),
              end_date=d + timedelta(hours=2))
    same = _task(session, x, me, title="x again")
    other = _task(session, z, me, title="z")
    reflow_schedule(session)
    assert same.start_date.date() <= day.date()
    assert other.start_date.date() >= (day + timedelta(days=1)).date()


def test_gpu_with_no_cap_is_unaffected(session):
    gpu = _person(session, cap=None, kind=ResourceKind.gpu)
    tasks = [_task(session, p, gpu) for p in _projects(session, 4)]
    reflow_schedule(session)
    assert len(_projects_by_day(tasks)) == 1


# ── API and migration ────────────────────────────────────────────────────────

@pytest.fixture
def client(session):
    app.dependency_overrides[get_db] = lambda: session
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_new_person_defaults_to_two_and_machine_to_no_limit(client):
    person = client.post("/api/resources/", json={"name": "Me", "kind": "human"}).json()
    gpu = client.post("/api/resources/", json={"name": "G", "kind": "gpu"}).json()
    unlimited = client.post("/api/resources/", json={"name": "U", "kind": "human",
                                                     "max_projects_per_day": None}).json()
    assert person["max_projects_per_day"] == 2
    assert gpu["max_projects_per_day"] is None
    assert unlimited["max_projects_per_day"] is None


def test_patch_sets_and_clears_the_cap(client):
    rid = client.post("/api/resources/", json={"name": "Me", "kind": "human"}).json()["id"]
    assert client.patch(f"/api/resources/{rid}", json={"max_projects_per_day": 3}).json()[
        "max_projects_per_day"] == 3
    assert client.patch(f"/api/resources/{rid}", json={"max_projects_per_day": None}).json()[
        "max_projects_per_day"] is None
    assert client.patch(f"/api/resources/{rid}", json={"max_projects_per_day": 0}).status_code == 422


def test_migration_caps_existing_people_at_two(tmp_path):
    engine = get_engine(f"sqlite:///{tmp_path / 'old.db'}")
    create_db_and_tables(engine)
    with Session(engine) as s:
        s.add_all([Resource(name="Me", kind=ResourceKind.human),
                   Resource(name="G", kind=ResourceKind.gpu)])
        s.commit()
    with engine.connect() as c:
        c.execute(text("ALTER TABLE resource DROP COLUMN max_projects_per_day"))
        c.commit()
    apply_migrations(engine)
    with engine.connect() as c:
        rows = dict(c.execute(text("SELECT kind, max_projects_per_day FROM resource")).all())
    assert rows == {"human": 2, "gpu": None}
