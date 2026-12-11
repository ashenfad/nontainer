"""``ws-ps``: the calls a session's tools run, from its own terminal.

One verb with subcommands, over the session's
:class:`~nontainer.calltable.CallTable`::

    ws-ps [-a | -n N]          list the calls: the last 20, -n N, or -a all kept
    ws-ps kill ID...           stop running calls
    ws-ps out ID               the result the agent read for a call

The table is the one the session's toolset records into. A call the
toolset runs on a fork (``Toolset(calls="fork")``) reaches the table
of the session it runs for, so ``ws-ps`` reads the same calls from
either. It needs no workspace lock.
"""

from __future__ import annotations

import time
from typing import Any

from .calltable import Call, CallTable
from .wsverb import FerrySpec, tag

USAGE = 2

_HELP = """\
usage: ws-ps [-a | -n N]            list this session's calls (the last 20)
       ws-ps kill ID...             stop running calls
       ws-ps out ID                 the result read for a call

Calls are the terminal, run_python and test_app calls this session's
tools ran, and the runs of its delegates (sessions): t1, t2 and on. A
killed call that runs on a fork of the session lands nothing, so
nothing it wrote reaches the workspace. A killed delegate's run stops,
and a note says so. A call that runs in another process and has not
renewed its lease shows how long it has gone without a beat."""

#: How many calls a bare ``ws-ps`` lists.
DEFAULT_LIMIT = 20

#: The ferry spec: no argument is a path.
FERRY = FerrySpec(verb="ws-ps", map_bare_paths=False, stderr_prefix=True)


class _Usage(Exception):
    pass


def make_wsps_command(ws: Any) -> Any:
    """Build the ``ws-ps`` command closure over a workspace. It reads the
    workspace's call table when it runs, so a table set after the verb
    was registered is the one it reads."""

    def wsps(ctx: Any) -> Any:
        from termish import CommandResult

        args = list(ctx.args)
        if args and args[0] in ("-h", "--help", "help"):
            ctx.stdout.write(_HELP + "\n")
            return None
        table: CallTable | None = getattr(ws, "_call_table", None)
        if table is None:
            return CommandResult(
                exit_code=1,
                stderr="no calls are recorded for this session\n",
            )
        me = getattr(ws, "_call_id", None)

        def fire_table():
            store = getattr(ws, "store", None)
            if store is None or not store.supports_schedules:
                return table
            return store.calls(getattr(ws, "_schedule_home", ws.session))

        def table_for(call_id):
            # Ordinary call ids are t<number>. An occurrence id includes its due time.
            return fire_table() if "." in call_id else table

        try:
            if not args or args[0].startswith("-") or args[0] == "list":
                out, code = _list(
                    table, args[1:] if args[:1] == ["list"] else args, fire_table
                )
            elif args[0] == "kill":
                out, code = _kill(table_for, args[1:], me)
            elif args[0] == "out":
                out, code = _out(
                    table_for(args[1]) if len(args) == 2 else table, args[1:]
                )
            else:
                raise _Usage(f"unknown subcommand {args[0]!r}")
        except _Usage as e:
            return CommandResult(
                exit_code=USAGE, stderr=f"{e}\n{_HELP.splitlines()[0]}\n"
            )
        except KeyError as e:
            return CommandResult(exit_code=1, stderr=f"{e.args[0]}\n")
        ctx.stdout.write(out)
        return CommandResult(exit_code=code) if code else None

    return wsps


def register_wsps(ws: Any) -> None:
    """Register the ``ws-ps`` terminal verb on a workspace.

    A second call is a no-op, and so is a call where the executor
    neither runs injected commands nor ferries ws-* verbs into a guest.
    Framework-owned: a fork rebuilds it bound to itself."""
    rt = ws.runtime
    if not rt.supports_commands and not rt.supports_ws_verbs:
        return
    if "ws-ps" in rt.commands:
        return
    rt.register_command(
        "ws-ps", tag(make_wsps_command(ws), FERRY), rebind=register_wsps
    )


def _list(table: CallTable, args: list[str], fire_table=None) -> tuple[str, int]:
    limit: int | None = DEFAULT_LIMIT
    while args:
        flag = args.pop(0)
        if flag in ("-a", "--all"):
            limit = None
        elif flag == "-n":
            if not args:
                raise _Usage("-n needs a number")
            try:
                limit = int(args.pop(0))
            except ValueError:
                raise _Usage("-n needs a number") from None
            if limit < 0:
                raise _Usage("-n needs a number that is not negative")
        else:
            raise _Usage(f"unknown option {flag!r}")
    # A quiet row was cut along with the turn that made it: as far as
    # the agent knows, that call never happened.
    calls = [call for call in table.calls() if not call.quiet and call.fire is None]
    if limit is None:
        durable = fire_table() if fire_table is not None else table
        calls.extend(
            call for call in durable.calls() if call.fire is not None and not call.quiet
        )
        calls.sort(key=lambda call: call.started)
    shown = calls if limit is None else calls[-limit:] if limit else []
    if not shown:
        return "no calls\n", 0
    now = time.time()
    rows = [("ID", "STATE", "TIME", "TOOL", "COMMAND")]
    for call in shown:
        state = _state(call)
        if table.lapsed(call, now):
            # A read changes nothing: the next reconcile marks it lost.
            state += f", no beat for {_seconds(now - call.beat)}"
        rows.append((call.id, state, _elapsed(call, now), call.tool, call.summary))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    lines = [
        "  ".join(r[i].ljust(widths[i]) for i in range(4)) + "  " + r[4] for r in rows
    ]
    hidden = len(calls) - len(shown)
    if hidden:
        lines.append(f"({hidden} earlier; ws-ps -a lists them)")
    return "\n".join(lines) + "\n", 0


def _kill(table_for, args: list[str], me: str | None) -> tuple[str, int]:
    if not args:
        raise _Usage("kill needs a call id")
    lines, code = [], 0
    for call_id in args:
        if call_id == me:
            lines.append(f"{call_id}: that is this call, which runs ws-ps")
            code = 1
            continue
        table = table_for(call_id)
        try:
            call = table.get(call_id)
        except KeyError as e:
            lines.append(str(e.args[0]))
            code = 1
            continue
        if not call.running:
            lines.append(f"{call_id}: already ended ({call.state})")
            code = 1
        elif table.kill(call_id):
            if call.child is not None:
                said = (
                    f"{call_id}: stopping {call.child}'s run; its answer will be "
                    "discarded, and its branch is left as it is"
                )
            else:
                said = f"{call_id}: stopping; what it changed will not be applied"
            lines.append(said)
        else:
            now = table.get(call_id)
            lines.append(
                # the kill reconciled first, and found its process gone
                f"{call_id}: already ended ({now.state})"
                if not now.running
                else f"{call_id}: too late, it has begun to land"
            )
            code = 1
    return "\n".join(lines) + "\n", code


def _out(table: CallTable, args: list[str]) -> tuple[str, int]:
    if len(args) != 1:
        raise _Usage("out takes one call id")
    call = table.get(args[0])
    if call.running:
        return f"{call.id}: still running; its result is kept once it ends\n", 1
    text = table.output(call.id)
    if text is None:
        return f"{call.id}: no result was kept ({call.state})\n", 1
    if call.child is not None:
        from .answers import render_answer
        from .calltable import decode_answer

        text = render_answer(decode_answer(text))
    return text if text.endswith("\n") else text + "\n", 0


def _state(call: Call) -> str:
    if call.running and call.landing:
        return "landing"
    if call.running and call.kill_requested:
        return "stopping"
    if call.state == "done" and call.error:
        return "error"
    return call.state


def _elapsed(call: Call, now: float) -> str:
    end = call.finished if call.finished is not None else now
    return _seconds(max(0.0, end - call.started))


def _seconds(s: float) -> str:
    if s < 10:
        return f"{s:.1f}s"
    if s < 60:
        return f"{s:.0f}s"
    m, sec = divmod(int(s), 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"
