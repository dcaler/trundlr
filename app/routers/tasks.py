from datetime import datetime, timedelta, timezone
from typing import List
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session, select

from app.database import get_db
from app.dependencies import (
    dependency_fields, dependency_ids, dependency_map, set_dependencies, unlink_deleted_task,
    would_cycle,
)
from app.email import send_notification
from app.models import (
    AppSettings, Project, Resource, ResourceKind, ResourcePool, Task, TaskDependency,
    TaskResource, TaskStatus,
)
from app.reflow import project_names, run_reflow
from app.schemas import TaskCreate, TaskRead, TaskSummary, TaskUpdate
from app.validation import DBId, OptionalDBIdQuery


def _reflow(session: Session) -> None:
    run_reflow(session)


def _waiting_humans(session: Session, task: Task) -> list[Task]:
    """Open tasks, assigned to a human, that depend on this one."""
    return list(session.exec(
        select(Task).distinct()
        .join(TaskDependency, TaskDependency.task_id == Task.id)
        .join(TaskResource, TaskResource.task_id == Task.id)
        .join(Resource, Resource.id == TaskResource.resource_id)
        .where(TaskDependency.depends_on_id == task.id)
        .where(Resource.kind == ResourceKind.human)
        .where(Task.status.not_in(FINISHED))
        .order_by(Task.id)
    ).all())


def _notify_status(session: Session, task: Task) -> None:
    """Email errors always; email done only for a task flagged notify or one a
    human task depends on. No email for failed: a task only gets there by
    someone moving it on from error (already emailed) or marking it by hand."""
    if task.status == TaskStatus.error:
        waiting = []
    elif task.status == TaskStatus.done:
        waiting = _waiting_humans(session, task)
        if not task.notify and not waiting:
            return
    else:
        return
    proj = session.get(Project, task.project_id)
    proj_name = proj.name if proj else f"project {task.project_id}"
    status_str = task.status.value.upper()
    lines = [f"Task: #{task.id} {task.title}", f"Project: {proj_name}", f"Status: {status_str}"]
    if task.duration is not None:
        lines.append(f"Duration: {task.duration:.2f}h")
    if task.exit_code is not None:
        lines.append(f"Exit code: {task.exit_code}")
    if waiting:
        deps = dependency_map(session, [w.id for w in waiting])
        lines.append("\nHuman tasks waiting on this one:")
        for w in waiting:
            others = [d for d in deps.get(w.id, [])
                      if d != task.id and session.get(Task, d).status != TaskStatus.done]
            state = "ready to start" if not others else \
                "still waiting on " + ", ".join(f"#{d}" for d in others)
            lines.append(f"  • #{w.id} {w.title} ({state})")
    if task.log_tail:
        snippet = "\n".join(task.log_tail.splitlines()[-10:])
        lines.append(f"\nLog (last 10 lines):\n{snippet}")
    send_notification(session, f"{status_str}: #{task.id} {task.title}", "\n".join(lines),
                      projects=[proj_name])


def _now_naive(session: Session) -> datetime:
    """Current time in the configured app timezone, as a naive datetime (matching stored task times)."""
    settings = session.get(AppSettings, 1)
    tz = ZoneInfo(settings.timezone if settings else "UTC")
    return datetime.now(tz).replace(tzinfo=None, second=0, microsecond=0)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def _return_to_pool(session: Session, task: Task) -> None:
    members = set(session.exec(
        select(ResourcePool.member_id).where(ResourcePool.pool_id == task.pool_id)
    ).all())
    if session.get(Resource, task.pool_id) is not None:
        for tr in session.exec(select(TaskResource).where(TaskResource.task_id == task.id)).all():
            if tr.resource_id in members:
                session.delete(tr)
        session.flush()
        if not session.get(TaskResource, (task.id, task.pool_id)):
            session.add(TaskResource(task_id=task.id, resource_id=task.pool_id))
    task.pool_id = None

# Statuses a task ends in (its times are what actually happened).
FINISHED = (TaskStatus.done, TaskStatus.error, TaskStatus.failed)


def _hours(start: datetime, end: datetime) -> float:
    return max((end - start).total_seconds() / 3600, 0.0)


def _keep_time(session: Session, task: Task, updates: dict) -> None:
    """Track time worked across pause and done, adding to `updates` before it is applied.

    duration holds the estimate until the task is finished, so it is never
    added to elapsed time. Hours worked before a pause are banked in worked_hours.
    A caller that sends duration itself (a runner's result) is left alone.
    """
    new = updates.get("status")
    if new is None or new == task.status or "duration" in updates:
        return
    if new == TaskStatus.paused:
        if task.status == TaskStatus.in_progress and task.start_date:
            worked = (task.worked_hours or 0) + _hours(task.start_date, _now_naive(session))
            updates["worked_hours"] = round(worked, 2)
        updates["start_date"] = None  # the clock stops; resuming sets a new start
    elif new == TaskStatus.done and updates.get("end_date") and task.status in (
            TaskStatus.in_progress, TaskStatus.paused):
        # Marked done by hand with its actual end: duration is the real time worked.
        # A paused task has no start_date, so only banked hours count.
        # Done straight from todo was never clocked, so its duration is kept.
        worked = task.worked_hours or 0
        if task.start_date:
            worked += _hours(task.start_date, updates["end_date"])
        updates["duration"] = round(worked, 2)
        updates["worked_hours"] = None
    elif new == TaskStatus.todo:
        updates["worked_hours"] = None  # a retry starts its clock from scratch


def _get_task_or_404(task_id: int, session: Session) -> Task:
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


def _resource_ids(task_id: int, session: Session) -> list[int]:
    return list(session.exec(
        select(TaskResource.resource_id).where(TaskResource.task_id == task_id)
    ).all())


def _set_resources(task_id: int, resource_ids: list[int], session: Session) -> None:
    for tr in session.exec(select(TaskResource).where(TaskResource.task_id == task_id)).all():
        session.delete(tr)
    for rid in resource_ids:
        session.add(TaskResource(task_id=task_id, resource_id=rid))


def _task_read(task: Task, session: Session) -> TaskRead:
    return TaskRead(**task.model_dump(), resource_ids=_resource_ids(task.id, session),
                    **dependency_fields(dependency_ids(session, task.id)))


def _check_dependencies(dep_ids: list[int], session: Session) -> None:
    for dep in dep_ids:
        if not session.get(Task, dep):
            raise HTTPException(status_code=404, detail=f"Dependency task {dep} not found")


# Statuses the board treats as completed (hidden unless "Show completed").
COMPLETED_STATUSES = (TaskStatus.done, TaskStatus.failed)

# Columns the list returns; log_tail is left out and never loaded.
_SUMMARY_FIELDS = [f for f in TaskSummary.model_fields
                   if f not in ("resource_ids", "depends_on_ids", "depends_on_id")]


@router.get("/", response_model=List[TaskSummary])
def list_tasks(
    project_id: int | None = OptionalDBIdQuery(),
    resource_id: int | None = OptionalDBIdQuery(),
    open_only: bool = Query(False),
    session: Session = Depends(get_db),
):
    """List tasks without log_tail. open_only=true leaves out done and failed
    tasks, except those an open task depends on (so dependencies still show)."""
    from sqlalchemy import nullslast
    from sqlalchemy.orm import load_only

    cols = [getattr(Task, f) for f in _SUMMARY_FIELDS]
    base = select(Task).options(load_only(*cols))
    stmt = base.order_by(nullslast(Task.start_date))
    if project_id is not None:
        stmt = stmt.where(Task.project_id == project_id)
    if resource_id is not None:
        stmt = stmt.join(TaskResource, Task.id == TaskResource.task_id).where(
            TaskResource.resource_id == resource_id
        )
    if open_only:
        stmt = stmt.where(Task.status.notin_(COMPLETED_STATUSES))
    tasks = list(session.exec(stmt).all())
    deps = dependency_map(session)  # one small table; read it whole

    if open_only:
        have = {t.id for t in tasks}
        dep_ids = {d for t in tasks for d in deps.get(t.id, [])} - have
        if dep_ids:
            tasks += session.exec(base.where(Task.id.in_(dep_ids))).all()
            tasks.sort(key=lambda t: (t.start_date is None, t.start_date or datetime.min))

    # Bulk-fetch all task-resource rows to avoid N+1 queries
    task_ids = [t.id for t in tasks]
    tr_rows = (
        session.exec(select(TaskResource).where(TaskResource.task_id.in_(task_ids))).all()
        if task_ids else []
    )
    rid_map: dict[int, list[int]] = {}
    for tr in tr_rows:
        rid_map.setdefault(tr.task_id, []).append(tr.resource_id)

    return [
        TaskSummary(**{f: getattr(t, f) for f in _SUMMARY_FIELDS},
                    resource_ids=rid_map.get(t.id, []),
                    **dependency_fields(deps.get(t.id, [])))
        for t in tasks
    ]


@router.post("/", response_model=TaskRead, status_code=201)
def create_task(data: TaskCreate, session: Session = Depends(get_db), skip_reflow: bool = Query(False)):
    if not session.get(Project, data.project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    for rid in data.resource_ids:
        if not session.get(Resource, rid):
            raise HTTPException(status_code=404, detail=f"Resource {rid} not found")
    dep_ids = data.all_dependency_ids()
    _check_dependencies(dep_ids, session)

    task = Task(**data.model_dump(exclude={"resource_ids", "depends_on_ids", "depends_on_id"}))
    session.add(task)
    session.flush()
    _set_resources(task.id, data.resource_ids, session)
    set_dependencies(session, task.id, dep_ids)
    session.commit()
    if not skip_reflow and data.start_date is None and data.end_date is None:
        _reflow(session)
    session.refresh(task)
    return _task_read(task, session)


@router.get("/{task_id}", response_model=TaskRead)
def get_task(task_id: int = DBId(), session: Session = Depends(get_db)):
    return _task_read(_get_task_or_404(task_id, session), session)


@router.patch("/{task_id}", response_model=TaskRead)
def update_task(
    data: TaskUpdate, task_id: int = DBId(), session: Session = Depends(get_db),
    skip_reflow: bool = Query(False),
):
    task = _get_task_or_404(task_id, session)
    updates = data.model_dump(exclude_unset=True)
    old_status = task.status

    if "resource_ids" in updates:
        for rid in updates["resource_ids"]:
            if not session.get(Resource, rid):
                raise HTTPException(status_code=404, detail=f"Resource {rid} not found")
        _set_resources(task.id, updates.pop("resource_ids"), session)
        task.pool_id = None  # placed by hand: no longer a pool task to return
    elif updates.get("status") == TaskStatus.todo and task.pool_id is not None:
        # Retrying a task a pool lane took: back onto the pool, for any member.
        _return_to_pool(session, task)

    if "depends_on_ids" in updates and "depends_on_id" in updates:
        raise HTTPException(status_code=422,
                            detail="Send depends_on_ids or the deprecated depends_on_id, not both")
    new_deps = None
    if "depends_on_ids" in updates:
        new_deps = sorted(set(updates.pop("depends_on_ids") or []))
    elif "depends_on_id" in updates:
        single = updates.pop("depends_on_id")
        new_deps = [single] if single is not None else []
    if new_deps is not None:
        _check_dependencies(new_deps, session)
        if task_id in new_deps or would_cycle(session, task_id, new_deps):
            raise HTTPException(status_code=422, detail="Setting this dependency would create a cycle")
        set_dependencies(session, task_id, new_deps)
        if new_deps:
            task.dependency_broken = False

    if "project_id" in updates:
        if not session.get(Project, updates["project_id"]):
            raise HTTPException(status_code=404, detail="Project not found")

    # Work that fails while running needs attention: it lands in error and stays
    # on the board until someone moves it on to failed. Runners report failed,
    # so this is where that happens (no runner change needed).
    if (updates.get("status") == TaskStatus.failed
            and task.status in (TaskStatus.in_progress, TaskStatus.paused)):
        updates["status"] = TaskStatus.error

    _keep_time(session, task, updates)

    for key, value in updates.items():
        setattr(task, key, value)

    # A runner's result carries the actual end but not the actual start. If the
    # start moved after the claim (e.g. a calendar client saved a stale copy of
    # the event), that end can fall before it; rejecting the result would leave
    # the task in_progress and block its lane, so back the start out of it.
    if (task.status in FINISHED
            and "end_date" in updates and "start_date" not in updates
            and task.start_date and task.end_date and task.end_date < task.start_date):
        task.start_date = task.end_date - timedelta(hours=updates.get("duration") or 0)

    if task.end_date is not None and task.start_date is not None:
        if task.end_date < task.start_date:
            raise HTTPException(
                status_code=422, detail="end_date must not be before start_date"
            )

    session.add(task)
    session.commit()
    if "status" in updates:
        # Edits to a finished task (e.g. its duration) resend its status
        # unchanged: email only when the status really moved.
        if task.status != old_status:
            _notify_status(session, task)
        # A task finishing early or late shifts everything planned after it.
        if task.status in FINISHED and not skip_reflow:
            _reflow(session)
    session.refresh(task)
    return _task_read(task, session)


@router.delete("/{task_id}", status_code=204)
def delete_task(task_id: int = DBId(), session: Session = Depends(get_db),
                skip_reflow: bool = Query(False)):
    task = _get_task_or_404(task_id, session)

    # Any task that depends on this one would dangle (and the FK delete would 500),
    # so clear the link, force it to blocked, and flag it — signalling the user to
    # choose a new dependency rather than silently guessing the predecessor.
    dependents = unlink_deleted_task(session, task_id)

    # Resolve names before the delete, while the rows are still loadable.
    blocked_projects = project_names(session, [d.project_id for d in dependents])

    _set_resources(task_id, [], session)
    session.flush()  # clear FK references before deleting the task
    session.delete(task)
    session.commit()
    if dependents:
        titles = ", ".join(d.title for d in dependents)
        send_notification(session, "Tasks blocked — dependency deleted",
                          f"#{task.id} '{task.title}' was deleted.\n\nThe following tasks are now blocked:\n"
                          + "\n".join(f"  • #{d.id} {d.title}" for d in dependents),
                          projects=blocked_projects)
    if not skip_reflow:
        _reflow(session)


@router.post("/{task_id}/copy", response_model=TaskRead, status_code=201)
def copy_task(task_id: int = DBId(), session: Session = Depends(get_db)):
    task = _get_task_or_404(task_id, session)
    orig_resource_ids = _resource_ids(task_id, session)

    # Start no earlier than now; also no earlier than the last task on each assigned resource.
    candidates: list[datetime] = [_now_naive(session)]
    for rid in orig_resource_ids:
        sibling_ids = session.exec(
            select(TaskResource.task_id).where(TaskResource.resource_id == rid)
        ).all()
        if sibling_ids:
            sibling_tasks = session.exec(select(Task).where(Task.id.in_(sibling_ids))).all()
            times = [
                t.end_date or t.start_date
                for t in sibling_tasks
                if (t.end_date or t.start_date) is not None
            ]
            if times:
                candidates.append(max(times))

    new_start = max(candidates)
    new_end = (new_start + timedelta(hours=task.duration)) if task.duration else None

    new_task = Task(
        title=f"{task.title} (copy)",
        description=task.description,
        command=task.command,
        start_date=new_start,
        end_date=new_end,
        duration=task.duration,
        project_id=task.project_id,
        notify=task.notify,
    )
    session.add(new_task)
    session.flush()
    _set_resources(new_task.id, orig_resource_ids, session)
    session.commit()
    _reflow(session)
    session.refresh(new_task)
    return _task_read(new_task, session)
