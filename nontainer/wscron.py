"""Terminal verbs over the working tree's schedule files."""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass
from math import ceil
from time import time
from typing import TYPE_CHECKING, Any

from .errors import CommitNotFoundError, NotSupportedError, WorkspaceError
from .schedule_specs import (
    ScheduleError,
    ScheduleSpec,
    every_expression,
    format_duration,
    format_time,
    get_zone,
    parse_duration,
    parse_schedule,
    parse_time,
    read_schedules,
    rewrite_options,
    schedule_path,
    validate_cron,
)
from .schedule_tests import ScheduleTests
from .wsverb import FerrySpec, tag

if TYPE_CHECKING:
    from .schedule_registry import ScheduleRegistry
    from .workspace import Workspace

_CRON_HELP = """\
usage: ws-cron add [options] 'WHEN' 'COMMAND'
       ws-cron add [options] --every 5m 'COMMAND'
       ws-cron ls
       ws-cron next NAME [-n N]
       ws-cron log NAME [-n N] [--failed]
{run_usage}       ws-cron pause NAME | resume NAME | rm NAME

Each schedule is one file in cron/. WHEN is five cron fields or a macro
like @hourly or @daily. Use --every 7m for elapsed intervals from creation
(minimum {minimum}, stored as @every 7m). Quote WHEN and the command separately, using
single quotes so variables like $CRON_DUE expand at fire time.
Options: --name NAME --tz ZONE --notify fail|none --overlap skip
         --timeout DURATION --writes --until TIME
The same recurring failure sends one automatic note per 24h until a
success or definition change. Use ws-cron log NAME --failed for repeats.
Use --until +2h or --until 2026-12-24T17:00 to stop automatic starts
at that time, including catch-up. Running commands can finish.
Schedules can write files by default. Those less than an hour apart
are read-only unless you pass --writes.
ws-cron ls lists all schedules. ws-at -l lists only one-shots.
ws-cron next previews calendar times without running the command (default
3, range 1 to 100), even for paused, held or copied schedules.
The next successful ws-cron add or ws-at removes settled one-shot files.
To leave a reminder, use ws-at +20m 'ws-wake "check CI"'.
{run_help}"""
_RUN_HELP = """\
Use ws-cron run NAME to test with the fire's environment and pipefail.
The test uses a disposable workspace and discards its ws-wake notes.
"""
_AT_HELP = """\
usage: ws-at [options] TIME 'COMMAND'
       ws-at -l
       ws-at -r NAME

Use a time like 2026-12-11T09:00 or a relative delay like +20m.
Options: --name NAME --tz ZONE --notify fail|none --overlap skip
         --timeout DURATION --writes --late DURATION
One-shots can write files by default. They accept a missed fire for one
hour by default, up to one day. ws-at -l lists only one-shots, while
ws-cron ls lists all schedules. Use ws-cron next NAME to preview a time.
The next successful ws-at or ws-cron add removes settled one-shot files.
"""
_COMMON_OPTIONS = {"name", "tz", "notify", "overlap", "timeout"}
_DEFAULT_LOG_LIMIT = 20


class _Usage(ValueError):
    pass


@dataclass(frozen=True, eq=False)
class _ScheduleVerbs:
    """Rebind the same host policy on forks, including fork-per-call tools."""

    tests: ScheduleTests

    def __call__(self, ws: Workspace) -> None:
        runtime = ws.runtime
        if not runtime.supports_commands and not runtime.supports_ws_verbs:
            return
        enabled = self.tests is not False
        cron_help = _CRON_HELP.format(
            minimum=format_duration(ws.store.schedule_min_interval if ws.store else 60),
            run_usage="       ws-cron run NAME\n" if enabled else "",
            run_help=_RUN_HELP if enabled else "",
        )
        for verb, help_text in (("ws-cron", cron_help), ("ws-at", _AT_HELP)):
            if verb not in runtime.commands:
                ferry = FerrySpec(verb=verb, map_bare_paths=False, stderr_prefix=True)
                runtime.register_command(
                    verb,
                    tag(_make_command(ws, verb, help_text, self.tests), ferry),
                    rebind=self,
                )


def register_wscron(ws: Workspace, *, schedule_tests: ScheduleTests = True) -> None:
    """Install missing schedule verbs, retaining any existing host policy."""
    if not isinstance(schedule_tests, bool) and not callable(schedule_tests):
        raise ValueError("schedule_tests must be a boolean or a callback")
    _ScheduleVerbs(schedule_tests)(ws)


def unregister_wscron(ws: Workspace) -> None:
    """Remove our commands and fork factories, preserving other owners' verbs."""
    runtime = ws.runtime
    for name in ("ws-at", "ws-cron"):
        if isinstance(runtime.framework_commands.get(name), _ScheduleVerbs):
            del runtime.framework_commands[name]
            runtime.commands.pop(name, None)


def _make_command(
    ws: Workspace, verb: str, help_text: str, tests: ScheduleTests
) -> Any:
    def command(ctx: Any) -> Any:
        from termish import CommandResult

        args = list(ctx.args)
        if not args or args[0] in {"-h", "--help", "help"}:
            ctx.stdout.write(help_text)
            return None
        try:
            store = ws.store
            if store is None or store.backend != "kvgit":
                raise NotSupportedError("schedules require the versioned kvgit backend")
            registry = getattr(ws, "_schedule_registry", None)
            if registry is None:
                from .schedule_registry import ScheduleRegistry

                registry = ScheduleRegistry(store)
            home = getattr(ws, "_schedule_home", None) or ws.session
            return _ScheduleCommand(
                ws, home, registry, time(), tests, store.schedule_min_interval
            ).execute(verb, args, ctx)
        except _Usage as e:
            return CommandResult(
                exit_code=2, stderr=f"{e}\n{help_text.splitlines()[0]}"
            )
        except (ValueError, WorkspaceError, OSError) as e:
            return CommandResult(exit_code=1, stderr=str(e))

    command.__doc__ = help_text
    return command


@dataclass
class _ScheduleCommand:
    ws: Workspace
    home: str
    registry: ScheduleRegistry
    now: float
    tests: ScheduleTests
    min_interval: int

    def execute(self, verb: str, args: list[str], ctx: Any) -> Any:
        from termish import CommandResult

        sub, *args = args
        if verb == "ws-at":
            if sub == "-l":
                _no_args(sub, args)
                ctx.stdout.write(self._listing(one_shots=True))
            elif sub == "-r":
                self._allow_edit()
                name = _one_name(sub, args)
                if self._spec(name).at is None:
                    raise ValueError(
                        f"{name!r} is a recurring schedule; use ws-cron rm"
                    )
                ctx.stdout.write(self._remove(name))
            else:
                self._allow_edit()
                ctx.stdout.write(self._add([sub, *args], one_shot=True))
            return None

        if sub in ("ls", "list"):
            _no_args(sub, args)
            ctx.stdout.write(self._listing())
        elif sub == "next":
            ctx.stdout.write(self._next(args))
        elif sub == "log":
            ctx.stdout.write(self._log(args))
        elif sub == "run":
            from .schedule_fires import run_schedule_test

            self._allow_edit()
            if self.tests is False:
                raise WorkspaceError("ws-cron run is disabled by the host")
            spec = self._spec(_one_name(sub, args))
            if self.tests is True:
                result = run_schedule_test(self.ws, spec)
            else:
                from .schedule_tests import _dispatch

                result = _dispatch(self.ws, spec, self.tests)
            ctx.stdout.write(result.stdout)
            return CommandResult(exit_code=result.exit_code, stderr=result.stderr)
        elif sub in {"add", "rm", "pause", "resume"}:
            self._allow_edit()
            if sub == "add":
                ctx.stdout.write(self._add(args, one_shot=False))
            else:
                name = _one_name(sub, args)
                ctx.stdout.write(
                    self._remove(name) if sub == "rm" else self._pause(name, sub)
                )
        elif sub in {"set", "kill"}:
            raise _Usage(f"{sub} is not supported yet")
        else:
            raise _Usage(f"unknown subcommand {sub!r}")
        return None

    def _allow_edit(self) -> None:
        if getattr(self.ws, "_schedule_fire", None) or getattr(
            self.ws, "_schedule_test", False
        ):
            raise WorkspaceError(
                "schedule edits and ws-cron run are disabled inside a schedule run"
            )
        from .schedule_registry import ScheduleRegistry

        if getattr(self.ws, "_schedule_delegate", False) or ScheduleRegistry(
            self.ws.store
        ).is_delegate(self.home):
            raise WorkspaceError(
                "schedule edits and ws-cron run are disabled for delegates"
            )

    def _parse(self, name: str, contents: str | bytes) -> ScheduleSpec:
        return parse_schedule(name, contents, self.home, min_interval=self.min_interval)

    def _working(self) -> tuple[dict[str, ScheduleSpec], dict[str, ScheduleError]]:
        return read_schedules(
            self.ws._fs,
            self.ws.root,
            self.home,
            min_interval=self.min_interval,
        )

    def _absolute(self, path: str) -> str:
        return posixpath.join(self.ws.root, path)

    def _spec(self, name: str) -> ScheduleSpec:
        path = schedule_path(name)
        try:
            contents = self.ws.files.read(self._absolute(path))
        except FileNotFoundError:
            raise ValueError(f"no schedule {name!r}") from None
        try:
            return self._parse(name, contents)
        except ValueError as e:
            raise ValueError(f"{path}: {e}") from None

    def _hold(self, spec: ScheduleSpec) -> str | None:
        hold = self.registry.hold(self.home, spec.name, spec.revision)
        if hold is not None:
            return hold.reason
        if self.registry.paused(self.home):
            return "schedules are paused for this session"
        return None

    def _settled(self, spec: ScheduleSpec) -> bool:
        from .schedule_fires import one_shot_settled

        return (
            spec.at is not None
            and spec.home == self.home
            and one_shot_settled(self.ws.store, self.home, spec, now=self.now)
        )

    def _add(self, args: list[str], *, one_shot: bool) -> str:
        options, words = _parse_add(args, one_shot=one_shot)
        every = options.pop("every", None)
        if len(words) != (1 if every is not None else 2):
            hint = (
                "ws-at +20m 'COMMAND'"
                if one_shot
                else (
                    "ws-cron add --every 5m 'COMMAND'"
                    if every is not None
                    else "ws-cron add '*/5 * * * *' 'COMMAND'"
                )
            )
            raise _Usage(f"quote the command and put schedule options first: {hint}")
        command = words[-1].strip()
        if not command or len(command.splitlines()) != 1 or command.startswith("#"):
            raise _Usage("give one nonempty command line in quotes")
        zone = get_zone(
            options.get("tz", getattr(self.ws, "_schedule_timezone", None) or "UTC")
        )
        options["tz"] = zone.key

        def future(moment: str, option: str) -> float:
            if moment.startswith("+"):
                delay = parse_duration(moment[1:])
                if delay == 0:
                    raise ValueError(f"a relative {option} delay must be positive")
                try:
                    return ceil(self.now + delay)
                except OverflowError:
                    raise ValueError(f"{option} time out of range") from None
            at = parse_time(moment, zone)
            if at <= self.now:
                raise ValueError(f"{option} needs a time in the future")
            return at

        if one_shot:
            at = future(words[0], "ws-at")
            when = f"@at {format_time(at, zone)}"
            suggested = "at-" + re.sub(r"[^0-9]", "", format_time(at, zone)[:19])
        else:
            when = " ".join(words[0].split()) if every is None else f"@every {every}"
            if when.startswith("@at"):
                raise ValueError("use ws-at for a one-shot")
            if when.startswith("@every "):
                when = every_expression(when[7:], min_interval=self.min_interval)
            else:
                validate_cron(when)
            if "until" in options:
                end = future(options["until"], "--until")
                try:
                    options["until"] = format_time(end)
                except (OverflowError, OSError):
                    raise ValueError("--until time out of range") from None
            suggested = _script_name(command)

        existing, _ = self._working()
        settled = {name: spec for name, spec in existing.items() if self._settled(spec)}
        chosen = options.pop("name", None)
        name = chosen if chosen is not None else suggested

        def available(candidate: str) -> bool:
            return candidate in settled or not self.ws.files.exists(
                self._absolute(schedule_path(candidate))
            )

        if chosen is None:
            suffix = 2
            while not available(name):
                name = f"{suggested}-{suffix}"
                suffix += 1
        elif not available(name):
            raise ValueError(f"schedule {name!r} already exists")
        options = {
            "home": self.home,
            "since": format_time(self.now),
            **options,
        }
        options.setdefault("notify", "fail")
        options.setdefault("overlap", "skip")
        if one_shot:
            options.setdefault("late", "1h")
        line = f"{when}  {command}"
        contents = _contents(options, line)
        spec = self._parse(name, contents)
        if spec.until is not None and spec.next_nominal(self.now) is None:
            raise ValueError("no run falls before --until")
        options["timeout"] = format_duration(spec.timeout)
        contents = _contents(options, line)
        spec = self._parse(name, contents)
        hold = self._hold(spec)
        with self.ws._one_commit():
            self.ws.files.write(self._absolute(spec.path), contents)
            for old in settled.values():
                if old.name != name:
                    self.ws.files.remove(self._absolute(old.path))
        return self._describe(spec, hold)

    def _describe(self, spec: ScheduleSpec, hold: str | None) -> str:
        mode = "may write files" if spec.can_write else "read-only files"
        lines = [f"{spec.name} — {spec.path}", f"{spec.when} ({spec.tz}) — {mode}"]
        zone = get_zone(spec.tz)
        if spec.until is not None:
            lines.append(f"until {format_time(spec.until, zone)} (exclusive)")
        for due in _preview(spec, spec.next_nominal(self.now), 3):
            lines.append(
                f"  {format_time(due, zone)} (in {format_duration(ceil(due - self.now))})"
            )
        if hold:
            lines.append(f"held: {hold}")
        return "\n".join(lines) + "\n"

    def _remove(self, name: str) -> str:
        path = schedule_path(name)
        try:
            with self.ws._one_commit():
                self.ws.files.remove(self._absolute(path))
        except FileNotFoundError:
            raise ValueError(f"no schedule {name!r}") from None
        return f"removed {path}\n"

    def _pause(self, name: str, action: str) -> str:
        spec = self._spec(name)
        absolute = self._absolute(spec.path)
        if spec.expired(self.now):
            raise ValueError(f"{name} is done; edit until in {spec.path} to extend it")
        if action == "pause":
            if spec.paused:
                return f"{name} is already paused\n"
            changes = {"paused": "true"}
            label = "paused"
        else:
            hold = self._hold(spec)
            if hold:
                raise WorkspaceError(f"{name} is held: {hold}")
            if spec.state == "active":
                return f"{name} is already active\n"
            changes = {
                "paused": "false",
                "home": self.home,
                "since": format_time(self.now),
            }
            if spec.every is not None and spec.since is not None:
                # Keep the original grid, excluding paused or pre-adoption slots.
                changes["resumed"] = changes.pop("since")
            label = "adopted" if spec.home != self.home else "resumed"
        contents = rewrite_options(
            self.ws.files.read(absolute).decode("utf-8"), **changes
        )
        revised = self._parse(name, contents)
        with self.ws._one_commit():
            self.ws.files.write(absolute, contents)
        hold = self._hold(revised) if action == "resume" else None
        output = f"{label} {spec.path}\n"
        return output + (f"held: {hold}\n" if hold else "")

    def _states(
        self, specs: dict[str, ScheduleSpec], *, preview: bool = False
    ) -> dict[str, tuple[str, float | None]]:
        from .schedule_registry import (
            ScheduleRegistry,
            _effective_state,
            _running_names,
        )

        store = self.ws.store
        commit, committed, _ = store.schedules(self.home, root=self.ws.root)
        reconciled = self.registry.reconciled(self.home)
        if reconciled == commit:
            indexed = committed
        elif reconciled:
            try:
                _, indexed, _ = store.schedules(
                    self.home, root=self.ws.root, commit=reconciled
                )
            except CommitNotFoundError:
                indexed = {}
        else:
            indexed = {}
        calls = store.calls(self.home).records.rows()
        running = _running_names(calls)
        delegate = ScheduleRegistry(store).is_delegate(self.home)
        paused = self.registry.paused(self.home)
        states = {}
        for name, spec in specs.items():
            hold = self.registry.hold(self.home, name, spec.revision)
            state, due = _effective_state(
                spec,
                calls,
                self.now,
                delegate=delegate,
                paused=paused,
                held=hold is not None,
                running=running,
            )
            if preview and state in {"paused", "held", "not enabled here"}:
                due = spec.next_nominal(self.now)
            label: str = state
            if state in {"paused", "held"} and (hold or paused):
                reason = (
                    hold.reason if hold else "schedules are paused for this session"
                )
                label = f"paused (held: {reason})" if spec.paused else f"held: {reason}"
            elif state in {"active", "running"}:
                if name not in committed or committed[name].revision != spec.revision:
                    label = (
                        "takes effect when this call ends"
                        if self.ws.autocommit
                        else "pending commit"
                    )
                elif name not in indexed or indexed[name].revision != spec.revision:
                    label = "syncing"
            states[name] = label, due
        return states

    def _next(self, args: list[str]) -> str:
        if not args:
            raise _Usage("next takes a schedule name")
        name, *options = args
        limit = 3
        if options:
            if len(options) != 2 or options[0] != "-n":
                raise _Usage("expected ws-cron next NAME [-n N]")
            digits = options[1].lstrip("0")
            if not re.fullmatch(r"[0-9]{1,3}", digits) or int(digits) > 100:
                raise _Usage("-n needs a number from 1 to 100")
            limit = int(digits)
        spec = self._spec(name)
        state, first = self._states({name: spec}, preview=True)[name]
        zone = get_zone(spec.tz)
        times = []
        if first is not None and first > self.now:
            times = [format_time(due, zone) for due in _preview(spec, first, limit)]
        return f"{name}  {spec.tz}  {state}\n" + ("\n".join(times) or "-") + "\n"

    def _listing(self, *, one_shots: bool = False) -> str:
        specs, errors = self._working()
        if one_shots:
            specs = {name: spec for name, spec in specs.items() if spec.at is not None}
            errors = {}
        states = self._states(specs) if specs else {}
        rows = []
        for name in sorted(specs.keys() | errors.keys()):
            if name in errors:
                error = errors[name]
                rows.append(f"{name}  invalid: {error.message}")
                continue
            spec = specs[name]
            state, due = states[name]
            next_due = (
                format_time(due, get_zone(spec.tz))
                if due is not None and due >= self.now
                else "-"
            )
            status = self.registry.status(self.home, name)
            last = status.get("last")
            recent = (
                f"{format_time(last.due, get_zone(spec.tz))} {last.state} {last.duration:.1f}s"
                if last is not None
                else "-"
            )
            today = (
                ", ".join(
                    f"{count} {result}"
                    for result, count in status.get("counts", {}).items()
                )
                or "-"
            )
            summary = f"  [{last.summary}]" if last is not None and last.summary else ""
            when = spec.when
            if spec.until is not None:
                when += f" until {format_time(spec.until, get_zone(spec.tz))}"
            rows.append(
                f"{name}  {when}  {state}  {next_due}  {recent}  {today}  {spec.command}{summary}"
            )
        if not rows:
            return "no one-shot schedules\n" if one_shots else "no schedules\n"
        return (
            "NAME  WHEN  STATE  NEXT  LAST  TODAY(UTC)  COMMAND\n"
            + "\n".join(rows)
            + "\n"
        )

    def _log(self, args: list[str]) -> str:
        if not args:
            raise _Usage("log takes a schedule name")
        name, *options = args
        schedule_path(name)
        limit, failed = _DEFAULT_LOG_LIMIT, False
        while options:
            flag = options.pop(0)
            if flag == "--failed":
                failed = True
            elif flag == "-n" and options and re.fullmatch(r"[0-9]+", options[0]):
                limit = int(options.pop(0))
            elif flag == "-n":
                raise _Usage("-n needs a nonnegative number")
            else:
                raise _Usage(f"unknown log option {flag!r}")
        records = self.registry.fires(self.home, name, None if failed else limit)
        if failed:
            records = [
                item for item in records if item.state in {"failed", "lost", "killed"}
            ][:limit]
        if not records:
            return f"no fires for {name}\n"
        try:
            zone = get_zone(self._spec(name).tz)
        except (ValueError, OSError):
            # Retained history can outlive the file or a valid definition.
            zone = None
        delegates = {}
        for call in self.ws.store.calls(self.home).calls():
            if call.child and call.run:
                delegates.setdefault(call.run, []).append(call)
        lines = ["DUE  STATE  EXIT  DURATION  COMMIT  BASE"]
        for record in records:
            code = "-" if record.exit is None else record.exit
            lines.append(
                f"{format_time(record.due, zone)}  {record.state}  {code}  "
                f"{record.duration:.1f}s  {record.commit or '-'}  {record.base or '-'}"
            )
            for call in delegates.get(record.id, ()):
                lines.append(f"  delegate {call.child}  {call.answered or call.state}")
            tail = record.output_tail or record.error or ""
            lines.extend(f"  {line}" for line in tail.rstrip().splitlines())
        return "\n".join(lines) + "\n"


def _preview(spec: ScheduleSpec, first: float | None, limit: int) -> Iterator[float]:
    if first is None:
        return
    yield first
    due = first
    for _ in range(limit - 1):
        due = spec.next_nominal(due)
        if due is None:
            break
        yield due


def _parse_add(args: list[str], *, one_shot: bool) -> tuple[dict[str, str], list[str]]:
    options: dict[str, str] = {}
    valued = _COMMON_OPTIONS | ({"late"} if one_shot else {"every", "until"})
    while args and args[0].startswith("--"):
        flag, *args = args
        key, equals, value = flag[2:].partition("=")
        if flag == "--":
            break
        if key in options:
            raise _Usage(f"duplicate option --{key}")
        if key == "writes" and not equals:
            options[key] = "true"
        elif key in valued:
            if not equals:
                if not args or args[0].startswith("--"):
                    raise _Usage(f"{flag} needs a value")
                value, *args = args
            if not value or any(character.isspace() for character in value):
                raise _Usage(f"--{key} needs a single value")
            options[key] = value
        elif key == "jitter":
            raise _Usage("--jitter is not supported yet")
        else:
            raise _Usage(f"unknown option {flag!r}")
    return options, args


def _no_args(verb: str, args: list[str]) -> None:
    if args:
        raise _Usage(f"{verb} takes no arguments")


def _one_name(verb: str, args: list[str]) -> str:
    if len(args) != 1:
        raise _Usage(f"{verb} takes one schedule name")
    schedule_path(args[0])
    return args[0]


def _contents(options: dict[str, str], line: str) -> str:
    return (
        "# "
        + " ".join(f"{key}={value}" for key, value in options.items())
        + f"\n{line}\n"
    )


def _script_name(command: str) -> str:
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    executable = posixpath.basename(words[0]) if words else "schedule"
    script = (
        words[1]
        if len(words) > 1
        and executable in {"python", "python3", "bash", "sh", "run-ts"}
        and not words[1].startswith("-")
        else executable
    )
    return (
        re.sub(
            r"[^A-Za-z0-9_.-]+", "-", posixpath.splitext(posixpath.basename(script))[0]
        ).lstrip(".")
        or "schedule"
    )
