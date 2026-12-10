"""Scheduling engine: hours-based utilization.

Each resource has availability measured in HOURS per day — derived from its
availability window (available_from→available_to on available_days) or from
per-day ResourceWindows, minus any blockouts. A task contributes the number of
hours its [start, end] interval overlaps a given calendar day. A day is
over-allocated (a conflict) when assigned task-hours exceed available hours.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable, Iterator, Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from app.dependencies import dependency_map, unmet_dependencies
from app.models import (
    AppSettings, Project, Resource, ResourceBlockout, ResourceCalBlock,
    ResourcePool, ResourceSpan, ResourceWindow, Task, TaskResource, TaskStatus,
)

_EPS = 1e-6  # tolerance for float hour comparisons

# How far ahead the re-flow scheduler will search for a slot. A task that does
# not fit anywhere in this window is reported as unschedulable rather than being
# stamped with a bogus far-future date (the failure mode of the reverted rework).
SCHED_HORIZON_DAYS = 365

# A running task past its planned end is assumed to need at least this much
# longer. Each re-flow pushes its end out again, so lanes waiting on it keep
# seeing it as busy instead of planning around an end that already passed.
OVERRUN_MARGIN = timedelta(hours=1)

# Age priority never lifts a task more than this many project-priority levels.
MAX_AGE_LEVELS = 3


@dataclass(frozen=True)
class DayUtilization:
    day: date
    committed: float  # hours of tasks assigned that day
    capacity: float   # hours of availability that day
    net: float        # capacity - committed (positive = spare, negative = over)


def _hhmm_to_hours(value: str) -> float:
    h, m = value.split(":")
    return int(h) + int(m) / 60.0


def _subtract_interval(
    intervals: list[tuple[float, float]], lo: float, hi: float
) -> list[tuple[float, float]]:
    """Remove [lo, hi) from each (start, end) interval, returning the remainder."""
    out: list[tuple[float, float]] = []
    for s, e in intervals:
        if hi <= s or lo >= e:
            out.append((s, e))
            continue
        if lo > s:
            out.append((s, lo))
        if hi < e:
            out.append((hi, e))
    return out


def resource_capacity_on_day(
    resource: Resource,
    day: date,
    windows: "list[ResourceWindow] | None" = None,
    blockouts: "list[ResourceBlockout] | None" = None,
) -> float:
    """Available HOURS on `day`.

    When `windows` is not None it defines availability (per day_of_week),
    overriding the simple available_from/to/days fields; an empty list means 0.
    Full-day blockouts zero the day; partial blockouts subtract their overlap.
    """
    dow = day.weekday()
    intervals: list[tuple[float, float]] = []
    if windows is not None:
        for w in windows:
            if w.day_of_week == dow:
                intervals.append((_hhmm_to_hours(w.from_time), _hhmm_to_hours(w.to_time)))
    elif resource.available_days and (resource.available_days & (1 << dow)):
        intervals.append(
            (_hhmm_to_hours(resource.available_from), _hhmm_to_hours(resource.available_to))
        )

    if not intervals:
        return 0.0

    if blockouts:
        for b in blockouts:
            if not (b.start_date <= day <= b.end_date):
                continue
            if b.from_time is None:
                return 0.0  # full-day blockout
            intervals = _subtract_interval(
                intervals, _hhmm_to_hours(b.from_time), _hhmm_to_hours(b.to_time)
            )

    return round(sum(max(0.0, e - s) for s, e in intervals), 6)


def _as_datetime(value: date | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.combine(value, time.min)


def _task_end(task: Task) -> Optional[datetime]:
    """Effective end datetime: explicit end_date, else start+duration, else None."""
    if task.end_date is not None:
        return _as_datetime(task.end_date)
    if task.duration:
        return _as_datetime(task.start_date) + timedelta(hours=task.duration)
    return None


def task_hours_on_day(task: Task, day: date) -> float:
    """Hours the task's [start, end] interval overlaps `day`.

    Unscheduled tasks (no start) and open-ended tasks with neither an end_date
    nor a duration contribute 0 (unknown length).
    """
    if task.start_date is None:
        return 0.0
    start = _as_datetime(task.start_date)
    end = _task_end(task)
    if end is None or end <= start:
        return 0.0
    day_start = datetime.combine(day, time.min)
    day_end = day_start + timedelta(days=1)
    lo = max(start, day_start)
    hi = min(end, day_end)
    return max(0.0, (hi - lo).total_seconds() / 3600.0)


def task_active_on(task: Task, day: date) -> bool:
    """Whether the task occupies any time on `day` (overlap hours > 0)."""
    return task_hours_on_day(task, day) > 0.0


def daily_committed_load(tasks: Iterable[Task], day: date) -> float:
    """Total assigned hours on `day` across `tasks`."""
    return round(sum(task_hours_on_day(t, day) for t in tasks), 6)


def _days(start: date, end: date) -> Iterator[date]:
    for n in range((end - start).days + 1):
        yield start + timedelta(days=n)


def compute_utilization(
    resource: Resource,
    tasks: Iterable[Task],
    start: date,
    end: date,
    windows: "list[ResourceWindow] | None" = None,
    blockouts: "list[ResourceBlockout] | None" = None,
) -> list[DayUtilization]:
    """Per-day committed/available hours for one resource over [start, end].

    `tasks` must already be pre-filtered to those assigned to `resource`.
    Inverted range yields [].
    """
    task_list = list(tasks)
    result: list[DayUtilization] = []
    for day in _days(start, end):
        committed = daily_committed_load(task_list, day)
        capacity = resource_capacity_on_day(resource, day, windows, blockouts)
        result.append(
            DayUtilization(
                day=day,
                committed=committed,
                capacity=capacity,
                net=round(capacity - committed, 6),
            )
        )
    return result


def _tasks_for_resource(session: Session, resource_id: int) -> list[Task]:
    task_ids = session.exec(
        select(TaskResource.task_id).where(TaskResource.resource_id == resource_id)
    ).all()
    return session.exec(select(Task).where(Task.id.in_(task_ids))).all() if task_ids else []


def _windows_for_resource(session: Session, resource_id: int) -> "list[ResourceWindow]":
    return list(session.exec(
        select(ResourceWindow).where(ResourceWindow.resource_id == resource_id)
    ).all())


def _blockouts_for_resource(session: Session, resource_id: int) -> "list[ResourceBlockout]":
    return list(session.exec(
        select(ResourceBlockout).where(ResourceBlockout.resource_id == resource_id)
    ).all())


def calblock_segments(block: ResourceCalBlock) -> "list[ResourceBlockout]":
    """Convert a CalDAV block (start/end datetimes) into per-day blockout-shaped
    segments the capacity engine and JS shading already understand.

    One transient (un-persisted) ResourceBlockout per calendar day covered:
    a day fully inside the block becomes a full-day blockout (from/to = None);
    a partially-covered day carries clamped "HH:MM" bounds ("24:00" = midnight).
    """
    segments: list[ResourceBlockout] = []
    day = block.start.date()
    last = block.end.date()
    while day <= last:
        day_start = datetime.combine(day, time.min)
        day_end = day_start + timedelta(days=1)
        seg_start = max(block.start, day_start)
        seg_end = min(block.end, day_end)
        if seg_end > seg_start:
            full = seg_start == day_start and seg_end == day_end
            segments.append(ResourceBlockout(
                resource_id=block.resource_id,
                start_date=day,
                end_date=day,
                from_time=None if full else f"{seg_start.hour:02d}:{seg_start.minute:02d}",
                to_time=None if full else (
                    "24:00" if seg_end == day_end else f"{seg_end.hour:02d}:{seg_end.minute:02d}"
                ),
            ))
        day += timedelta(days=1)
    return segments


def _calblocks_for_resource(session: Session, resource_id: int) -> "list[ResourceCalBlock]":
    return list(session.exec(
        select(ResourceCalBlock).where(ResourceCalBlock.resource_id == resource_id)
    ).all())


def _obstacles_for_resource(session: Session, resource_id: int) -> "list[ResourceBlockout]":
    """Manual blockouts plus CalDAV blocks, all in blockout shape."""
    blockouts = _blockouts_for_resource(session, resource_id)
    for block in _calblocks_for_resource(session, resource_id):
        blockouts.extend(calblock_segments(block))
    return blockouts


def is_blocked_at(session: Session, resource_id: int, when: datetime) -> bool:
    """True if `resource_id` has an active blockout or CalDAV block covering `when`."""
    day = when.date()
    hour = when.hour + when.minute / 60.0
    for b in _obstacles_for_resource(session, resource_id):
        if not (b.start_date <= day <= b.end_date):
            continue
        if b.from_time is None:
            return True  # full-day blockout
        if _hhmm_to_hours(b.from_time) <= hour < _hhmm_to_hours(b.to_time):
            return True
    return False


def resource_spans(session: Session) -> dict[int, set[int]]:
    """resource id → ids of the resources it spans (see ResourceSpan)."""
    spans: dict[int, set[int]] = {}
    for row in session.exec(select(ResourceSpan)).all():
        spans.setdefault(row.resource_id, set()).add(row.spans_id)
    return spans


def resource_pools(session: Session) -> dict[int, set[int]]:
    """pool id → ids of its member lanes (see ResourcePool)."""
    pools: dict[int, set[int]] = {}
    for row in session.exec(select(ResourcePool)).all():
        pools.setdefault(row.pool_id, set()).add(row.member_id)
    return pools


def pools_of(session: Session, resource_id: int) -> set[int]:
    """Pools that `resource_id` is a member of — its runner claims their tasks too."""
    return set(session.exec(
        select(ResourcePool.pool_id).where(ResourcePool.member_id == resource_id)
    ).all())


def _overlaps(intervals: list[Interval], start: datetime, end: datetime) -> bool:
    return any(s < end and start < e for s, e in intervals)


def conflict_map(spans: dict[int, set[int]], resource_ids: Iterable[int]) -> dict[int, set[int]]:
    """resource id → the other resources it may not run alongside: one spans the
    other, or both span a common resource."""
    ids = list(resource_ids)
    out: dict[int, set[int]] = {rid: set() for rid in ids}
    for a in ids:
        sa = spans.get(a, set())
        for b in ids:
            if a == b:
                continue
            sb = spans.get(b, set())
            if b in sa or a in sb or (sa & sb):
                out[a].add(b)
    return out


def conflicting_resource_ids(session: Session, resource_id: int) -> set[int]:
    ids = session.exec(select(Resource.id)).all()
    return conflict_map(resource_spans(session), ids).get(resource_id, set())


def spanning_resource_ids(session: Session, resource_id: int) -> set[int]:
    """Resources that span `resource_id` — they take priority over it."""
    return {rid for rid, spanned in resource_spans(session).items() if resource_id in spanned}


def resource_schedule(
    session: Session, resource_id: int, start: date, end: date
) -> Optional[list[DayUtilization]]:
    resource = session.get(Resource, resource_id)
    if resource is None:
        return None
    windows = _windows_for_resource(session, resource_id)
    blockouts = _obstacles_for_resource(session, resource_id)
    return compute_utilization(
        resource,
        _tasks_for_resource(session, resource_id),
        start, end,
        windows=windows or None,
        blockouts=blockouts or None,
    )


@dataclass(frozen=True)
class Conflict:
    day: date
    committed: float
    capacity: float
    overage: float
    tasks: list[Task]


def detect_conflicts(
    resource: Resource,
    tasks: Iterable[Task],
    start: date,
    end: date,
    windows: "list[ResourceWindow] | None" = None,
    blockouts: "list[ResourceBlockout] | None" = None,
) -> list[Conflict]:
    """Days in [start, end] where assigned hours exceed available hours.

    `tasks` must already be pre-filtered to those assigned to `resource`.
    At-or-under capacity is not a conflict; only committed > capacity.
    """
    task_list = list(tasks)
    conflicts: list[Conflict] = []
    for row in compute_utilization(resource, task_list, start, end, windows, blockouts):
        if row.committed > row.capacity + _EPS:
            contributing = [t for t in task_list if task_hours_on_day(t, row.day) > 0.0]
            conflicts.append(Conflict(
                day=row.day,
                committed=row.committed,
                capacity=row.capacity,
                overage=round(row.committed - row.capacity, 6),
                tasks=contributing,
            ))
    return conflicts


def resource_conflicts(
    session: Session, resource_id: int, start: date, end: date
) -> Optional[list[Conflict]]:
    resource = session.get(Resource, resource_id)
    if resource is None:
        return None
    windows = _windows_for_resource(session, resource_id)
    blockouts = _obstacles_for_resource(session, resource_id)
    return detect_conflicts(
        resource,
        _tasks_for_resource(session, resource_id),
        start, end,
        windows=windows or None,
        blockouts=blockouts or None,
    )


# ── Re-flow scheduler ───────────────────────────────────────────────────────
# Priority-driven, dependency-correct, backfilling placement of todo tasks.
#
# Tasks are placed in (project.priority, project.id, task.id) order using a
# readiness loop: a task becomes placeable only once its predecessor is placed,
# so dependencies are honored across resources AND across projects. Each task is
# dropped into the earliest free slot on all of its resources (backfilling gaps
# higher-priority work left behind). A task that does not fit within the search
# horizon, or whose dependency can never resolve, is left untouched and reported
# — never written a bogus date.

Interval = tuple[datetime, datetime]


def _available_intervals_on_day(
    resource: Resource,
    day: date,
    windows: "list[ResourceWindow] | None",
    blockouts: "list[ResourceBlockout] | None",
) -> list[Interval]:
    """The resource's free-to-work datetime intervals on `day` (window minus
    blockouts). Mirrors the hour math in `resource_capacity_on_day`, but returns
    concrete datetime intervals instead of a summed hour count."""
    dow = day.weekday()
    hours: list[tuple[float, float]] = []
    if windows is not None:
        for w in windows:
            if w.day_of_week == dow:
                hours.append((_hhmm_to_hours(w.from_time), _hhmm_to_hours(w.to_time)))
    elif resource.available_days and (resource.available_days & (1 << dow)):
        hours.append(
            (_hhmm_to_hours(resource.available_from), _hhmm_to_hours(resource.available_to))
        )
    if not hours:
        return []
    if blockouts:
        for b in blockouts:
            if not (b.start_date <= day <= b.end_date):
                continue
            if b.from_time is None:
                return []  # full-day blockout
            hours = _subtract_interval(
                hours, _hhmm_to_hours(b.from_time), _hhmm_to_hours(b.to_time)
            )
    day_start = datetime.combine(day, time.min)
    return [
        (day_start + timedelta(hours=s), day_start + timedelta(hours=e))
        for s, e in hours
        if e > s
    ]


def available_intervals_on(session: Session, resource_id: int, day: date) -> list[Interval]:
    """The resource's working intervals on `day` — weekly windows (or the simple
    availability fields) minus blockouts and CalDAV blocks, sorted.

    Availability only: existing tasks are NOT subtracted, so this answers "when
    does this resource work?" rather than "when is it free?". Returns [] for a
    day the resource does not work at all.
    """
    resource = session.get(Resource, resource_id)
    if resource is None:
        return []
    windows = _windows_for_resource(session, resource_id)
    blockouts = _obstacles_for_resource(session, resource_id)
    return sorted(_available_intervals_on_day(
        resource, day, windows or None, blockouts or None
    ))


def _subtract_busy(intervals: list[Interval], busy: list[Interval]) -> list[Interval]:
    """Remove every busy interval from `intervals` (datetime version of
    `_subtract_interval`)."""
    out = list(intervals)
    for bs, be in busy:
        nxt: list[Interval] = []
        for s, e in out:
            if be <= s or bs >= e:
                nxt.append((s, e))
                continue
            if bs > s:
                nxt.append((s, bs))
            if be < e:
                nxt.append((be, e))
        out = nxt
    return out


def _intersect(a: list[Interval], b: list[Interval]) -> list[Interval]:
    """Intersection of two sorted lists of disjoint intervals (two-pointer)."""
    out: list[Interval] = []
    i = j = 0
    while i < len(a) and j < len(b):
        s, e = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if e > s:
            out.append((s, e))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _merge_adjacent(ivs: list[Interval]) -> list[Interval]:
    """Merge overlapping or nearly-adjacent intervals (gap ≤ 1 min).
    The 1-minute tolerance bridges the 23:59→00:00 day boundary so that
    resources available 00:00–23:59 every day are treated as continuous."""
    if not ivs:
        return []
    out = [ivs[0]]
    _GAP = timedelta(minutes=1)
    for s, e in ivs[1:]:
        if s <= out[-1][1] + _GAP:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def add_busy(busy: list[Interval], iv: Interval) -> None:
    """Insert `iv` into `busy`, a sorted list of disjoint intervals, merging any
    it overlaps or touches. Keeping busy time in this shape lets the slot search
    find one day's busy time by bisection instead of scanning all of it."""
    s, e = iv
    if e <= s:
        return
    i = bisect.bisect_left(busy, (s,))
    if i > 0 and busy[i - 1][1] >= s:
        i -= 1
    j = i
    while j < len(busy) and busy[j][0] <= e:
        s, e = min(s, busy[j][0]), max(e, busy[j][1])
        j += 1
    busy[i:j] = [(s, e)]


def _busy_between(busy: list[Interval], lo: datetime, hi: datetime) -> list[Interval]:
    """The intervals of sorted, disjoint `busy` that overlap [lo, hi)."""
    i = bisect.bisect_left(busy, (lo,))
    if i > 0 and busy[i - 1][1] > lo:
        i -= 1
    out = []
    while i < len(busy) and busy[i][0] < hi:
        out.append(busy[i])
        i += 1
    return out


# First look this many days past the task's own length for a slot; double the
# look-ahead each time nothing fits, up to the full horizon.
_SLOT_LOOKAHEAD_DAYS = 7


def _earliest_slot(
    resources: list[Resource],
    earliest: datetime,
    dur: timedelta,
    busy: dict[int, list[Interval]],
    windows_by_res: dict[int, list[ResourceWindow]],
    blockouts_by_res: dict[int, list[ResourceBlockout]],
    avail_cache: "dict[tuple[int, date], list[Interval]] | None" = None,
) -> Optional[datetime]:
    """Earliest start ≥ `earliest` where a `dur`-long block fits on EVERY listed
    resource at once. Adjacent daily windows (≤ 1 min gap) are merged so that
    24/7 resources (00:00–23:59) are treated as continuous across midnight.
    Returns None if no slot exists within SCHED_HORIZON_DAYS.

    `busy` lists must be sorted and disjoint (build them with add_busy).
    `avail_cache` carries each resource-day's availability between calls.

    The search looks a few days ahead first and widens only when nothing fits.
    Cutting the free time off at the look-ahead edge only shortens the last
    interval, and never moves the start of one, so the first slot that fits in
    the cut-off view is the first slot overall."""
    if not resources:
        return None
    if avail_cache is None:
        avail_cache = {}
    start_day = earliest.date()
    total_days = SCHED_HORIZON_DAYS + 2
    built = 0
    resource_ivs: list[list[Interval]] = [[] for _ in resources]
    days = min(total_days, dur.days + 1 + _SLOT_LOOKAHEAD_DAYS)
    while True:
        for k, r in enumerate(resources):
            rbusy = busy.get(r.id, [])
            for off in range(built, days):
                day = start_day + timedelta(days=off)
                key = (r.id, day)
                avail = avail_cache.get(key)
                if avail is None:
                    avail = sorted(_available_intervals_on_day(
                        r, day, windows_by_res.get(r.id), blockouts_by_res.get(r.id)))
                    avail_cache[key] = avail
                if not avail:
                    continue
                day_start = datetime.combine(day, time.min)
                todays = _busy_between(rbusy, day_start, day_start + timedelta(days=1))
                resource_ivs[k].extend(_subtract_busy(avail, todays))
        built = days

        combined = _merge_adjacent(sorted(resource_ivs[0]))
        for ivs in resource_ivs[1:]:
            combined = _intersect(combined, _merge_adjacent(sorted(ivs)))
        for s, e in combined:
            cand = max(s, earliest)
            if cand + dur <= e:
                return cand
        if days >= total_days:
            return None
        days = min(total_days, days * 2)


def _days_touched(start: datetime, end: datetime) -> list[date]:
    """Calendar days a [start, end) block falls on (an end at midnight does not
    reach into the next day)."""
    last = (end - timedelta(microseconds=1)).date() if end > start else start.date()
    return list(_days(start.date(), last))


def task_duration(task: Task) -> timedelta:
    """Block length to schedule: the duration field (hours), else the existing
    start→end span, else 1 hour."""
    if task.duration:
        return timedelta(hours=task.duration)
    if task.start_date and task.end_date and task.end_date > task.start_date:
        return task.end_date - task.start_date
    return timedelta(hours=1)


def reflow_schedule(session: Session) -> dict:
    """Recompute start/end for all todo tasks, highest-priority project first,
    backfilling resource gaps and honoring dependency chains across resources and
    projects. Commits nothing — the caller commits. Returns a summary dict:
    {changed, pinned, unscheduled: [{id, title, reason}]}."""
    settings = session.get(AppSettings, 1)
    tz = ZoneInfo(settings.timezone if settings else "UTC")
    now = datetime.now(tz).replace(tzinfo=None, second=0, microsecond=0)

    projects = {p.id: p for p in session.exec(select(Project)).all()}
    resources = {r.id: r for r in session.exec(select(Resource)).all()}
    tasks = list(session.exec(select(Task)).all())
    tasks_by_id = {t.id: t for t in tasks}
    deps_of = dependency_map(session)

    res_by_task: dict[int, list[int]] = {}
    for tr in session.exec(select(TaskResource)).all():
        res_by_task.setdefault(tr.task_id, []).append(tr.resource_id)

    windows_by_res: dict[int, list[ResourceWindow]] = {}
    for w in session.exec(select(ResourceWindow)).all():
        windows_by_res.setdefault(w.resource_id, []).append(w)
    blockouts_by_res: dict[int, list[ResourceBlockout]] = {}
    for b in session.exec(select(ResourceBlockout)).all():
        blockouts_by_res.setdefault(b.resource_id, []).append(b)
    for blk in session.exec(select(ResourceCalBlock)).all():
        blockouts_by_res.setdefault(blk.resource_id, []).extend(calblock_segments(blk))

    # A task on a resource also occupies every resource that conflicts with it
    # (spanning lanes), so the board never promises overlapping lane times.
    spans = resource_spans(session)
    conflicts = conflict_map(spans, resources)
    pools = {pid: {m for m in members if m in resources}
             for pid, members in resource_pools(session).items()}

    def lane_choices(rids: list[int]) -> list[list[int]]:
        """The lane sets a task could run on: each pool swapped for one member."""
        choices: list[list[int]] = [[]]
        for r in rids:
            alts = sorted(pools[r]) if pools.get(r) else [r]
            choices = [c + [a] for c in choices for a in alts]
        return choices

    def occupy(rid: int, iv: Interval) -> None:
        add_busy(busy[rid], iv)
        for other in conflicts.get(rid, ()):
            add_busy(busy[other], iv)

    avail_cache: dict[tuple[int, date], list[Interval]] = {}

    # Overrunning tasks: stretch their planned end to now + OVERRUN_MARGIN.
    stretched = 0
    for t in tasks:
        if (t.status in (TaskStatus.in_progress, TaskStatus.paused)
                and t.start_date and t.end_date and t.end_date < now):
            t.end_date = now + OVERRUN_MARGIN
            session.add(t)
            stretched += 1

    # Scheduler bookkeeping. eligible_since tracks how long a todo task has been
    # ready (age priority); drain_since only means something on a todo task
    # still on a spanning lane, so drop it anywhere else (finished, edited).
    def on_spanning_lane(t: Task) -> bool:
        return any(r in spans for r in res_by_task.get(t.id, []))

    for t in tasks:
        dep_ids = deps_of.get(t.id, [])
        ready = t.status == TaskStatus.todo and not unmet_dependencies(dep_ids, tasks_by_id)
        if ready and t.eligible_since is None:
            # Ready since its last dependency finished, if that's known and past.
            ends = [tasks_by_id[d].end_date for d in dep_ids]
            finished = max(ends) if ends and all(ends) else None
            t.eligible_since = finished if finished and finished <= now else now
            session.add(t)
        elif not ready and t.eligible_since is not None:
            t.eligible_since = None
            session.add(t)
        if t.drain_since and not (t.status == TaskStatus.todo and on_spanning_lane(t)):
            t.drain_since = None
            session.add(t)

    age_days = settings.age_priority_days if settings else 7

    # Immovable obstacles: in-flight/finished tasks and pinned todos hold their
    # slots so movable work routes around them. end_of seeds dependency
    # resolution for those same tasks.
    busy: dict[int, list[Interval]] = {rid: [] for rid in resources}
    end_of: dict[int, datetime] = {}
    FIXED = {TaskStatus.in_progress, TaskStatus.paused, TaskStatus.done, TaskStatus.error, TaskStatus.failed}
    for t in tasks:
        if not (t.start_date and t.end_date):
            continue
        if t.status in FIXED or (t.status == TaskStatus.todo and t.pinned):
            for rid in res_by_task.get(t.id, []):
                if pools.get(rid):
                    # A pinned pool task keeps its time, not a card: hold the
                    # first member free then (any member, if none is).
                    members = sorted(pools[rid])
                    rid = next((m for m in members
                                if not _overlaps(busy[m], t.start_date, t.end_date)), members[0])
                if rid in busy:
                    occupy(rid, (t.start_date, t.end_date))
            end_of[t.id] = t.end_date

    # Project cap: a resource with max_projects_per_day (a person) works on at
    # most that many different projects in a day. day_projects records which
    # projects each capped resource already has on each day. Fixed and pinned
    # tasks count toward it but are never moved, so they may go over it.
    capped = {rid for rid, r in resources.items() if r.max_projects_per_day}
    day_projects: dict[int, dict[date, set[int]]] = {rid: {} for rid in capped}

    def note_projects(rids: Iterable[int], project_id: int, start: datetime, end: datetime) -> None:
        for rid in rids:
            if rid in capped:
                for day in _days_touched(start, end):
                    day_projects[rid].setdefault(day, set()).add(project_id)

    for t in tasks:
        if t.id in end_of and t.start_date:
            note_projects(res_by_task.get(t.id, []), t.project_id, t.start_date, t.end_date)

    def first_full_day(lanes: list[int], project_id: int, start: datetime, end: datetime):
        """The first day of [start, end) on which a capped lane already has its
        limit of other projects, or None if the task fits under every cap."""
        for day in _days_touched(start, end):
            for rid in lanes:
                if rid in capped:
                    on_day = day_projects[rid].get(day, set())
                    if project_id not in on_day and len(on_day) >= resources[rid].max_projects_per_day:
                        return day
        return None

    horizon_end = now + timedelta(days=SCHED_HORIZON_DAYS)

    def capped_slot(lanes: list[int], earliest: datetime, dur: timedelta,
                    project_id: int) -> Optional[datetime]:
        """Earliest slot on all `lanes` that also keeps each capped lane within
        its projects-per-day limit: a full day is skipped, then search again."""
        while True:
            s = _earliest_slot([resources[r] for r in lanes], earliest, dur, busy,
                               windows_by_res, blockouts_by_res, avail_cache)
            if s is None or not capped.intersection(lanes):
                return s
            full = first_full_day(lanes, project_id, s, s + dur)
            if full is None:
                return s
            earliest = datetime.combine(full + timedelta(days=1), time.min)
            if earliest > horizon_end:
                return None

    def prio(t: Task) -> tuple[int, ...]:
        p = projects.get(t.project_id)
        # A spanning-lane task whose lanes are already draining for it is
        # placed first, at the earliest time all those lanes are free, so new
        # single-lane work can't push it back (see runner._draining_for).
        reserved = 0 if t.drain_since else 1
        # Age priority: one project-priority level per age_days ready, capped,
        # and never above Critical (1). The project's own priority still breaks
        # ties, so an aged task lifted to a level sorts after work born there.
        base = p.priority if p else 3
        level = base
        if age_days and t.eligible_since:
            lift = min(MAX_AGE_LEVELS, (now - t.eligible_since) // timedelta(days=age_days))
            level = max(1, base - lift)
        # Size priority: a spanning-lane task needs every lane it spans free at
        # once, so it goes ahead of same-priority single-lane work.
        single = 0 if on_spanning_lane(t) else 1
        # Within a project, a "Bug Fix ..." task jumps ahead of its siblings
        # (but never ahead of a higher-priority project) — identified by the
        # title convention the Projects page's "+ Bug Fix" quick-add uses.
        is_bugfix = 0 if t.title.strip().lower().startswith("bug fix") else 1
        return (reserved, level, single, base, t.project_id, is_bugfix, t.id)

    # Movable: unpinned todos with at least one resource. (Resource-less tasks
    # can't occupy a timeline; like the previous scheduler, they're left alone.)
    remaining = sorted(
        (t for t in tasks
         if t.status == TaskStatus.todo and not t.pinned and res_by_task.get(t.id)),
        key=prio,
    )

    placed: dict[int, Interval] = {}
    unscheduled: list[dict] = []

    # Readiness loop: each pass places the single highest-priority task whose
    # dependencies are all resolved, then restarts so newly-unblocked dependents
    # are reconsidered in priority order. Stops when no remaining task is ready.
    guard = 0
    while remaining and guard < 10000:
        guard += 1
        picked = None
        for t in remaining:
            dep_ids = deps_of.get(t.id, [])
            if any(d not in end_of for d in dep_ids):
                continue  # a dependency is not (yet) placed — skip
            # Starts after the last of its dependencies ends.
            earliest = max([now, *(end_of[d] for d in dep_ids)])
            rids = [r for r in res_by_task.get(t.id, []) if r in resources]
            # A pool task is planned on whichever member opens up first. That
            # is a forecast only: the first member runner to ask claims it.
            slot = None
            for lanes in lane_choices(rids):
                s = capped_slot(lanes, earliest, task_duration(t), t.project_id)
                if s is not None and (slot is None or s < slot):
                    slot, rids = s, lanes
            if slot is None:
                unscheduled.append({"id": t.id, "title": t.title,
                                    "reason": "no availability within horizon"})
            else:
                end = slot + task_duration(t)
                placed[t.id] = (slot, end)
                end_of[t.id] = end
                for r in rids:
                    occupy(r, (slot, end))
                note_projects(rids, t.project_id, slot, end)
            picked = t
            break
        if picked is None:
            break  # nothing ready — the rest depend on unresolvable predecessors
        remaining.remove(picked)

    # Anything still remaining never became ready: cyclic, or depends on a
    # blocked / unschedulable / deleted predecessor.
    for t in remaining:
        missing = any(d not in tasks_by_id for d in deps_of.get(t.id, []))
        reason = ("dependency was deleted" if (t.dependency_broken or missing)
                  else "blocked by an unscheduled dependency")
        unscheduled.append({"id": t.id, "title": t.title, "reason": reason})

    # Apply: write moved tasks, strip blocked tasks' dates, leave the rest alone.
    changed = stretched
    for tid, (start, end) in placed.items():
        t = tasks_by_id[tid]
        if t.start_date is None or abs((start - t.start_date).total_seconds()) >= 60:
            t.start_date, t.end_date = start, end
            session.add(t)
            changed += 1
    for t in tasks:
        if t.status == TaskStatus.blocked and (t.start_date or t.end_date):
            t.start_date = t.end_date = None
            session.add(t)
            changed += 1

    pinned = sum(1 for t in tasks if t.status == TaskStatus.todo and t.pinned)
    return {"changed": changed, "pinned": pinned, "unscheduled": unscheduled}
