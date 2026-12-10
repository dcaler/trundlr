import re
from datetime import date, datetime
from typing import Annotated, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models import ResourceKind, TaskStatus
from app.validation import MAX_DB_INT

# A capacity/load value: strictly positive and finite. allow_inf_nan=False
# rejects the Infinity/NaN tokens that Python's JSON parser accepts but which
# cannot be serialized back into a response (a divide-by-zero / 500 hazard).
PositiveFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]

# A non-empty, trimmed display string (project/resource name, task title).
NonEmptyStr = Annotated[str, Field(min_length=1)]

# A foreign-key id supplied in a request body, bounded to SQLite's int range.
BodyId = Annotated[int, Field(ge=1, le=MAX_DB_INT)]

# A new person works on at most this many projects a day unless told otherwise.
DEFAULT_HUMAN_PROJECTS_PER_DAY = 2


class ProjectCreate(BaseModel):
    name: NonEmptyStr
    description: Optional[str] = None
    notes: Optional[str] = None
    folder: Optional[str] = None
    priority: int = Field(default=3, ge=1, le=4)


class ProjectUpdate(BaseModel):
    name: Optional[NonEmptyStr] = None
    description: Optional[str] = None
    notes: Optional[str] = None
    folder: Optional[str] = None
    archived: Optional[bool] = None
    priority: Optional[int] = Field(default=None, ge=1, le=4)


class ProjectRead(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    notes: Optional[str] = None
    folder: Optional[str] = None
    archived: bool = False
    priority: int = 3
    created_at: datetime

    model_config = {"from_attributes": True}


_TIME_RE = re.compile(r"^\d{2}:\d{2}$")


def _validate_time_str(value: str, field: str) -> None:
    if not _TIME_RE.match(value):
        raise ValueError(f"{field} must be in HH:MM format")
    h, m = map(int, value.split(":"))
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"{field} is not a valid time")


_ENV_LINE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


def _validate_runner_env(value: Optional[str]) -> Optional[str]:
    """One KEY=value per line; blank lines dropped. Empty → None."""
    if value is None:
        return None
    lines = [ln.strip() for ln in value.splitlines() if ln.strip()]
    for ln in lines:
        if not _ENV_LINE.fullmatch(ln):
            raise ValueError(f"runner_env line is not KEY=value: {ln!r}")
    return "\n".join(lines) or None


class ResourceCreate(BaseModel):
    name: NonEmptyStr
    kind: ResourceKind
    available_from: str = "09:00"
    available_to: str = "17:00"
    available_days: int = 31  # Mon-Fri bitmask
    spans_ids: list[BodyId] = []  # lanes this resource is built from (see ResourceSpan)
    member_ids: list[BodyId] = []  # lanes that serve this pool (see ResourcePool)
    runner_env: Optional[str] = None
    # Left out: 2 for a person, no limit otherwise. Send null for no limit.
    max_projects_per_day: Optional[int] = Field(default=None, ge=1, le=MAX_DB_INT)

    @field_validator("runner_env")
    @classmethod
    def check_runner_env(cls, v: Optional[str]) -> Optional[str]:
        return _validate_runner_env(v)

    @model_validator(mode="after")
    def default_project_cap(self) -> "ResourceCreate":
        if "max_projects_per_day" not in self.model_fields_set and self.kind == ResourceKind.human:
            self.max_projects_per_day = DEFAULT_HUMAN_PROJECTS_PER_DAY
        return self

    @model_validator(mode="after")
    def validate_availability(self) -> "ResourceCreate":
        _validate_time_str(self.available_from, "available_from")
        _validate_time_str(self.available_to, "available_to")
        fh, fm = map(int, self.available_from.split(":"))
        th, tm = map(int, self.available_to.split(":"))
        if (th * 60 + tm) <= (fh * 60 + fm):
            raise ValueError("available_to must be later than available_from")
        if not (1 <= self.available_days <= 127):
            raise ValueError("available_days must be a bitmask between 1 and 127")
        return self


class ResourceUpdate(BaseModel):
    name: Optional[NonEmptyStr] = None
    kind: Optional[ResourceKind] = None
    available_from: Optional[str] = None
    available_to: Optional[str] = None
    available_days: Optional[int] = None
    spans_ids: Optional[list[BodyId]] = None
    member_ids: Optional[list[BodyId]] = None
    runner_env: Optional[str] = None
    max_projects_per_day: Optional[int] = Field(default=None, ge=1, le=MAX_DB_INT)  # null = no limit

    @field_validator("runner_env")
    @classmethod
    def check_runner_env(cls, v: Optional[str]) -> Optional[str]:
        return _validate_runner_env(v)


class ResourceRead(BaseModel):
    id: int
    name: str
    kind: ResourceKind
    available_from: str
    available_to: str
    available_days: int
    spans_ids: list[int] = []
    member_ids: list[int] = []
    runner_env: Optional[str] = None
    max_projects_per_day: Optional[int] = None

    model_config = {"from_attributes": True}


def _validate_date_range(start: Optional[datetime], end: Optional[datetime]) -> None:
    if start is not None and end is not None and end < start:
        raise ValueError("end_date must not be before start_date")


def _reject_removed_fields(data):
    """depends_on_id was removed: refuse it rather than silently drop the
    dependency, so an old client gets a 422 instead of a task that runs early."""
    if isinstance(data, dict) and "depends_on_id" in data:
        raise ValueError("depends_on_id was removed: send depends_on_ids (a list) instead")
    return data


class TaskCreate(BaseModel):
    title: NonEmptyStr
    description: Optional[str] = None
    command: Optional[str] = None
    project_id: BodyId
    resource_ids: list[BodyId] = []
    depends_on_ids: list[BodyId] = []
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    duration: Optional[PositiveFloat] = None
    status: TaskStatus = TaskStatus.todo
    notify: bool = False

    def all_dependency_ids(self) -> list[int]:
        return sorted(set(self.depends_on_ids))

    @model_validator(mode="before")
    @classmethod
    def no_depends_on_id(cls, data):
        return _reject_removed_fields(data)

    @model_validator(mode="after")
    def end_after_start(self) -> "TaskCreate":
        _validate_date_range(self.start_date, self.end_date)
        return self


class TaskUpdate(BaseModel):
    title: Optional[NonEmptyStr] = None
    description: Optional[str] = None
    command: Optional[str] = None
    resource_ids: Optional[list[BodyId]] = None
    # Replaces the task's dependencies ([] clears them).
    depends_on_ids: Optional[list[BodyId]] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    duration: Optional[PositiveFloat] = None
    status: Optional[TaskStatus] = None
    exit_code: Optional[int] = None
    log_tail: Optional[str] = None
    pinned: Optional[bool] = None
    notify: Optional[bool] = None
    dependency_broken: Optional[bool] = None
    project_id: Optional[BodyId] = None

    @model_validator(mode="before")
    @classmethod
    def no_depends_on_id(cls, data):
        return _reject_removed_fields(data)

    @model_validator(mode="after")
    def end_after_start(self) -> "TaskUpdate":
        _validate_date_range(self.start_date, self.end_date)
        return self


class TaskSummary(BaseModel):
    """A task as the list endpoint returns it: everything except log_tail,
    which can be large and is fetched per task (GET /api/tasks/{id})."""
    id: int
    title: str
    description: Optional[str] = None
    command: Optional[str] = None
    status: TaskStatus
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    duration: Optional[float] = None
    worked_hours: Optional[float] = None
    exit_code: Optional[int] = None
    project_id: int
    resource_ids: list[int] = []
    depends_on_ids: list[int] = []
    pinned: bool = False
    notify: bool = False
    dependency_broken: bool = False
    pool_id: Optional[int] = None

    model_config = {"from_attributes": True}


class TaskRead(TaskSummary):
    log_tail: Optional[str] = None


class RunnerClaimRead(TaskRead):
    """TaskRead extended with project context for the runner daemon."""
    project_directory: Optional[str] = None
    # Ollama instances the runner empties before starting the task: this
    # lane's and those of lanes sharing its cards (from OLLAMA_URL in each
    # resource's runner_env).
    unload_urls: list[str] = []


class DayUtilizationRead(BaseModel):
    day: date
    committed: float  # hours of tasks assigned
    capacity: float   # hours of availability
    net: float        # capacity - committed (positive = spare, negative = over)

    model_config = {"from_attributes": True}


class ConflictTaskRead(BaseModel):
    id: int
    title: str

    model_config = {"from_attributes": True}


class ConflictRead(BaseModel):
    day: date
    committed: float
    capacity: float
    overage: float
    tasks: list[ConflictTaskRead]

    model_config = {"from_attributes": True}


class ResourceScheduleRead(BaseModel):
    resource_id: int
    resource_name: str
    days: list[DayUtilizationRead]


class WindowCreate(BaseModel):
    day_of_week: int = Field(ge=0, le=6)
    from_time: str
    to_time: str

    @model_validator(mode="after")
    def validate_times(self) -> "WindowCreate":
        _validate_time_str(self.from_time, "from_time")
        _validate_time_str(self.to_time, "to_time")
        fh, fm = map(int, self.from_time.split(":"))
        th, tm = map(int, self.to_time.split(":"))
        if (th * 60 + tm) <= (fh * 60 + fm):
            raise ValueError("to_time must be later than from_time")
        return self


class WindowRead(BaseModel):
    id: int
    resource_id: int
    day_of_week: int
    from_time: str
    to_time: str

    model_config = {"from_attributes": True}


class BlockoutCreate(BaseModel):
    start_date: date
    end_date: date
    from_time: Optional[str] = None
    to_time: Optional[str] = None
    note: Optional[str] = None

    @model_validator(mode="after")
    def validate_blockout(self) -> "BlockoutCreate":
        if self.end_date < self.start_date:
            raise ValueError("end_date must not be before start_date")
        if self.from_time is not None:
            _validate_time_str(self.from_time, "from_time")
        if self.to_time is not None:
            _validate_time_str(self.to_time, "to_time")
        if self.from_time is not None and self.to_time is not None:
            fh, fm = map(int, self.from_time.split(":"))
            th, tm = map(int, self.to_time.split(":"))
            if (th * 60 + tm) <= (fh * 60 + fm):
                raise ValueError("to_time must be later than from_time")
        return self


class BlockoutRead(BaseModel):
    id: int
    resource_id: int
    start_date: date
    end_date: date
    from_time: Optional[str] = None
    to_time: Optional[str] = None
    note: Optional[str] = None

    model_config = {"from_attributes": True}


class CycleStepCreate(BaseModel):
    title: NonEmptyStr
    duration: Optional[PositiveFloat] = None
    command: Optional[str] = None
    resource_ids: list[BodyId] = []
    position: int = Field(default=0, ge=0)


class CycleStepUpdate(BaseModel):
    title: Optional[NonEmptyStr] = None
    duration: Optional[PositiveFloat] = None
    command: Optional[str] = None
    resource_ids: Optional[list[BodyId]] = None
    position: Optional[int] = Field(default=None, ge=0)


class CycleStepRead(BaseModel):
    id: int
    template_id: int
    position: int
    title: str
    duration: Optional[float] = None
    command: Optional[str] = None
    resource_ids: list[int] = []

    model_config = {"from_attributes": True}


class CycleTemplateCreate(BaseModel):
    name: NonEmptyStr


class CycleTemplateUpdate(BaseModel):
    name: NonEmptyStr


class CycleTemplateRead(BaseModel):
    id: int
    name: str
    steps: list[CycleStepRead] = []

    model_config = {"from_attributes": True}


class CycleInstantiate(BaseModel):
    project_id: BodyId


class SettingsRead(BaseModel):
    timezone: str
    caldav_default_project_id: Optional[int] = None
    notify_email: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_user: Optional[str] = None
    smtp_from: Optional[str] = None
    smtp_tls: bool = True
    smtp_password_set: bool = False  # never return the actual password
    runner_folder: Optional[str] = None
    lane_settle_minutes: int = 5
    auto_reflow_minutes: int = 60
    age_priority_days: int = 7

    model_config = {"from_attributes": True}


class SettingsUpdate(BaseModel):
    timezone: Optional[str] = None
    caldav_default_project_id: Optional[int] = None
    notify_email: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from: Optional[str] = None
    smtp_tls: Optional[bool] = None
    runner_folder: Optional[str] = None
    lane_settle_minutes: Optional[int] = Field(default=None, ge=0, le=120)
    auto_reflow_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    age_priority_days: Optional[int] = Field(default=None, ge=0, le=365)

    @field_validator("timezone")
    @classmethod
    def valid_tz(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, KeyError):
            raise ValueError(f"'{v}' is not a valid IANA timezone")
        return v


class UnscheduledTaskRead(BaseModel):
    id: int
    title: str
    reason: str


class ReflowResultRead(BaseModel):
    changed: int
    pinned: int
    unscheduled: list[UnscheduledTaskRead] = []
