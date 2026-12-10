"""Spanning lanes: a resource built from others (e.g. GPU 0+1 spans GPU 0 and
GPU 1) never runs alongside them — not at claim time, not in the reflow plan —
and its eligible tasks drain the lanes it spans so it is not starved.
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.database import get_db, get_engine
from app.main import app


@pytest.fixture(name="session")
def session_fixture():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def set_fk_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture(name="client")
def client_fixture(session):
    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


_ALWAYS = {"available_from": "00:00", "available_to": "23:59", "available_days": 127}


def _gpu(client, name, spans_ids=()):
    resp = client.post("/api/resources/", json={
        "name": name, "kind": "gpu", **_ALWAYS, "spans_ids": list(spans_ids),
    })
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture(name="lanes")
def lanes_fixture(client):
    gpu0 = _gpu(client, "GPU 0")
    gpu1 = _gpu(client, "GPU 1")
    dual = _gpu(client, "GPU 0+1", spans_ids=[gpu0, gpu1])
    return gpu0, gpu1, dual


@pytest.fixture(name="project_id")
def project_id_fixture(client):
    return client.post("/api/projects/", json={"name": "P"}).json()["id"]


def _task(client, project_id, rid, title="t", **extra):
    resp = client.post("/api/tasks/", json={
        "title": title, "project_id": project_id, "resource_ids": [rid],
        "command": "echo hi", **extra,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _claim(client, rid):
    return client.post(f"/api/runner/{rid}/claim")


def _set_status(client, task_id, status):
    assert client.patch(f"/api/tasks/{task_id}", json={"status": status}).status_code == 200


# ── Spans API ────────────────────────────────────────────────────────────────

def test_spans_round_trip(client, lanes):
    gpu0, gpu1, dual = lanes
    assert client.get(f"/api/resources/{dual}").json()["spans_ids"] == [gpu0, gpu1]
    assert client.get(f"/api/resources/{gpu0}").json()["spans_ids"] == []
    listed = {r["id"]: r["spans_ids"] for r in client.get("/api/resources/").json()}
    assert listed[dual] == [gpu0, gpu1]


def test_patch_replaces_spans_and_leaves_them_when_omitted(client, lanes):
    gpu0, gpu1, dual = lanes
    client.patch(f"/api/resources/{dual}", json={"name": "Dual"})
    assert client.get(f"/api/resources/{dual}").json()["spans_ids"] == [gpu0, gpu1]
    client.patch(f"/api/resources/{dual}", json={"spans_ids": [gpu0]})
    assert client.get(f"/api/resources/{dual}").json()["spans_ids"] == [gpu0]


def test_cannot_span_self(client, lanes):
    gpu0, _, _ = lanes
    assert client.patch(f"/api/resources/{gpu0}", json={"spans_ids": [gpu0]}).status_code == 422


def test_cannot_span_missing_resource(client):
    resp = client.post("/api/resources/", json={"name": "X", "kind": "gpu", "spans_ids": [999]})
    assert resp.status_code == 404


def test_spans_are_one_level_deep(client, lanes):
    gpu0, _, dual = lanes
    # A spanning lane cannot itself be spanned...
    resp = client.post("/api/resources/", json={"name": "Y", "kind": "gpu", "spans_ids": [dual]})
    assert resp.status_code == 422
    # ...and a spanned lane cannot span others.
    other = _gpu(client, "GPU 2")
    assert client.patch(f"/api/resources/{gpu0}", json={"spans_ids": [other]}).status_code == 422


def test_deleting_a_resource_removes_its_spans(client, lanes):
    gpu0, gpu1, dual = lanes
    assert client.delete(f"/api/resources/{gpu0}").status_code == 204
    assert client.get(f"/api/resources/{dual}").json()["spans_ids"] == [gpu1]
    assert client.delete(f"/api/resources/{dual}").status_code == 204


# ── Claim exclusivity ────────────────────────────────────────────────────────

def test_single_lanes_run_in_parallel(client, lanes, project_id):
    gpu0, gpu1, _ = lanes
    _task(client, project_id, gpu0)
    _task(client, project_id, gpu1)
    assert _claim(client, gpu0).status_code == 200
    assert _claim(client, gpu1).status_code == 200


def test_dual_waits_while_a_single_lane_is_busy(client, lanes, project_id):
    gpu0, _, dual = lanes
    a = _task(client, project_id, gpu0)
    _task(client, project_id, dual)
    _set_status(client, a, "in_progress")
    resp = _claim(client, dual)
    assert resp.status_code == 204
    assert resp.headers["X-Runner-Idle"] == f"conflict-busy:{gpu0}:{a}"


def test_paused_task_also_holds_conflicting_lanes(client, lanes, project_id):
    gpu0, _, dual = lanes
    a = _task(client, project_id, gpu0)
    _task(client, project_id, dual)
    _set_status(client, a, "paused")
    assert _claim(client, dual).status_code == 204


def test_single_lanes_wait_while_dual_runs(client, lanes, project_id):
    gpu0, gpu1, dual = lanes
    d = _task(client, project_id, dual)
    _task(client, project_id, gpu0)
    _task(client, project_id, gpu1)
    _set_status(client, d, "in_progress")
    for rid in (gpu0, gpu1):
        resp = _claim(client, rid)
        assert resp.status_code == 204
        assert resp.headers["X-Runner-Idle"] == f"conflict-busy:{dual}:{d}"


def test_dual_claims_when_single_lanes_are_idle(client, lanes, project_id):
    _, _, dual = lanes
    d = _task(client, project_id, dual)
    resp = _claim(client, dual)
    assert resp.status_code == 200
    assert resp.json()["id"] == d


# ── Starvation ───────────────────────────────────────────────────────────────

def test_eligible_dual_task_drains_single_lanes(client, lanes, project_id):
    gpu0, gpu1, dual = lanes
    running = _task(client, project_id, gpu0, title="long gpu0 job")
    _set_status(client, running, "in_progress")
    d = _task(client, project_id, dual)
    # Pinned so the reflow on the next create keeps its (overdue) start time.
    client.patch(f"/api/tasks/{d}", json={"start_date": "2020-01-01T00:00:00",
                                          "end_date": "2020-01-01T01:00:00",
                                          "pinned": True})
    _task(client, project_id, gpu1, title="next gpu1 job")

    # GPU 1 is idle and has work, but must make way for the waiting dual task.
    resp = _claim(client, gpu1)
    assert resp.status_code == 204
    assert resp.headers["X-Runner-Idle"] == f"draining-for:{d}"

    # When GPU 0's job ends the dual task runs, then the single lanes resume.
    _set_status(client, running, "done")
    assert _claim(client, dual).json()["id"] == d
    assert _claim(client, gpu1).status_code == 204
    _set_status(client, d, "done")
    assert _claim(client, gpu1).status_code == 200


def test_dual_task_before_its_start_does_not_drain(client, lanes, project_id):
    gpu0, _, dual = lanes
    d = _task(client, project_id, dual)
    future = (datetime.now() + timedelta(days=30)).replace(microsecond=0)
    client.patch(f"/api/tasks/{d}", json={
        "start_date": future.isoformat(), "end_date": (future + timedelta(hours=1)).isoformat(),
        "pinned": True,
    })
    _task(client, project_id, gpu0)
    assert _claim(client, gpu0).status_code == 200


def test_dual_task_with_unmet_dependency_does_not_drain(client, lanes, project_id):
    gpu0, _, dual = lanes
    upstream = _task(client, project_id, gpu0, title="upstream")
    _task(client, project_id, dual, depends_on_ids=[upstream])
    assert _claim(client, gpu0).json()["id"] == upstream


def test_unrelated_lanes_are_unaffected(client, lanes, project_id):
    _, _, dual = lanes
    cpu = client.post("/api/resources/", json={"name": "CPU", "kind": "cpu", **_ALWAYS}).json()["id"]
    d = _task(client, project_id, dual)
    _set_status(client, d, "in_progress")
    _task(client, project_id, cpu)
    assert _claim(client, cpu).status_code == 200


# ── Reflow ───────────────────────────────────────────────────────────────────

def _interval(client, task_id):
    t = client.get(f"/api/tasks/{task_id}").json()
    return datetime.fromisoformat(t["start_date"]), datetime.fromisoformat(t["end_date"])


def _overlap(a, b):
    return a[0] < b[1] and b[0] < a[1]


def test_reflow_serialises_dual_against_single_lanes(client, lanes, project_id):
    gpu0, gpu1, dual = lanes
    a = _task(client, project_id, gpu0, duration=2)
    b = _task(client, project_id, gpu1, duration=2)
    d = _task(client, project_id, dual, duration=2)
    assert client.post("/api/schedule/reflow").status_code == 200

    ia, ib, idual = _interval(client, a), _interval(client, b), _interval(client, d)
    assert _overlap(ia, ib)          # single lanes share no hardware
    assert not _overlap(idual, ia)   # the dual lane uses both cards
    assert not _overlap(idual, ib)


def test_reflow_routes_single_lane_work_around_running_dual(client, lanes, project_id):
    gpu0, _, dual = lanes
    d = _task(client, project_id, dual, duration=3)
    assert _claim(client, dual).status_code == 200  # now in_progress, fixed in place
    a = _task(client, project_id, gpu0, duration=1)
    client.post("/api/schedule/reflow")
    assert not _overlap(_interval(client, a), _interval(client, d))


# ── SQLite concurrency ───────────────────────────────────────────────────────

def test_file_database_uses_wal_so_reads_pass_a_pending_write(tmp_path):
    engine = get_engine(f"sqlite:///{tmp_path / 'wal.db'}")
    with engine.connect() as c:
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        c.execute(text("CREATE TABLE t (x INTEGER)"))
        c.commit()

    with engine.connect() as writer, engine.connect() as reader:
        writer.execute(text("BEGIN IMMEDIATE"))
        writer.execute(text("INSERT INTO t VALUES (1)"))
        # In the rollback journal this read would wait on the writer's lock.
        assert reader.execute(text("SELECT count(*) FROM t")).scalar() == 0
        writer.execute(text("COMMIT"))


# ── Settle time between conflicting lanes ────────────────────────────────────

def _finish(client, task_id, minutes_ago):
    """Mark a task done as a runner would: status plus its actual end time."""
    end = (datetime.now() - timedelta(minutes=minutes_ago)).replace(microsecond=0)
    resp = client.patch(f"/api/tasks/{task_id}", json={
        "status": "done", "start_date": (end - timedelta(hours=1)).isoformat(),
        "end_date": end.isoformat(),
    })
    assert resp.status_code == 200


def _settle(client, minutes):
    assert client.patch("/api/settings/", json={"lane_settle_minutes": minutes}).status_code == 200


def test_settle_time_defaults_to_five_minutes(client):
    assert client.get("/api/settings/").json()["lane_settle_minutes"] == 5


def test_dual_waits_for_settle_after_single_lane_task(client, lanes, project_id):
    gpu0, _, dual = lanes
    a = _task(client, project_id, gpu0)
    _finish(client, a, minutes_ago=1)
    _task(client, project_id, dual)
    resp = _claim(client, dual)
    assert resp.status_code == 204
    assert resp.headers["X-Runner-Idle"].startswith(f"settling:{gpu0}:until-")


def test_single_lane_waits_for_settle_after_dual_task(client, lanes, project_id):
    gpu0, _, dual = lanes
    d = _task(client, project_id, dual)
    _finish(client, d, minutes_ago=1)
    _task(client, project_id, gpu0)
    assert _claim(client, gpu0).headers["X-Runner-Idle"].startswith(f"settling:{dual}:")


def test_claims_once_settled(client, lanes, project_id):
    gpu0, _, dual = lanes
    a = _task(client, project_id, gpu0)
    _finish(client, a, minutes_ago=6)
    _task(client, project_id, dual)
    assert _claim(client, dual).status_code == 200


def test_same_lane_and_parallel_lanes_never_settle(client, lanes, project_id):
    gpu0, gpu1, _ = lanes
    a = _task(client, project_id, gpu0)
    _finish(client, a, minutes_ago=0)
    _task(client, project_id, gpu0)
    _task(client, project_id, gpu1)
    assert _claim(client, gpu0).status_code == 200
    assert _claim(client, gpu1).status_code == 200


def test_settle_zero_disables(client, lanes, project_id):
    gpu0, _, dual = lanes
    _settle(client, 0)
    a = _task(client, project_id, gpu0)
    _finish(client, a, minutes_ago=0)
    _task(client, project_id, dual)
    assert _claim(client, dual).status_code == 200


def test_future_end_date_is_not_a_finish(client, lanes, project_id):
    gpu0, _, dual = lanes
    a = _task(client, project_id, gpu0)
    _finish(client, a, minutes_ago=-60)  # marked done by hand with its planned end
    _task(client, project_id, dual)
    assert _claim(client, dual).status_code == 200


def test_settle_minutes_bounds(client):
    assert client.patch("/api/settings/", json={"lane_settle_minutes": -1}).status_code == 422
    assert client.patch("/api/settings/", json={"lane_settle_minutes": 121}).status_code == 422


# ── Runner commands: env and folder ──────────────────────────────────────────

def test_runner_env_round_trip_and_normalised(client):
    resp = client.post("/api/resources/", json={
        "name": "G", "kind": "gpu",
        "runner_env": "OLLAMA_URL=http://localhost:11435\n\n  CUDA_VISIBLE_DEVICES=GPU-a,GPU-b  \n",
    })
    assert resp.status_code == 201
    rid = resp.json()["id"]
    assert resp.json()["runner_env"] == "OLLAMA_URL=http://localhost:11435\nCUDA_VISIBLE_DEVICES=GPU-a,GPU-b"
    client.patch(f"/api/resources/{rid}", json={"runner_env": ""})
    assert client.get(f"/api/resources/{rid}").json()["runner_env"] is None


@pytest.mark.parametrize("bad", ["not an assignment", "1BAD=x", "=value", "A B=c"])
def test_runner_env_rejects_non_assignments(client, bad):
    resp = client.post("/api/resources/", json={"name": "G", "kind": "gpu", "runner_env": bad})
    assert resp.status_code == 422


def test_runner_folder_round_trip(client):
    client.patch("/api/settings/", json={"runner_folder": "/srv/trundlr"})
    assert client.get("/api/settings/").json()["runner_folder"] == "/srv/trundlr"


# ── Dual tasks are not bumped (sticky drain, look-ahead, re-flow on claim) ───

def _utcnow():
    # No settings row → the app timezone is UTC.
    return datetime.utcnow().replace(microsecond=0)


def _start(client, task_id):
    return datetime.fromisoformat(client.get(f"/api/tasks/{task_id}").json()["start_date"])


def _end(client, task_id):
    return datetime.fromisoformat(client.get(f"/api/tasks/{task_id}").json()["end_date"])


def _row(session, task_id):
    from app.models import Task
    session.expire_all()
    return session.get(Task, task_id)


def test_long_single_task_yields_to_a_planned_dual_task(client, lanes, project_id):
    gpu0, gpu1, dual = lanes
    _settle(client, 0)
    a = _task(client, project_id, gpu1, title="A", duration=2)
    assert _claim(client, gpu1).json()["id"] == a
    d = _task(client, project_id, dual, title="D", duration=1)
    s = _task(client, project_id, gpu0, title="S", duration=8)

    # S would still be running when D is due to start (when A ends), so GPU 0
    # holds back instead of bumping D by eight hours.
    resp = _claim(client, gpu0)
    assert resp.status_code == 204
    assert resp.headers["X-Runner-Idle"] == f"yielding-for:{d}"

    # Work short enough to finish first still runs (backfill).
    short = _task(client, project_id, gpu0, title="short", duration=0.5)
    assert _claim(client, gpu0).json()["id"] == short

    _set_status(client, short, "done")
    _set_status(client, a, "done")
    assert _claim(client, dual).json()["id"] == d
    _set_status(client, d, "done")
    assert _claim(client, gpu0).json()["id"] == s


def test_drain_survives_a_reflow(client, session, lanes, project_id):
    gpu0, gpu1, dual = lanes
    running = _task(client, project_id, gpu0, title="long gpu0 job", duration=5)
    assert _claim(client, gpu0).json()["id"] == running
    d = _task(client, project_id, dual)
    client.patch(f"/api/tasks/{d}", json={"start_date": "2020-01-01T00:00:00",
                                          "end_date": "2020-01-01T01:00:00", "pinned": True})
    _task(client, project_id, gpu1, title="next gpu1 job", duration=0.5)
    assert _claim(client, gpu1).headers["X-Runner-Idle"] == f"draining-for:{d}"
    assert _row(session, d).drain_since is not None

    # Unpinned, a re-flow plans D after the running job, in the future. The
    # drain holds anyway; before, GPU 1 would have claimed and bumped D again.
    client.patch(f"/api/tasks/{d}", json={"pinned": False})
    client.post("/api/schedule/reflow")
    assert _start(client, d) > _utcnow()
    assert _claim(client, gpu1).headers["X-Runner-Idle"] == f"draining-for:{d}"


def test_drain_clears_when_the_dual_task_starts(client, session, lanes, project_id):
    gpu0, gpu1, dual = lanes
    _settle(client, 0)
    running = _task(client, project_id, gpu0)
    assert _claim(client, gpu0).status_code == 200
    d = _task(client, project_id, dual)
    client.patch(f"/api/tasks/{d}", json={"start_date": "2020-01-01T00:00:00",
                                          "end_date": "2020-01-01T01:00:00", "pinned": True})
    _task(client, project_id, gpu1)
    _claim(client, gpu1)
    _set_status(client, running, "done")
    assert _claim(client, dual).json()["id"] == d
    assert _row(session, d).drain_since is None


def test_reflow_drops_a_stale_drain(client, session, lanes, project_id):
    gpu0, _, dual = lanes
    _task(client, project_id, gpu0)
    _claim(client, gpu0)
    d = _task(client, project_id, dual)
    client.patch(f"/api/tasks/{d}", json={"start_date": "2020-01-01T00:00:00",
                                          "end_date": "2020-01-01T01:00:00", "pinned": True})
    _claim(client, gpu0)
    _claim(client, _gpu(client, "unrelated"))
    # Moved off the spanning lane: no longer a dual task, so no longer draining.
    client.patch(f"/api/tasks/{d}", json={"resource_ids": [gpu0]})
    client.post("/api/schedule/reflow")
    assert _row(session, d).drain_since is None


def test_reflow_places_a_draining_dual_task_first(client, lanes, project_id):
    gpu0, gpu1, dual = lanes
    running = _task(client, project_id, gpu1, title="gpu1 job", duration=2)
    assert _claim(client, gpu1).json()["id"] == running
    d = _task(client, project_id, dual)
    client.patch(f"/api/tasks/{d}", json={"start_date": "2020-01-01T00:00:00",
                                          "end_date": "2020-01-01T01:00:00", "pinned": True})
    _task(client, project_id, gpu0, title="filler", duration=0.5)
    assert _claim(client, gpu0).headers["X-Runner-Idle"] == f"draining-for:{d}"
    client.patch(f"/api/tasks/{d}", json={"pinned": False})

    # New, higher-priority single-lane work can't push the draining task back.
    urgent = client.post("/api/projects/", json={"name": "Urgent", "priority": 1}).json()["id"]
    hot = _task(client, urgent, gpu0, title="hot", duration=8)
    client.post("/api/schedule/reflow")
    assert _start(client, d) <= _end(client, running) + timedelta(minutes=1)
    assert _start(client, hot) >= _end(client, d)


def test_a_claim_replans_the_dual_task(client, lanes, project_id):
    gpu0, gpu1, dual = lanes
    soon = _utcnow() + timedelta(hours=1)
    a = _task(client, project_id, gpu1, title="A", duration=2)
    client.patch(f"/api/tasks/{a}", json={"start_date": soon.isoformat(),
                                          "end_date": (soon + timedelta(hours=2)).isoformat(),
                                          "pinned": True})
    d = _task(client, project_id, dual, title="D", duration=3)  # too long for the gap before A
    assert _start(client, d) >= soon + timedelta(hours=2) - timedelta(minutes=1)

    # A starts an hour early, so D can too; the claim re-plans straight away.
    assert _claim(client, gpu1).json()["id"] == a
    assert abs(_start(client, d) - _end(client, a)) < timedelta(minutes=2)


def test_reflow_plans_dual_work_ahead_of_same_priority_single_work(client, lanes, project_id):
    gpu0, _, dual = lanes
    single = _task(client, project_id, gpu0, title="single", duration=2)
    d = _task(client, project_id, dual, title="dual", duration=1)
    client.post("/api/schedule/reflow")
    assert _start(client, d) < _start(client, single)


def test_no_spanning_lanes_means_no_look_ahead(client, project_id):
    gpu = _gpu(client, "lone GPU")
    t = _task(client, project_id, gpu, duration=100)
    assert _claim(client, gpu).json()["id"] == t


def test_a_failed_reflow_does_not_fail_the_claim(client, project_id, monkeypatch):
    import app.routers.runner as runner_router

    def boom(_session):
        raise RuntimeError("reflow broke")

    monkeypatch.setattr(runner_router, "run_reflow", boom)
    gpu = _gpu(client, "GPU")
    t = _task(client, project_id, gpu)
    resp = _claim(client, gpu)
    assert resp.status_code == 200 and resp.json()["id"] == t
    assert client.get(f"/api/tasks/{t}").json()["status"] == "in_progress"


# ── Runner results after the start moved (task 1170) ─────────────────────────

def _stale_start(client, gpu, project_id):
    """A claimed task whose start a calendar client then moved past its real end."""
    t = _task(client, project_id, gpu)
    assert _claim(client, gpu).json()["id"] == t
    later = (_utcnow() + timedelta(hours=3)).isoformat()
    client.patch(f"/api/tasks/{t}", json={"start_date": later})
    return t


def test_a_result_ending_before_a_moved_start_is_accepted(client, project_id):
    gpu = _gpu(client, "GPU")
    t = _stale_start(client, gpu, project_id)
    end = _utcnow()
    resp = client.patch(f"/api/tasks/{t}", json={
        "status": "done", "exit_code": 0, "end_date": end.isoformat(), "duration": 0.5})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "done"
    assert _start(client, t) == end - timedelta(minutes=30)


def test_the_runners_status_only_fallback_is_accepted_too(client, project_id):
    gpu = _gpu(client, "GPU")
    t = _stale_start(client, gpu, project_id)
    end = _utcnow()
    resp = client.patch(f"/api/tasks/{t}", json={
        "status": "failed", "exit_code": 1, "end_date": end.isoformat()})
    assert resp.status_code == 200, resp.text
    assert _start(client, t) == end


def test_an_ordinary_edit_ending_before_its_start_is_still_refused(client, project_id):
    gpu = _gpu(client, "GPU")
    t = _task(client, project_id, gpu)
    resp = client.patch(f"/api/tasks/{t}", json={
        "start_date": "2026-07-01T10:00:00", "end_date": "2026-07-01T09:00:00"})
    assert resp.status_code == 422


# ── error (needs attention) vs failed (dealt with) — task 1333 ───────────────

def test_a_runner_failure_lands_in_error(client, project_id):
    gpu = _gpu(client, "GPU")
    t = _task(client, project_id, gpu)
    _claim(client, gpu)
    resp = client.patch(f"/api/tasks/{t}", json={"status": "failed", "exit_code": 1})
    assert resp.json()["status"] == "error"


def test_error_can_be_moved_on_to_failed(client, project_id):
    gpu = _gpu(client, "GPU")
    t = _task(client, project_id, gpu)
    _claim(client, gpu)
    client.patch(f"/api/tasks/{t}", json={"status": "failed", "exit_code": 1})
    resp = client.patch(f"/api/tasks/{t}", json={"status": "failed"})
    assert resp.json()["status"] == "failed"
    assert resp.json()["exit_code"] == 1


def test_stale_reset_lands_in_error(client, project_id):
    gpu = _gpu(client, "GPU")
    t = _task(client, project_id, gpu)
    _claim(client, gpu)
    assert client.post(f"/api/runner/{gpu}/reset-stale").json() == {"reset": 1}
    assert client.get(f"/api/tasks/{t}").json()["status"] == "error"


@pytest.mark.parametrize("status", ["error", "failed"])
def test_only_done_satisfies_a_dependency(client, project_id, status):
    gpu = _gpu(client, "GPU")
    up = _task(client, project_id, gpu, title="up")
    down = _task(client, project_id, gpu, title="down", depends_on_ids=[up])
    _set_status(client, up, status)
    resp = _claim(client, gpu)
    assert resp.status_code == 204 and resp.headers["X-Runner-Idle"].startswith(f"waiting-dep:{down}")


def test_error_and_failed_lanes_settle_like_done(client, lanes, project_id):
    gpu0, _, dual = lanes
    t = _task(client, project_id, gpu0)
    _claim(client, gpu0)
    client.patch(f"/api/tasks/{t}", json={"status": "failed", "exit_code": 1,
                                          "end_date": (_utcnow() - timedelta(minutes=1)).isoformat()})
    _task(client, project_id, dual)
    assert _claim(client, dual).headers["X-Runner-Idle"].startswith("settling:")


# ── Settle sees a finish earlier in the same minute (incident 2026-11-10) ────

def test_settle_sees_a_finish_earlier_in_the_same_minute(client, lanes, project_id, monkeypatch):
    """1570 (both cards) ended 12:07:28; pool lanes claimed at 12:07:40. A
    minute-truncated now (12:07:00) read that end as a future plan and skipped
    the settle, so both started on cards still full of llama3.3."""
    import app.routers.runner as runner_router
    fixed = datetime(2026, 11, 10, 12, 7, 40)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.replace(tzinfo=tz) if tz else fixed

    gpu0, _, dual = lanes
    d = _task(client, project_id, dual)
    assert client.patch(f"/api/tasks/{d}", json={
        "status": "done", "start_date": "2026-11-10T09:55:00",
        "end_date": "2026-11-10T12:07:28"}).status_code == 200
    _task(client, project_id, gpu0)
    monkeypatch.setattr(runner_router, "datetime", Clock)
    resp = _claim(client, gpu0)
    assert resp.status_code == 204
    assert resp.headers["X-Runner-Idle"] == f"settling:{dual}:until-12:12"


# ── Unload before start: which Ollama instances a claim lists ────────────────

def _ollama(client, rid, url):
    env = f"OLLAMA_URL={url}\nCUDA_VISIBLE_DEVICES=x"
    assert client.patch(f"/api/resources/{rid}", json={"runner_env": env}).status_code == 200


@pytest.fixture(name="ollama_lanes")
def ollama_lanes_fixture(client, lanes):
    gpu0, gpu1, dual = lanes
    _ollama(client, gpu0, "http://localhost:11434")
    _ollama(client, gpu1, "http://localhost:11435")
    _ollama(client, dual, "http://localhost:11436")
    _settle(client, 0)
    return lanes


def test_single_lane_unloads_its_own_and_the_dual_instance(client, ollama_lanes, project_id):
    gpu0, gpu1, _ = ollama_lanes
    _task(client, project_id, gpu0)
    _task(client, project_id, gpu1)
    assert _claim(client, gpu0).json()["unload_urls"] == [
        "http://localhost:11434", "http://localhost:11436"]
    assert _claim(client, gpu1).json()["unload_urls"] == [
        "http://localhost:11435", "http://localhost:11436"]


def test_dual_lane_unloads_all_three(client, ollama_lanes, project_id):
    _, _, dual = ollama_lanes
    _task(client, project_id, dual)
    assert _claim(client, dual).json()["unload_urls"] == [
        "http://localhost:11436", "http://localhost:11434", "http://localhost:11435"]


def test_pool_task_unloads_the_lane_it_lands_on(client, ollama_lanes, project_id):
    gpu0, gpu1, _ = ollama_lanes
    pool = client.post("/api/resources/", json={
        "name": "GPU pool", "kind": "gpu", **_ALWAYS, "member_ids": [gpu0, gpu1]}).json()["id"]
    _task(client, project_id, pool)
    assert _claim(client, gpu1).json()["unload_urls"] == [
        "http://localhost:11435", "http://localhost:11436"]


def test_lane_without_ollama_url_unloads_nothing(client, lanes, project_id):
    gpu0, _, _ = lanes
    _task(client, project_id, gpu0)
    assert _claim(client, gpu0).json()["unload_urls"] == []
