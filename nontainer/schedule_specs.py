"""Shared parser and timing rules for the desired state under cron/."""

from __future__ import annotations

import hashlib
import posixpath
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import SessionIdError
from .protocol import validate_session_id

_DAY = 86_400
_GREGORIAN_CYCLE = 146_097
_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
}
_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", re.ASCII)
_NUMBER = re.compile(r"[0-9]+")
_DURATION = re.compile(
    r"(?=.+)(?:([0-9]+)w)?(?:([0-9]+)d)?(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?"
)
_ISO = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)
_OPTIONS = {
    "home",
    "since",
    "resumed",
    "until",
    "tz",
    "notify",
    "overlap",
    "timeout",
    "writes",
    "paused",
    "late",
}
_FIELDS = (
    ("minute", 0, 59, {}),
    ("hour", 0, 23, {}),
    ("day of month", 1, 31, {}),
    (
        "month",
        1,
        12,
        dict(
            zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13))
        ),
    ),
    (
        "day of week",
        0,
        7,
        dict(zip(("sun", "mon", "tue", "wed", "thu", "fri", "sat"), range(7))),
    ),
)

ScheduleState = Literal["active", "paused", "not enabled here"]


@dataclass(frozen=True)
class ScheduleError:
    name: str
    path: str
    message: str
    revision: str


@dataclass(frozen=True)
class ScheduleSpec:
    name: str
    path: str
    home: str | None
    since: float | None
    when: str
    command: str
    tz: str
    notify: str
    overlap: str
    timeout: float
    writes: bool
    paused: bool
    late: float
    at: float | None
    revision: str
    state: ScheduleState
    shortest_gap: float | None
    _cron: _Cron | None = field(repr=False, compare=False)
    _zone: ZoneInfo = field(repr=False, compare=False)
    until: float | None = None
    every: int | None = None
    resumed: float | None = None

    def expired(self, now: float) -> bool:
        """The exclusive upper bound applies to automatic starts only."""
        return self.until is not None and now >= self.until

    @property
    def can_write(self) -> bool:
        return self.writes or self.shortest_gap is None or self.shortest_gap >= 3600

    def next_after(self, instant: float) -> float | None:
        """The first nominal due time strictly after a UTC timestamp."""
        if self.every is not None:
            if self.since is None:
                return None
            if self.resumed is not None:
                instant = max(instant, self.resumed)
            return interval_slot(self.since, self.every, instant, forward=True)
        if self._cron is None:
            return self.at if self.at is not None and instant < self.at else None
        return self._cron.search(instant, self._zone, forward=True)

    def next_nominal(self, now: float) -> float | None:
        """First future calendar time, respecting the start of a recurring schedule."""
        if self.at is None and self.since is not None:
            now = max(now, self.since)
        due = self.next_after(now)
        return None if due is not None and self.expired(due) else due

    def previous_at(self, instant: float) -> float | None:
        """The last nominal due time at or before a UTC timestamp."""
        if self.every is not None:
            if self.since is None:
                return None
            due = interval_slot(self.since, self.every, instant, forward=False)
            if self.resumed is not None and due is not None and due <= self.resumed:
                return None
            return due
        if self._cron is None:
            return self.at if self.at is not None and instant >= self.at else None
        return self._cron.search(instant, self._zone, forward=False)

    def matches(self, instant: float) -> bool:
        """Whether the current expression produces this exact UTC instant."""
        return self.previous_at(instant) == instant


def schedule_path(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ValueError(
            f"invalid schedule name {name!r}; use letters, digits, '_', '-' or '.'"
        )
    return f"cron/{name}.cron"


def parse_duration(value: str) -> int:
    parsed = _DURATION.fullmatch(value)
    if parsed is None:
        raise ValueError(
            f"invalid duration {value!r}; use a duration like 30s, 5m or 1h30m"
        )
    return sum(
        int(count or 0) * seconds
        for count, seconds in zip(parsed.groups(), (7 * _DAY, _DAY, 3600, 60, 1))
    )


def format_duration(seconds: float) -> str:
    remaining = int(seconds)
    parts = []
    for unit, scale in (("d", _DAY), ("h", 3600), ("m", 60), ("s", 1)):
        count, remaining = divmod(remaining, scale)
        if count:
            parts.append(f"{count}{unit}")
    return "".join(parts) or "0s"


def parse_interval(value: str, minimum: int) -> int:
    if type(minimum) is not int or minimum < 1:
        raise ValueError("minimum interval must be a positive whole number of seconds")
    seconds = parse_duration(value)
    if seconds < minimum:
        raise ValueError(f"minimum interval is {format_duration(minimum)}")
    if seconds > (datetime.max - datetime.min).total_seconds():
        raise ValueError("interval outside timestamp range")
    return seconds


def interval_slot(
    anchor: float, seconds: int, now: float, *, forward: bool
) -> float | None:
    """Grid starts one period after activation. Never step through missed runs."""
    # Estimate the index, then compare the actual UTC timestamp at the
    # boundary. Subtracting two floats can round a just-early time up.
    index = max(0, int((now - anchor) // seconds))
    if index and anchor + index * seconds > now:
        index -= 1
    elif anchor + (index + 1) * seconds <= now:
        index += 1
    if forward:
        index += 1
    due = anchor + index * seconds
    # UTC year 10000 is outside datetime's representable range.
    return due if index and due < 253402300800 else None


def every_expression(value: str, *, min_interval: int = 60) -> str:
    return f"@every {format_duration(parse_interval(value, min_interval))}"


def get_zone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"unknown time zone {value!r}; use an IANA zone such as UTC"
        ) from None


def parse_time(value: str, zone: ZoneInfo) -> float:
    if not _ISO.fullmatch(value):
        raise ValueError(f"invalid time {value!r}; use YYYY-MM-DDTHH:MM[:SS]")
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo else _local_timestamp(parsed, zone)
    except (ValueError, OverflowError, OSError):
        raise ValueError(f"invalid time {value!r}") from None


def format_time(instant: float, zone: ZoneInfo | None = None) -> str:
    text = datetime.fromtimestamp(instant, zone or UTC).isoformat(timespec="seconds")
    return text.removesuffix("+00:00") + "Z" if text.endswith("+00:00") else text


def _local_timestamp(wall: datetime, zone: ZoneInfo) -> float:
    """Use the first occurrence of a fold and snap a gap to its end."""
    first = wall.replace(tzinfo=zone, fold=0).timestamp()
    back = datetime.fromtimestamp(first, zone).replace(tzinfo=None)
    if wall == back:
        return first
    # A gap's fold-0 reading round-trips to the far side of the gap. Find
    # the first valid local second between the requested wall time and there.
    low, high = 0, int((back - wall).total_seconds())
    while high - low > 1:
        mid = (low + high) // 2
        local = wall + timedelta(seconds=mid)
        reading = local.replace(tzinfo=zone, fold=0).timestamp()
        if datetime.fromtimestamp(reading, zone).replace(tzinfo=None) == local:
            high = mid
        else:
            low = mid
    return (wall + timedelta(seconds=high)).replace(tzinfo=zone, fold=0).timestamp()


def _field_value(
    value: str, label: str, low: int, high: int, names: dict[str, int]
) -> int:
    if _NUMBER.fullmatch(value):
        number = int(value)
    else:
        number = names.get(value.lower(), -1)
    if not low <= number <= high:
        raise ValueError(f"invalid cron {label} {value!r}; expected {low}–{high}")
    return number


def _field_values(text: str, index: int) -> tuple[int, ...]:
    label, low, high, names = _FIELDS[index]
    values: set[int] = set()
    for part in text.split(","):
        value, slash, count = part.partition("/")
        step = int(count) if _NUMBER.fullmatch(count) else 0
        if slash and step < 1:
            raise ValueError(f"invalid cron {label} step in {part!r}")
        if value == "*":
            start, end = low, 6 if index == 4 else high
        else:
            first, dash, last = value.partition("-")
            start = _field_value(first, label, low, high, names)
            end = (
                _field_value(last, label, low, high, names)
                if dash
                else high
                if slash
                else start
            )
        if start > end:
            raise ValueError(
                f"invalid cron {label} range {value!r}; use an ascending range"
            )
        sequence = range(start, end + 1, step if slash else 1)
        if slash and value == "*" and len(range(start, end + 1)) % step:
            explicit = ",".join(map(str, sequence))
            raise ValueError(
                f"{part!r} does not divide the cron {label} field evenly; write {explicit!r} if intended"
            )
        values.update(number % 7 if index == 4 else number for number in sequence)
    return tuple(sorted(values))


@dataclass(frozen=True)
class _Cron:
    minutes: tuple[int, ...]
    days: tuple[int, ...]
    months: tuple[int, ...]
    weekdays: tuple[int, ...]
    dom_restricted: bool
    dow_restricted: bool

    def on(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        return (
            (dom or dow)
            if self.dom_restricted and self.dow_restricted
            else (dom and dow)
        )

    def search(self, instant: float, zone: ZoneInfo, *, forward: bool) -> float | None:
        local = datetime.fromtimestamp(instant, zone)
        today = local.date().toordinal()
        minute = local.hour * 60 + local.minute
        end = (
            min(date.max.toordinal(), today + _GREGORIAN_CYCLE)
            if forward
            else max(1, today - _GREGORIAN_CYCLE)
        )
        # A fold can return to yesterday after midnight already fired.
        # Check that next date first, still comparing each slot in UTC.
        start = today
        if not forward and local.fold and today < date.max.toordinal():
            midnight = datetime.fromordinal(today + 1)
            if _local_timestamp(midnight, zone) <= instant:
                start += 1
        step = 1 if forward else -1
        for ordinal in range(start, end + step, step):
            day = date.fromordinal(ordinal)
            if not self.on(day):
                continue
            minutes = self.minutes
            if ordinal == today and (forward or local.fold == 0):
                split = bisect_right(minutes, minute)
                minutes = minutes[split:] if forward else minutes[:split]
            midnight = datetime(day.year, day.month, day.day)
            for slot in minutes if forward else reversed(minutes):
                due = _local_timestamp(midnight + timedelta(minutes=slot), zone)
                if (forward and due > instant) or (not forward and due <= instant):
                    return due
        return None


@lru_cache(maxsize=512)
def _cron(expression: str) -> _Cron:
    if expression.startswith("@") and expression not in _MACROS:
        raise ValueError(f"unknown cron macro {expression!r}")
    words = _MACROS.get(expression, expression).split()
    if len(words) == 6:
        raise ValueError(
            f"invalid cron expression {expression!r}; use five fields without "
            "seconds. The shortest calendar cron period is one minute (* * * * *)."
        )
    if len(words) != 5:
        raise ValueError(
            f"invalid cron expression {expression!r}; use five fields or a supported macro"
        )
    minutes, hours, days, months, weekdays = (
        _field_values(word, index) for index, word in enumerate(words)
    )
    return _Cron(
        tuple(hour * 60 + minute for hour in hours for minute in minutes),
        days,
        months,
        weekdays,
        not words[2].startswith("*"),
        not words[4].startswith("*"),
    )


def validate_cron(expression: str, *, require_occurrence: bool = False) -> None:
    """Check syntax and optionally reject impossible dates such as February 31."""
    cron = _cron(expression)
    if require_occurrence:
        _calendar_gap(cron)


def next_cron(expression: str, zone: ZoneInfo, instant: float) -> float | None:
    """The earliest nominal occurrence strictly after a Unix timestamp."""
    return _cron(expression).search(instant, zone, forward=True)


def previous_cron(expression: str, zone: ZoneInfo, instant: float) -> float | None:
    """The latest nominal occurrence at or before a Unix timestamp."""
    return _cron(expression).search(instant, zone, forward=False)


@lru_cache(maxsize=512)
def _calendar_gap(cron: _Cron) -> int:
    start = date(2000, 1, 1).toordinal()
    minutes = cron.minutes
    daily = min((b - a for a, b in zip(minutes, minutes[1:])), default=float("inf"))
    overnight = 1440 + minutes[0] - minutes[-1]
    previous = None
    gap = daily
    for ordinal in range(start, start + _GREGORIAN_CYCLE * 2):
        if not cron.on(date.fromordinal(ordinal)):
            if previous is None and ordinal >= start + _GREGORIAN_CYCLE:
                raise ValueError("cron expression never occurs")
            continue
        if previous is not None:
            gap = min(gap, overnight + 1440 * (ordinal - previous - 1))
        if gap <= overnight or ordinal >= start + _GREGORIAN_CYCLE:
            return int(gap * 60)
        previous = ordinal
    raise ValueError("cron expression never occurs")


@lru_cache(maxsize=64)
def _forward_transitions(zone: ZoneInfo) -> tuple[int, ...]:
    """Forward clock shifts over one Gregorian cycle of the zone's rules."""
    if zone.key in {"UTC", "Etc/UTC", "Etc/GMT", "GMT"}:
        return ()
    start = int(datetime(2000, 1, 1, tzinfo=UTC).timestamp())
    transitions = []
    previous = datetime.fromtimestamp(start, zone).utcoffset()
    for day in range(start + _DAY, start + _GREGORIAN_CYCLE * _DAY + 1, _DAY):
        offset = datetime.fromtimestamp(day, zone).utcoffset()
        if offset > previous:
            low, high = day - _DAY, day
            while high - low > 1:
                mid = (low + high) // 2
                if datetime.fromtimestamp(mid, zone).utcoffset() > previous:
                    high = mid
                else:
                    low = mid
            transitions.append(high)
        previous = offset
    return tuple(transitions)


@lru_cache(maxsize=512)
def _shortest_gap(cron: _Cron, zone: ZoneInfo) -> float:
    gap = float(_calendar_gap(cron))
    if gap == 60:
        return gap
    for transition in _forward_transitions(zone):
        before = cron.search(transition - 1, zone, forward=False)
        at = cron.search(transition, zone, forward=False)
        after = cron.search(transition, zone, forward=True)
        if before is not None and after is not None:
            shifted_gap = (
                min(transition - before, after - transition)
                if at == transition
                else after - before
            )
            gap = min(gap, shifted_gap)
            if gap == 60:
                break
    return gap


def _option_comment(line: str) -> str | None:
    comment = line.removeprefix("#").lstrip()
    return comment if line.startswith("#") and re.match(r"[^\s=]+=", comment) else None


def _file_parts(contents: str) -> tuple[dict[str, str], str]:
    options: dict[str, str] = {}
    commands = []
    for line in contents.splitlines():
        line = line.strip()
        if not line:
            continue
        if not line.startswith("#"):
            commands.append(line)
            continue
        comment = _option_comment(line)
        if comment is None:
            continue
        for pair in comment.split():
            name, equals, value = pair.partition("=")
            if name in options:
                raise ValueError(f"duplicate cron option {name!r}")
            if name == "jitter":
                raise ValueError("jitter is not supported yet")
            if name not in _OPTIONS:
                raise ValueError(f"unknown cron option {name!r}")
            if not equals or not value:
                raise ValueError(f"cron option {name!r} needs a value")
            options[name] = value
    if len(commands) != 1:
        raise ValueError("expected one schedule line")
    return options, commands[0]


def _boolean(options: dict[str, str], key: str) -> bool:
    value = options.get(key, "false")
    if value not in {"true", "false"}:
        raise ValueError(f"{key} needs true or false")
    return value == "true"


def _when_and_command(line: str) -> tuple[str, str]:
    first, *rest = line.split(maxsplit=1)
    if first in ("@at", "@every"):
        parts = line.split(maxsplit=2)
        if len(parts) == 3:
            return f"{first} {parts[1]}", parts[2]
    elif first.startswith("@"):
        if first not in _MACROS:
            raise ValueError(f"unknown cron macro {first!r}")
        if rest:
            return first, rest[0]
    else:
        parts = line.split(maxsplit=5)
        if len(parts) == 6:
            return " ".join(parts[:5]), parts[5]
    raise ValueError("expected WHEN followed by a command")


def parse_schedule(
    name: str, contents: str | bytes, session: str, *, min_interval: int = 60
) -> ScheduleSpec:
    """Parse a cron file and derive its state in the given home session."""
    path = schedule_path(name)
    raw = contents.encode("utf-8") if isinstance(contents, str) else contents
    if b"\0" in raw:
        raise ValueError("cron files cannot contain NUL bytes")
    try:
        options, line = _file_parts(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ValueError("cron files must be UTF-8 text") from None
    tz = options.get("tz", "UTC")
    zone = get_zone(tz)
    home = options.get("home")
    if home is not None:
        try:
            validate_session_id(home)
        except SessionIdError as e:
            raise ValueError(str(e)) from None
    since = parse_time(options["since"], UTC) if "since" in options else None
    if home is not None and since is None:
        raise ValueError(
            "a schedule with home needs since; use ws-cron resume to adopt a file without home"
        )
    notify = options.get("notify", "fail")
    overlap = options.get("overlap", "skip")
    if notify == "change":
        raise ValueError("notify=change is not supported yet")
    if notify not in {"fail", "none"}:
        raise ValueError("notify needs fail or none")
    if overlap in {"allow", "replace"}:
        raise ValueError(f"overlap={overlap} is not supported yet")
    if overlap != "skip":
        raise ValueError("overlap needs skip")
    writes = _boolean(options, "writes")
    paused = _boolean(options, "paused")
    state: ScheduleState = (
        "not enabled here" if home != session else "paused" if paused else "active"
    )
    when, command = _when_and_command(line)
    at, cron, shortest_gap, every = None, None, None, None
    resumed = parse_time(options["resumed"], UTC) if "resumed" in options else None
    until = parse_time(options["until"], zone) if "until" in options else None
    if when.startswith("@at "):
        if until is not None:
            raise ValueError("until applies only to recurring schedules")
        at = parse_time(when[4:], zone)
    else:
        if "late" in options:
            raise ValueError("late applies only to @at")
        if when.startswith("@every "):
            every = shortest_gap = parse_interval(when[7:], min_interval)
        else:
            cron = _cron(when)
            shortest_gap = _shortest_gap(cron, zone)
    timeout = (
        parse_duration(options["timeout"])
        if "timeout" in options
        else (3600 if shortest_gap is None else max(1, int(shortest_gap * 0.9)))
    )
    late = parse_duration(options.get("late", "1h"))
    if late > 86400:
        raise ValueError("late cannot exceed 1d")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    return ScheduleSpec(
        name=name,
        path=path,
        home=home,
        since=since,
        until=until,
        every=every,
        resumed=resumed,
        when=when,
        command=command,
        tz=tz,
        notify=notify,
        overlap=overlap,
        timeout=timeout,
        writes=writes,
        paused=paused,
        late=late,
        at=at,
        revision=hashlib.sha256(raw).hexdigest(),
        state=state,
        shortest_gap=shortest_gap,
        _cron=cron,
        _zone=zone,
    )


def rewrite_options(contents: str, **changes: str) -> str:
    """Change options while preserving the command line and ordinary comments."""
    options, _ = _file_parts(contents)
    options.update(changes)
    lines = [
        line for line in contents.splitlines() if _option_comment(line.strip()) is None
    ]
    return (
        "# "
        + " ".join(f"{key}={val}" for key, val in options.items())
        + "\n"
        + "\n".join(lines)
        + "\n"
    )


def read_schedules(
    fs: Any, root: str, session: str, *, min_interval: int = 60
) -> tuple[dict[str, ScheduleSpec], dict[str, ScheduleError]]:
    """Read the immediate cron/ files from a workspace tree or snapshot."""
    specs: dict[str, ScheduleSpec] = {}
    errors: dict[str, ScheduleError] = {}
    directory = posixpath.join(root, "cron")
    try:
        entries = fs.list(directory)
    except FileNotFoundError:
        return specs, errors
    except NotADirectoryError:
        raw = fs.read(directory)
        errors["cron/"] = ScheduleError(
            "cron/",
            "cron",
            "expected cron/ to be a directory",
            hashlib.sha256(raw).hexdigest(),
        )
        return specs, errors
    for entry in sorted(entries):
        if not entry.endswith(".cron") or fs.isdir(posixpath.join(directory, entry)):
            continue
        name = entry.removesuffix(".cron")
        try:
            raw = fs.read(posixpath.join(directory, entry))
        except FileNotFoundError:
            continue
        try:
            specs[name] = parse_schedule(name, raw, session, min_interval=min_interval)
        except ValueError as e:
            errors[name] = ScheduleError(
                name, f"cron/{entry}", str(e), hashlib.sha256(raw).hexdigest()
            )
    return specs, errors
