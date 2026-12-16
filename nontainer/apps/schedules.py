"""Host-owned reconciliation and admission for a deployment's scheduled POSTs."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from .._kvdoc import KvDocument, compact_json
from ..schedule_specs import (
    get_zone,
    interval_slot,
    next_cron,
    parse_duration,
    parse_interval,
    previous_cron,
    schedule_path,
    validate_cron,
)
from ._claims import ClaimTimes, append_claim, compact, prune

if TYPE_CHECKING:
    from ..store import Store

_DAY = 86400
_AT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.][0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-5][0-9])"
)
_FIELDS = {"id", "at", "cron", "every", "tz", "late", "route", "body"}


@dataclass(frozen=True)
class AppSchedule:
    id: str
    route: str
    body: Any
    at: float | None
    cron: str | None
    tz: str
    late: int
    cutoff: float | None
    every: int | None = None

    def next_after(self, now: float) -> float | None:
        """Next nominal time strictly after now and any recurring cutoff.

        Holds, claims and deployment state belong to the registry snapshot.
        """
        if self.at is not None:
            return self.at if self.at > now else None
        assert self.cutoff is not None
        if self.every is not None:
            return interval_slot(self.cutoff, self.every, now, forward=True)
        assert self.cron is not None
        return next_cron(self.cron, get_zone(self.tz), max(now, self.cutoff))

    def previous_at(self, now: float) -> float | None:
        """Latest occurrence at or before now, respecting recurring activation."""
        if self.at is not None:
            return self.at if self.at <= now else None
        assert self.cutoff is not None
        if self.every is not None:
            return interval_slot(self.cutoff, self.every, now, forward=False)
        assert self.cron is not None
        due = previous_cron(self.cron, get_zone(self.tz), now)
        return due if due is not None and due > self.cutoff else None


@dataclass(frozen=True)
class AppScheduleRun:
    deployment: str
    version: str
    id: str
    due: float
    fire: str
    route: str
    body: Any
    started: float
    coalesced: int = 0
    every: int | None = None
    waited: float = 0


@dataclass(frozen=True)
class AppScheduleRecord:
    version: str
    id: str
    due: float
    fire: str
    state: str
    started: float | None
    finished: float
    error: str | None
    coalesced: int = 0


@dataclass(frozen=True)
class AppScheduleStats:
    """Settled decisions for one ID, independent of the shared history cap."""

    last: AppScheduleRecord
    runs: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    missed: int = 0
    overlaps: int = 0
    coalesced: int = 0
    overruns: int = 0
    last_lag: float | None = None
    last_duration: float | None = None
    last_wait: float | None = None


@dataclass(frozen=True)
class AppScheduleSnapshot:
    deployment: str
    version: str
    generation: int
    enabled: bool
    resumed: float | None
    discovery_error: str | None
    schedules: dict[str, AppSchedule]
    errors: dict[str, str]
    ignored: dict[int, str]
    holds: dict[str, str]
    running: dict[str, AppScheduleRun]
    history: tuple[AppScheduleRecord, ...]
    claims: dict[str, Sequence[float]] = field(default_factory=dict)
    # Latest interval decision on the current grid. Older slots skipped
    # during downtime stay skipped even when another clock runs behind.
    through: dict[str, float] = field(default_factory=dict)
    stats: dict[str, AppScheduleStats] = field(default_factory=dict)
    claim_bytes: int = 0

    def candidates(self, now: float) -> dict[str, float]:
        """Unsettled nominal times worth checking against a fresh discovery.

        Include possible misses and overlaps for admission to decide. Never
        use this snapshot alone as authority to run.
        """
        due = {}
        if self.enabled and not self.discovery_error:
            for name, spec in self.schedules.items():
                nominal = spec.previous_at(now)
                if (
                    nominal is not None
                    and nominal > self.through.get(name, -math.inf)
                    and name not in self.holds
                    and (self.resumed is None or nominal >= self.resumed)
                    and nominal not in self.claims.get(name, ())
                    and (name not in self.running or self.running[name].due != nominal)
                ):
                    due[name] = nominal
        return due


def _encode_state(state: dict) -> bytes:
    # A tagged pair keeps older object-only readers from silently treating
    # a compact run as an unclaimed timestamp and replaying its effects.
    return compact_json(["claims-v1", state])


def _decode_state(raw: bytes) -> dict:
    data = json.loads(raw)
    if isinstance(data, dict):
        state = data
        for name, dues in state.get("claims", {}).items():
            state["claims"][name] = compact(dues)
    elif isinstance(data, list) and len(data) == 2 and data[0] == "claims-v1":
        state = data[1]
    else:
        raise ValueError("unsupported app schedule registry format")

    if "through" in state:
        return state

    # Older registries store decisions but no interval progress. Claims
    # survive cadence changes and a running POST has no settled claim yet.
    progress = {}
    for name, (cron, period, anchor) in state.get("cadences", {}).items():
        if cron is not None:
            continue
        decisions = list(ClaimTimes(state.get("claims", {}).get(name, ())))
        if run := state.get("running", {}).get(name):
            decisions.append(run["due"])
        latest = max(
            (
                due
                for due in decisions
                if interval_slot(anchor, period, due, forward=False) == due
            ),
            default=None,
        )
        if latest is not None:
            progress[name] = latest
    state["through"] = progress
    return state


def _snapshot(deployment, state):
    return AppScheduleSnapshot(
        deployment,
        state["version"],
        state["generation"],
        state["enabled"],
        state.get("resumed"),
        state.get("discovery_error"),
        {k: AppSchedule(**v) for k, v in state.get("schedules", {}).items()},
        state.get("errors", {}),
        {int(k): v for k, v in state.get("ignored", {}).items()},
        state.get("holds", {}),
        {k: AppScheduleRun(**v) for k, v in state.get("running", {}).items()},
        tuple(AppScheduleRecord(**v) for v in state.get("history", [])),
        {name: ClaimTimes(blocks) for name, blocks in state.get("claims", {}).items()},
        state.get("through", {}),
        {
            name: AppScheduleStats(**{**row, "last": AppScheduleRecord(**row["last"])})
            for name, row in state.get("stats", {}).items()
        },
        len(compact_json(state.get("claims", {}))),
    )


def _check_id(name):
    if not isinstance(name, str):
        raise ValueError("missing or invalid schedule id")
    schedule_path(name)  # same ID grammar as workspace schedules


def _entry(row, validate_route, max_body_bytes, min_interval):
    # A decoded NaN or lone surrogate must not reach the POST or poison peers.
    json.dumps(row, allow_nan=False, ensure_ascii=False).encode("utf-8")
    unknown = row.keys() - _FIELDS
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    if len(row.keys() & {"at", "cron", "every"}) != 1:
        raise ValueError("specify exactly one of at, cron or every")
    for key in ("route", "at", "cron", "every", "tz", "late"):
        if key in row and not isinstance(row[key], str):
            raise ValueError(f"{key} must be a string")
    if not row.get("route"):
        raise ValueError("missing route")
    late = parse_duration(row.get("late", "1h"))
    if late > _DAY:
        raise ValueError("late cannot exceed 1d")
    zone = row.get("tz", "UTC")
    at = every = None
    if "every" in row:
        if "tz" in row:
            raise ValueError("every measures elapsed time. Use tz only with cron")
        every = parse_interval(row["every"], min_interval)
    elif "at" in row:
        if "tz" in row or not _AT.fullmatch(row["at"]):
            raise ValueError("at requires an explicit UTC offset and no tz")
        at = datetime.fromisoformat(row["at"]).astimezone(UTC).timestamp()
    else:
        if row["cron"].startswith("@every "):
            raise ValueError('use "every": "5m" for intervals, or five fields for cron')
        if len(row["cron"].split()) == 6:
            raise ValueError(
                'cron uses five fields (one minute minimum). Use "every": "10s" for elapsed seconds, subject to host limits'
            )
        try:
            get_zone(zone)
        except OSError as exc:
            raise ValueError("invalid time zone") from exc
        validate_cron(row["cron"], require_occurrence=True)
    body = row.get("body")
    if "body" in row and len(compact_json(body)) > max_body_bytes:
        raise ValueError("body exceeds byte limit")
    # Ensure deeply nested bodies can be embedded in the registry document.
    if body is not None:
        compact_json({"schedules": {row["id"]: {"body": body}}})
    validate_route(row["route"])
    return AppSchedule(
        row["id"], row["route"], body, at, row.get("cron"), zone, late, None, every
    )


def _validate(entries, validate_route, max_body_bytes, min_interval):
    positions = {}
    schedules, errors, ignored = {}, {}, {}
    for index, row in enumerate(entries):
        name = row.get("id") if isinstance(row, dict) else None
        try:
            _check_id(name)
        except ValueError as exc:
            ignored[index] = str(exc)
            continue
        positions.setdefault(name, []).append(index)
    for name, indices in positions.items():
        if len(indices) > 1:
            errors[name] = f"duplicate id at indices {indices}"
            continue
        try:
            schedules[name] = _entry(
                entries[indices[0]], validate_route, max_body_bytes, min_interval
            )
        except (ValueError, OverflowError, RecursionError) as exc:
            errors[name] = str(exc)
    return schedules, errors, ignored


class AppScheduleRegistry:
    """One CAS document per deployment, independent of sessions and publications.

    All times are Unix seconds. Take a snapshot *before* discovery. Reconcile
    or suspend returns None if another read or binding change won the race.
    """

    def __init__(
        self,
        store: Store,
        *,
        min_interval: int = 60,
        max_fast_intervals: int | None = None,
        history: int = 50,
        max_entries: int = 1000,
        max_bytes: int = 1_000_000,
        max_body_bytes: int = 64_000,
    ):
        if min(history, max_entries, max_bytes, max_body_bytes) < 1:
            raise ValueError("history and limits must be positive")
        if type(min_interval) is not int or min_interval < 1:
            raise ValueError("min_interval must be a positive whole number of seconds")
        if max_fast_intervals is not None and (
            type(max_fast_intervals) is not int or max_fast_intervals < 0
        ):
            raise ValueError("max_fast_intervals must be a nonnegative integer")
        self.max_fast_intervals = max_fast_intervals
        self.min_interval = min_interval
        self.store = store
        self.history = history
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_body_bytes = max_body_bytes

    def _doc(self, deployment):
        if not isinstance(deployment, str) or not deployment:
            raise ValueError("expected a nonempty deployment ID")
        return KvDocument(
            self.store.repo.store,
            f"@nontainer/app-schedules/{deployment}/",
            body_dir="bodies/",
            empty=dict,
            encode=_encode_state,
            decode=_decode_state,
            dump=compact_json,
            load=json.loads,
            what="app schedule registry",
        )

    def snapshot(self, deployment: str) -> AppScheduleSnapshot | None:
        state = self._doc(deployment).state()
        return _snapshot(deployment, state) if state else None

    def bind(
        self, deployment: str, version: str, *, now: float, enabled: bool = True
    ) -> AppScheduleSnapshot:
        """Set the active version. Disable when retiring the deployment. Rebinding is idempotent."""
        if not isinstance(version, str) or not version or not math.isfinite(now):
            raise ValueError("expected a version and finite timestamp")

        def change(state, read):
            if state.get("version") != version or state["enabled"] != enabled:
                if enabled and state.get("enabled") is False:
                    state["resumed"] = now
                state.update(
                    version=version,
                    enabled=enabled,
                    generation=state.get("generation", 0) + 1,
                    discovery_error="awaiting discovery",
                )
            return _snapshot(deployment, state), {}, set()

        return self._doc(deployment).change(change)

    def set_hold(self, deployment: str, id: str, reason: str | None) -> None:
        """Hold an ID across version changes and removals. None releases it."""
        _check_id(id)
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("expected a nonempty hold reason or None")

        def change(state, read):
            if not state:
                raise ValueError("unknown deployment")
            holds = state.setdefault("holds", {})
            if reason:
                holds[id] = reason
            else:
                holds.pop(id, None)
            return None, {}, set()

        self._doc(deployment).change(change)

    def _publish(self, view, edit):
        def change(state, read):
            if (
                state.get("generation") != view.generation
                or state["version"] != view.version
                or not state["enabled"]
            ):
                return None, {}, set()
            edit(state)
            state["generation"] += 1
            return _snapshot(view.deployment, state), {}, set()

        return self._doc(view.deployment).change(change)

    def suspend(
        self, view: AppScheduleSnapshot, error: str
    ) -> AppScheduleSnapshot | None:
        """Report a failed read. Keep the last complete view for inspection."""
        return self._publish(
            view,
            lambda state: state.update(discovery_error=error or "discovery failed"),
        )

    def reconcile(
        self,
        view: AppScheduleSnapshot,
        entries: object,
        *,
        validate_route: Callable[[str], None],
        now: float,
    ) -> AppScheduleSnapshot | None:
        """Apply one complete JSON list. The route validator raises ValueError."""
        if not math.isfinite(now):
            raise ValueError("expected finite timestamp")
        if not isinstance(entries, list) or len(entries) > self.max_entries:
            return self.suspend(view, "expected a list within the entry limit")
        try:
            raw = compact_json(entries)
            if len(raw) > self.max_bytes:
                return self.suspend(view, "discovery exceeds byte limit")
            rows = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            return self.suspend(view, "expected JSON entries")
        try:
            valid, errors, ignored = _validate(
                rows, validate_route, self.max_body_bytes, self.min_interval
            )
        except Exception as exc:
            # Only a validator's ValueError denotes a bad route. An unavailable
            # validator cannot vouch for any of the returned definitions.
            return self.suspend(view, f"schedule validation failed: {exc}")

        if self.max_fast_intervals is not None:
            fast = [
                name
                for name, spec in valid.items()
                if spec.every is not None and spec.every < 60
            ]
            # Apply the quota after validation. Invalid and duplicate rows
            # cannot displace a valid interval or suspend its peers.
            for name in fast[self.max_fast_intervals :]:
                del valid[name]
                errors[name] = (
                    f"sub-minute interval limit reached ({self.max_fast_intervals} per deployment). "
                    "Use every 1m or longer."
                )

        def edit(state):
            # Only invalid IDs retain old cadence metadata. Missing IDs lose it.
            old = state.get("cadences", {})
            cadences = {key: old[key] for key in errors if key in old}
            progress = state.setdefault("through", {})
            for key in list(progress):
                if key not in valid and key not in errors:
                    del progress[key]
            schedules = {}
            for name, spec in valid.items():
                row = vars(spec).copy()
                if spec.every is None:
                    progress.pop(name, None)
                if spec.at is None:
                    previous = old.get(name)
                    cadence = (
                        [None, spec.every]
                        if spec.every is not None
                        else [spec.cron, spec.tz]
                    )
                    if previous and previous[:2] == cadence:
                        cutoff = previous[2]
                    else:
                        cutoff = now
                        progress.pop(name, None)
                    cadences[name] = [*cadence, cutoff]
                    row["cutoff"] = cutoff
                schedules[name] = row
            state.update(
                schedules=schedules,
                cadences=cadences,
                errors=errors,
                ignored=ignored,
                discovery_error=None,
            )
            # Keep one summary per present ID. Removing a definition clears
            # its summary independently of the exact deduplication window.
            if "stats" in state:
                state["stats"] = {
                    name: row
                    for name, row in state["stats"].items()
                    if name in schedules or name in errors
                }
            # Keep the latest decision for a long-lived one-shot or sparse cron
            # so it cannot turn into a new miss after its late window closes.
            claims = state.get("claims", {})
            for name, blocks in list(claims.items()):
                if prune(
                    blocks, now, _DAY, keep_latest=name in schedules or name in errors
                ):
                    # A slow clock cannot reopen a window after another clock
                    # has already reclaimed its deduplication evidence.
                    state["pruned"] = max(now, state.get("pruned", now))
                if not claims[name]:
                    del claims[name]

        return self._publish(view, edit)

    def _record(self, state, record, *, run=None, duration=None):
        append_claim(
            state.setdefault("claims", {}).setdefault(record.id, []), record.due
        )
        history = state.setdefault("history", [])
        row = asdict(record)
        history.insert(0, row)
        del history[self.history :]
        if record.id not in state["schedules"] and record.id not in state["errors"]:
            return
        stats = state.setdefault("stats", {}).setdefault(record.id, {})
        stats["last"] = row
        stats["coalesced"] = stats.get("coalesced", 0) + record.coalesced
        if record.started is None:
            key = "missed" if record.state == "missed" else "overlaps"
            stats[key] = stats.get(key, 0) + 1
            return
        elapsed = (
            max(0, record.finished - record.started) if duration is None else duration
        )
        stats.update(
            runs=stats.get("runs", 0) + 1,
            last_lag=max(0, record.started - record.due),
            last_duration=elapsed,
            last_wait=run.waited if run else 0,
        )
        if run and run.every and elapsed > run.every:
            stats["overruns"] = stats.get("overruns", 0) + 1
        if record.state == "failed":
            stats["failures"] = stats.get("failures", 0) + 1
            stats["consecutive_failures"] = stats.get("consecutive_failures", 0) + 1
        elif record.state == "ok":
            stats["consecutive_failures"] = 0

    def admit(
        self,
        view: AppScheduleSnapshot,
        id: str,
        due: float,
        *,
        now: float,
        allow_start: bool = True,
        waited: float = 0,
    ) -> AppScheduleRun | None:
        """Return the pinned POST to the winner only. Record misses and overlaps
        even when allow_start=False leaves runnable work for another tick.
        """
        if not math.isfinite(waited) or waited < 0:
            raise ValueError("expected finite nonnegative wait")
        if not math.isfinite(now) or not math.isfinite(due):
            raise ValueError("expected finite timestamps")

        def change(state, read):
            if (
                state.get("generation") != view.generation
                or state["version"] != view.version
                or not state["enabled"]
                or state["discovery_error"]
                or id in state.get("holds", {})
                or id not in state["schedules"]
                or due < state.get("resumed", -math.inf)
                or due <= state.get("through", {}).get(id, -math.inf)
                or due in ClaimTimes(state.get("claims", {}).get(id, ()))
            ):
                return None, {}, set()
            spec = AppSchedule(**state["schedules"][id])
            if spec.every is not None:
                if spec.every < self.min_interval:
                    return None, {}, set()
                if spec.every < 60 and self.max_fast_intervals is not None:
                    # A stricter registry can open an existing deployment
                    # before its first discovery under the new policy.
                    fast = [
                        name
                        for name, row in state["schedules"].items()
                        if row.get("every") is not None and row["every"] < 60
                    ]
                    if id not in fast[: self.max_fast_intervals]:
                        return None, {}, set()
            nominal = spec.previous_at(now)
            if nominal != due or (
                now <= due + spec.late and due + _DAY < state.get("pruned", -math.inf)
            ):
                return None, {}, set()
            fire = hashlib.sha256(
                compact_json([view.deployment, id, nominal])
            ).hexdigest()
            running = state.setdefault("running", {})
            if id in running and running[id]["due"] == due:
                return None, {}, set()
            expired = now > due + spec.late
            if not allow_start and not expired and id not in running:
                return None, {}, set()
            coalesced = 0
            if spec.every is not None:
                # Advance atomically with the decision, never on a capacity
                # deferral. Keep exact claims as well across cadence edits.
                previous = state["through"].get(id, spec.cutoff)
                coalesced = max(0, round((due - previous) / spec.every) - 1)
                if state.get("resumed") is not None:
                    coalesced = min(
                        coalesced, int((due - state["resumed"]) // spec.every)
                    )
                state["through"][id] = due
            if expired or id in running:
                outcome = "missed" if expired else "overlap"
                self._record(
                    state,
                    AppScheduleRecord(
                        state["version"],
                        id,
                        due,
                        fire,
                        outcome,
                        None,
                        now,
                        None,
                        coalesced,
                    ),
                )
                return None, {}, set()
            run = AppScheduleRun(
                view.deployment,
                state["version"],
                id,
                nominal,
                fire,
                spec.route,
                spec.body,
                now,
                coalesced,
                spec.every,
                waited,
            )
            running[id] = vars(run).copy()
            return run, {}, set()

        return self._doc(view.deployment).change(change)

    def finish(
        self,
        run: AppScheduleRun,
        outcome: Literal["ok", "failed", "cancelled", "unknown"],
        *,
        now: float,
        error: str | None = None,
        duration: float | None = None,
    ) -> bool:
        """Settle a running occurrence once, even after disable or rollback."""
        if duration is not None and (not math.isfinite(duration) or duration < 0):
            raise ValueError("expected finite nonnegative duration")
        if outcome not in ("ok", "failed", "cancelled", "unknown") or not math.isfinite(
            now
        ):
            raise ValueError("invalid outcome or timestamp")

        def change(state, read):
            running = state.get("running", {})
            if run.id not in running or running[run.id]["fire"] != run.fire:
                return False, {}, set()
            active = AppScheduleRun(**running.pop(run.id))
            self._record(
                state,
                AppScheduleRecord(
                    active.version,
                    active.id,
                    active.due,
                    active.fire,
                    outcome,
                    active.started,
                    now,
                    error,
                    active.coalesced,
                ),
                run=active,
                duration=duration,
            )
            return True, {}, set()

        return self._doc(run.deployment).change(change)
