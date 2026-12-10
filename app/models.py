from datetime import date, datetime, timezone
from enum import Enum
from typing import Optional

from sqlmodel import Field, Relationship, SQLModel


class ResourceKind(str, Enum):
    human = "human"
    ai = "ai"
    cpu = "cpu"
    gpu = "gpu"


class TaskStatus(str, Enum):
    todo = "todo"
    in_progress = "in_progress"
    paused = "paused"
    blocked = "blocked"
    done = "done"
    # error: it broke and needs attention (stays on the board). failed: it
    # broke and has been dealt with (completed, off the board). Neither
    # satisfies a dependency; only done does.
    error = "error"
    failed = "failed"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Project(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    description: Optional[str] = Field(default=None)
    notes: Optional[str] = Field(default=None)  # freeform scratchpad, shown only on the project detail page
    folder: Optional[str] = Field(default=None)  # runner working dir: must be an absolute, existing path; also shown as a grouping label
    archived: bool = Field(default=False)
    priority: int = Field(default=3)  # 1=Critical 2=High 3=Medium 4=Low
    created_at: datetime = Field(default_factory=_utcnow)

    tasks: list["Task"] = Relationship(back_populates="project")


class Resource(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    kind: ResourceKind
    # Availability window applies to all resource kinds; bit 0=Mon … bit 6=Sun.
    available_from: str = Field(default="09:00")   # "HH:MM"
    available_to: str = Field(default="17:00")     # "HH:MM"
    available_days: int = Field(default=31)        # Mon-Fri bitmask
    # Extra environment for this resource's runner, one KEY=value per line
    # (e.g. OLLAMA_URL, CUDA_VISIBLE_DEVICES). Shown in the Helper's commands.
    runner_env: Optional[str] = Field(default=None)
    # Most different projects this resource works on in one day (None = no
    # limit). A person can't switch between five lit reviews in a day the way a
    # GPU can; re-flow moves a task from a further project to a later day.
    max_projects_per_day: Optional[int] = Field(default=None)


class ResourceSpan(SQLModel, table=True):
    """Join table: resource_id is a lane built from spans_id (and its siblings).

    E.g. a "GPU 0+1" lane spans the "GPU 0" and "GPU 1" lanes. Two resources
    conflict — may not run tasks at the same time — when one spans the other or
    both span a common resource. A spanning lane's eligible task drains the
    lanes it spans so it is not starved (see app.routers.runner).
    """
    resource_id: int = Field(foreign_key="resource.id", primary_key=True)
    spans_id: int = Field(foreign_key="resource.id", primary_key=True)


class ResourcePool(SQLModel, table=True):
    """Join table: pool_id is a pool whose tasks run on whichever member lane is
    free first (e.g. "GPU (any)" with members GPU 0 and GPU 1).

    A pool has no runner of its own: each member's runner also claims the
    pool's tasks, and claiming moves the task from the pool to that lane (see
    app.routers.runner), so everything that looks at a lane — conflicts,
    settle time, draining — works unchanged. Re-flow plans a pool task on the
    member with the earliest opening.
    """
    pool_id: int = Field(foreign_key="resource.id", primary_key=True)
    member_id: int = Field(foreign_key="resource.id", primary_key=True)


class AppSettings(SQLModel, table=True):
    id: int = Field(default=1, primary_key=True)
    timezone: str = Field(default="UTC")
    caldav_default_project_id: Optional[int] = Field(default=None, foreign_key="project.id")
    # Email notifications
    notify_email: Optional[str] = Field(default=None)
    smtp_host: Optional[str] = Field(default=None)
    smtp_port: int = Field(default=587)
    smtp_user: Optional[str] = Field(default=None)
    smtp_password: Optional[str] = Field(default=None)
    smtp_from: Optional[str] = Field(default=None)
    smtp_tls: bool = Field(default=True)
    # Runners
    runner_folder: Optional[str] = Field(default=None)  # where runner.py lives on the compute server
    # Minutes a lane waits after a conflicting lane's task ends before claiming,
    # so ollama on the shared card(s) can unload its model. 0 disables.
    lane_settle_minutes: int = Field(default=5)
    # Re-flow the whole board this often, in the background. 0 disables.
    auto_reflow_minutes: int = Field(default=60)
    # Age priority: a todo task gains one project-priority level per this many
    # days it has been ready to run (see Task.eligible_since), up to
    # MAX_AGE_LEVELS. 0 disables.
    age_priority_days: int = Field(default=7)


class Task(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str
    description: Optional[str] = Field(default=None)
    status: TaskStatus = Field(default=TaskStatus.todo)
    # Both nullable: a task may be unscheduled, and an open-ended task
    # (start with no end) is a valid, supported state for the engine.
    # Stored as datetime for hour-precision scheduling.
    start_date: Optional[datetime] = Field(default=None)
    end_date: Optional[datetime] = Field(default=None)
    duration: Optional[float] = Field(default=None)  # total hours (informational)
    # Hours already worked before the current start_date, banked by pausing.
    # Kept apart from duration, which holds the estimate until the task is done.
    worked_hours: Optional[float] = Field(default=None)
    # Execution fields — populated by the runner daemon.
    command:   Optional[str] = Field(default=None)  # shell command to execute
    exit_code: Optional[int] = Field(default=None)  # process exit code after completion
    log_tail:  Optional[str] = Field(default=None)  # last N lines of stdout+stderr

    # A task must belong to a project; resource assignments live in TaskResource.
    project_id: int = Field(foreign_key="project.id", nullable=False, index=True)
    # Predecessors live in TaskDependency: a task waits for all of them.
    # When true, re-align skips this task and schedules around its existing dates.
    pinned: bool = Field(default=False)
    # Email when this task is done (errors are always emailed).
    notify: bool = Field(default=False)
    # Set when one of this task's dependencies was deleted: that link is removed
    # and status forced to blocked, signalling the user to review its dependencies.
    dependency_broken: bool = Field(default=False)
    # Scheduler bookkeeping, both naive app-timezone datetimes (see reflow).
    # eligible_since: when this todo task last became ready (dependencies done);
    # drives age priority. drain_since: when this task on a spanning lane first
    # came due; from then on the lanes it spans stop claiming until it starts,
    # whatever later re-flows do to its planned start.
    eligible_since: Optional[datetime] = Field(default=None)
    drain_since: Optional[datetime] = Field(default=None)
    # The pool this task was claimed from, so resetting it to todo puts it back
    # on the pool rather than leaving it on the lane that happened to take it.
    pool_id: Optional[int] = Field(default=None, foreign_key="resource.id")

    project: Optional[Project] = Relationship(back_populates="tasks")


class TaskResource(SQLModel, table=True):
    """Join table: a task may be assigned to multiple resources."""
    task_id: int = Field(foreign_key="task.id", primary_key=True)
    resource_id: int = Field(foreign_key="resource.id", primary_key=True)


class TaskDependency(SQLModel, table=True):
    """Join table: task_id waits until every task it depends on is done."""
    task_id: int = Field(foreign_key="task.id", primary_key=True)
    depends_on_id: int = Field(foreign_key="task.id", primary_key=True, index=True)


class CycleTemplate(SQLModel, table=True):
    """A reusable bundle of tasks ("a cycle") instantiated onto a project.

    E.g. a "Lit Review" cycle whose steps are Init → Gather → Collect → Draft →
    Review. Steps, their durations, and resource assignments are configured once
    in settings and are identical across every instantiation.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    created_at: datetime = Field(default_factory=_utcnow)

    steps: list["CycleStep"] = Relationship(
        back_populates="template",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "order_by": "CycleStep.position"},
    )


class CycleStep(SQLModel, table=True):
    """One ordered step within a CycleTemplate.

    On instantiation each step becomes a Task titled "<title> <n>" (n = the cycle
    number), chained via depends_on to the previous step's task.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    template_id: int = Field(foreign_key="cycletemplate.id", index=True)
    position: int = Field(default=0)       # order within the template
    title: str
    duration: Optional[float] = Field(default=None)  # estimated hours
    command: Optional[str] = Field(default=None)     # shell command (cpu/gpu/runner tasks)

    template: Optional[CycleTemplate] = Relationship(back_populates="steps")


class CycleStepResource(SQLModel, table=True):
    """Join table: a cycle step may be assigned to multiple resources."""
    step_id: int = Field(foreign_key="cyclestep.id", primary_key=True)
    resource_id: int = Field(foreign_key="resource.id", primary_key=True)


class ResourceWindow(SQLModel, table=True):
    """Recurring weekly availability window for a resource. 0=Mon … 6=Sun.

    When any windows exist for a resource, they replace the simple
    available_from/available_to/available_days fields for scheduling purposes.
    Multiple windows on the same day are each an independent available slot.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    resource_id: int = Field(foreign_key="resource.id", index=True)
    day_of_week: int   # 0=Mon … 6=Sun
    from_time: str     # "HH:MM"
    to_time: str       # "HH:MM"


class ResourceCalBlock(SQLModel, table=True):
    """A block painted via the resource's CalDAV "{name}-block" calendar.

    Functions like a ResourceBlockout (subtracts availability) but is kept in a
    separate table so it never appears in the manual Blockouts UI. start/end are
    naive datetimes in the configured app timezone, matching Task.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    resource_id: int = Field(foreign_key="resource.id", index=True)
    # The CalDAV resource name (href filename, sans .ics) the client created the
    # event at. We serve the block back at this exact href so the client doesn't
    # see a server-renamed copy and duplicate the event.
    uid: str = Field(index=True)
    start: datetime
    end: datetime
    summary: Optional[str] = Field(default=None)  # painted event title


class ResourceBlockout(SQLModel, table=True):
    """A date-range exception that blocks a resource regardless of windows.

    from_time/to_time = None means the entire day is blocked.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    resource_id: int = Field(foreign_key="resource.id", index=True)
    start_date: date
    end_date: date
    from_time: Optional[str] = Field(default=None)   # None → full day
    to_time: Optional[str] = Field(default=None)
    note: Optional[str] = Field(default=None)
