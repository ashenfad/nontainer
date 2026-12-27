"""The peer corpus: what ``ws-sessions directory`` and ``send`` print, and
what a note does to the session it is left for.

Each :class:`Script` opens its sessions on a fresh memory store, grants
the first one a directory (``peers``) and recipients (``send_to``), whose
notes may start a turn when ``wake`` says what the host answers, and runs its
steps. Recording it (:func:`record`) keeps every terminal call's
stdout, stderr and exit code, so a port replays the steps and compares.
How a tool lays those out for its model is each port's own.

**Ids.** Commits are named by first appearance in the output: ``<c1*>``
for a whole one, as in the ``ws-git`` corpus. A directory's ``activity``
token is opaque and each port makes its own, so those are named too:
``<a1>``, the same name for the same token.

**Steps:**

- :class:`Run` — a terminal call in the first session, through its tools.
- :class:`Converse` — a run stored in a session's conversation.
- :class:`Write` — a file written and committed in a session.
- :class:`Inbox` — the notes pending in a session, and whether they would
  start a turn there (``wakes``).
- :class:`Prompted` — a turn the person starts in a session, with the
  notes it opens with (``null`` for none).
- :class:`Begin`, :class:`ToolResult` and :class:`End` — the same turn in
  parts, so that other steps can run during it. A tool result keeps the
  notes that come with it (``null`` for none).

The commands belong to a toolset, so this lives with the adapters rather
than in ``nontainer.conformance``, which is core. ``python -m
nontainer.adapters.corpus_peers`` writes the recorded scripts to
``nontainer/conformance/sessions/peers.json``, and
``tests/test_corpus_drift.py`` fails when they drift from what this records.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Union

from ..conformance.wsgit import _Names
from ..traces import TraceRun
from .wssessions import PeerWake

__all__ = [
    "Begin",
    "Converse",
    "End",
    "FILE",
    "Inbox",
    "Peer",
    "Prompted",
    "Run",
    "SCRIPTS",
    "Script",
    "ToolResult",
    "Write",
    "export",
    "record",
]

#: Where the recorded scripts are kept, beside the other shared cases.
FILE = Path(__file__).parents[1] / "conformance" / "sessions" / "peers.json"


@dataclass(frozen=True)
class Peer:
    session: str
    title: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class Run:
    command: str


@dataclass(frozen=True)
class Converse:
    session: str
    run: str


@dataclass(frozen=True)
class Write:
    session: str
    path: str
    text: str


@dataclass(frozen=True)
class Inbox:
    session: str


@dataclass(frozen=True)
class Prompted:
    session: str


@dataclass(frozen=True)
class Begin:
    session: str


@dataclass(frozen=True)
class ToolResult:
    session: str


@dataclass(frozen=True)
class End:
    session: str


Step = Union[Run, Converse, Write, Inbox, Prompted, Begin, ToolResult, End]


@dataclass(frozen=True)
class Script:
    name: str
    summary: str
    sessions: tuple[str, ...]
    peers: tuple[Peer, ...] | None = None
    send_to: tuple[str, ...] | None = None
    wake: PeerWake | None = None
    steps: tuple[Step, ...] = ()


_ACTIVITY = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def record(script: Script) -> dict[str, Any]:
    """Run ``script`` on a fresh memory store; its steps with what each
    one showed, ids named."""
    from ..store import Store
    from ..traces import NeutralTraces
    from ..wake import Idle, Wake
    from .tools import Toolset
    from .wssessions import SessionPeer

    store = Store(memory=True, traces={"neutral": NeutralTraces()})
    names = _Names()
    tokens: list[str] = []
    opened: dict[str, Any] = {}

    def hide(text: str) -> str:
        def token(m: re.Match[str]) -> str:
            if m.group(0) not in tokens:
                tokens.append(m.group(0))
            return f"<a{tokens.index(m.group(0)) + 1}>"

        return _ACTIVITY.sub(token, names.hide(text))

    def write(session: str, path: str, text: str) -> None:
        opened[session].files.write(path, text)
        opened[session].commit()

    steps: list[dict[str, Any]] = []
    turns: dict[str, tuple[Any, Any]] = {}
    try:
        for name in script.sessions:
            opened[name] = store.open(name)
            # A file of its own, so no two sessions share a head.
            write(name, "name.txt", name)
        peers = script.peers
        tools = Toolset(
            opened[script.sessions[0]],
            session_directory=None
            if peers is None
            else lambda: [
                SessionPeer(p.session, p.title, p.description) for p in peers
            ],
            send_to=script.send_to,
            wake_peer=None if script.wake is None else lambda _: script.wake,
        )
        # The grant lasts only while the tool runs its terminal, so the
        # result is read from the workspace call the tool makes.
        home = opened[script.sessions[0]]
        terminal = home.terminal
        results: list[Any] = []

        def recorded(*args: Any, **kwargs: Any) -> Any:
            results.append(terminal(*args, **kwargs))
            return results[-1]

        home.terminal = recorded
        for step in script.steps:
            if isinstance(step, Run):
                names.learn(store)
                tools.terminal(step.command)
                result = results.pop()
                steps.append(
                    {
                        "kind": "run",
                        "command": step.command,
                        "stdout": hide(result.stdout),
                        "stderr": hide(result.stderr),
                        "exit_code": result.exit_code,
                    }
                )
            elif isinstance(step, Converse):
                run = TraceRun(id=step.run, status="completed")
                turn = opened[step.session].turns.begin(step.run, harness="neutral")
                turn.end("completed", body=run.to_dict())
                steps.append(
                    {"kind": "converse", "session": step.session, "run": step.run}
                )
            elif isinstance(step, Write):
                write(step.session, step.path, step.text)
                steps.append(
                    {
                        "kind": "write",
                        "session": step.session,
                        "path": step.path,
                        "text": step.text,
                    }
                )
            elif isinstance(step, Inbox):
                inbox = store.inbox(step.session)
                steps.append(
                    {
                        "kind": "inbox",
                        "session": step.session,
                        "notes": [
                            {
                                "kind": note.kind,
                                "label": note.label,
                                "text": note.text,
                                "passive": note.passive,
                            }
                            for note in inbox.pending()
                        ],
                        "wakes": Wake().next(inbox) != Idle(),
                    }
                )
            elif isinstance(step, Prompted):
                ws = opened[step.session]
                with ws.turn(inbox=ws.inbox()) as turn:
                    text = turn.opening(woken=False)
                steps.append(
                    {"kind": "prompted", "session": step.session, "text": text}
                )
            elif isinstance(step, Begin):
                ws = opened[step.session]
                running = ws.turn(inbox=ws.inbox())
                turn = running.__enter__()
                turns[step.session] = (running, turn)
                text = turn.opening(woken=False)
                steps.append({"kind": "begin", "session": step.session, "text": text})
            elif isinstance(step, ToolResult):
                text, _ = turns[step.session][1].deliver()
                steps.append(
                    {
                        "kind": "tool_result",
                        "session": step.session,
                        "text": text or None,
                    }
                )
            elif isinstance(step, End):
                turns.pop(step.session)[0].__exit__(None, None, None)
                steps.append({"kind": "end", "session": step.session})
            else:  # pragma: no cover - the types above are all there are
                raise TypeError(f"unknown step {step!r}")
    finally:
        for ws in opened.values():
            ws.close()
        store.close()
    return {
        "name": script.name,
        "summary": script.summary,
        "sessions": list(script.sessions),
        "peers": None
        if script.peers is None
        else [
            {"session": p.session, "title": p.title, "description": p.description}
            for p in script.peers
        ],
        "send_to": None if script.send_to is None else list(script.send_to),
        "wake": script.wake,
        "steps": steps,
    }


def export() -> str:
    """The text :data:`FILE` should hold: every script, recorded."""
    return (
        json.dumps(
            {"version": 1, "scripts": [record(s) for s in SCRIPTS]},
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )


_MANY = tuple(f"peer-{n:02}" for n in range(1, 33))

SCRIPTS: tuple[Script, ...] = (
    Script(
        "the-directory",
        "Lists what the host selected, in its order: the caller marked, a "
        "session that is gone left out, titles and descriptions quoted.",
        sessions=("home", "reports", "unlisted"),
        peers=(
            Peer("reports", 'Quarterly "été"', "line 1\nline 2"),
            Peer("gone", "Deleted"),
            Peer("home", "The app"),
        ),
        steps=(
            Run("ws-sessions directory"),
            Run("ws-sessions directory --jsonl"),
            Run("ws-sessions directory --json"),
            Run("ws-sessions directory | grep reports"),
            Run("ws-sessions directory --help"),
            Run("ws-sessions directory reports"),
            Run("ws-sessions directory --json --jsonl"),
            Run('ws-sessions send reports "not granted"'),
            Run("ws-sessions ask 'not granted'"),
        ),
    ),
    Script(
        "a-hidden-session",
        "A session whose name starts with a dot is marked hidden. A port "
        "whose session names can't start with one skips this.",
        sessions=("home", ".memory"),
        peers=(Peer(".memory", "Notes"),),
        steps=(
            Run("ws-sessions directory"),
            Run("ws-sessions directory --jsonl"),
        ),
    ),
    Script(
        "activity-changes-with-the-conversation",
        "activity is null before the first run, changes with a run and not "
        "with a file, and head changes with both.",
        sessions=("home", "reports"),
        peers=(Peer("reports"),),
        steps=(
            Run("ws-sessions directory --jsonl"),
            Converse("reports", "r1"),
            Run("ws-sessions directory --jsonl"),
            Write("reports", "notes.txt", "a file only"),
            Run("ws-sessions directory --jsonl"),
            Converse("reports", "r2"),
            Run("ws-sessions directory --jsonl"),
        ),
    ),
    Script(
        "a-long-directory",
        "The plain listing stops at 30 and says how many it left out, even "
        "when a filter reads it; the formats scripts read hold every one.",
        sessions=("home", *_MANY),
        peers=tuple(Peer(name) for name in _MANY),
        steps=(
            Run("ws-sessions directory"),
            Run("ws-sessions directory | grep -c peer-01@"),
            Run("ws-sessions directory --jsonl | grep -c session"),
        ),
    ),
    Script(
        "what-a-session-offers",
        "Each session's folders under shared/ with an ABOUT.md follow it, by "
        "name: summed up by the first line that is not a heading, quoted and "
        "cut at 240 characters. A folder with a blank one or none, and a copy "
        "kept elsewhere, offer nothing. The plain listing stops at 10.",
        sessions=("home", "calendar", "game", "kits"),
        peers=(Peer("calendar", "Calendar"), Peer("game"), Peer("kits"), Peer("home")),
        steps=(
            Write(
                "calendar", "shared/agenda/ABOUT.md", '# Agenda\n\nThe "été"\tplan.\n'
            ),
            Write(
                "calendar", "shared/agenda/notes/ABOUT.md", "Not a folder of shared."
            ),
            Write("calendar", "shared/Zones/ABOUT.md", "# Time zones\r\n"),
            Write("calendar", "shared/blank/ABOUT.md", " \n\n"),
            Write("calendar", "shared/bare/index.js", "export {}"),
            Write("calendar", "shared/.hidden/ABOUT.md", "A name no offer has."),
            Write("calendar", "shared/ABOUT.md", "No folder of its own."),
            Write("game", "app/lib/agenda/ABOUT.md", "A copy."),
            *(
                Write(
                    "kits",
                    f"shared/kit-{n:02}/ABOUT.md",
                    "é" * 300 if n == 1 else f"Kit {n}",
                )
                for n in range(1, 13)
            ),
            Run("ws-sessions directory"),
            Run("ws-sessions directory --jsonl"),
            Run("ws-sessions directory | grep agenda"),
        ),
    ),
    Script(
        "a-note-waits-for-an-idle-session",
        "Where the host lets no note wake a session, send leaves an event that "
        "starts no turn, and opens the next one the person starts. --no-wake "
        "asks for what happens anyway.",
        sessions=("home", "reports"),
        send_to=("reports",),
        steps=(
            Run('ws-sessions send reports "The totals skip March."'),
            Inbox("reports"),
            Run("printf 'line 1\\nline 2\\n' | ws-sessions send reports -"),
            Run("ws-sessions send --no-wake reports 'No rush.'"),
            Inbox("reports"),
            Prompted("reports"),
            Inbox("reports"),
            Prompted("reports"),
        ),
    ),
    Script(
        "a-note-reaches-a-running-turn",
        "A session at work reads a note with its next tool result, once. One "
        "that comes after the last tool result waits, and starts no turn.",
        sessions=("home", "reports"),
        send_to=("reports",),
        steps=(
            Begin("reports"),
            Run('ws-sessions send reports "The totals skip March."'),
            ToolResult("reports"),
            ToolResult("reports"),
            Run('ws-sessions send reports "April too."'),
            End("reports"),
            Inbox("reports"),
            Prompted("reports"),
        ),
    ),
    Script(
        "a-note-that-wakes",
        "Where the host allows it, a note for an idle session asks for a turn, "
        "and the sender is told that one is starting. With --no-wake it doesn't.",
        sessions=("home", "reports", "unlisted"),
        send_to=("reports",),
        wake="waking",
        steps=(
            Run("ws-sessions send --help"),
            Run('ws-sessions send --no-wake reports "For later."'),
            Run("echo 'This too.' | ws-sessions send reports - --no-wake"),
            Inbox("reports"),
            Run('ws-sessions send reports "The app is down."'),
            Run("echo 'And the page.' | ws-sessions send reports -"),
            Inbox("reports"),
            Run("ws-sessions send unlisted hello"),
            Run("ws-sessions send reports"),
            Run("ws-sessions send --wake reports hello"),
            Run("ws-sessions send --no-wake --no-wake reports hello"),
            Run("printf '' | ws-sessions send reports -"),
        ),
    ),
    Script(
        "a-note-that-wakes-a-running-session",
        "Where the host allows it, a turn already running reads the note with "
        "its next tool result. One it never reads asks for the next turn.",
        sessions=("home", "reports"),
        send_to=("reports",),
        wake="running",
        steps=(
            Begin("reports"),
            Run('ws-sessions send reports "The app is down."'),
            ToolResult("reports"),
            Run('ws-sessions send reports "The page too."'),
            End("reports"),
            Inbox("reports"),
        ),
    ),
    Script(
        "a-note-that-cannot-wake",
        "When the session can't start a turn by itself now, the note is still "
        "queued, the sender is told it waits, and it opens the turn the person "
        "starts.",
        sessions=("home", "reports"),
        send_to=("reports",),
        wake="waiting",
        steps=(
            Run('ws-sessions send reports "The app is down."'),
            Inbox("reports"),
            Prompted("reports"),
            Inbox("reports"),
        ),
    ),
    Script(
        "notes-that-are-not-sent",
        "A recipient that is not granted, is gone or is the caller is refused "
        "the same way; so is a note that is empty, too long or carries flags. "
        "Empty stdin sends nothing and is no error.",
        sessions=("home", "reports", "unlisted"),
        send_to=("home", "reports", "gone"),
        steps=(
            Run("ws-sessions send unlisted hello"),
            Run("ws-sessions send gone hello"),
            Run("ws-sessions send home hello"),
            Run("ws-sessions send nobody hello"),
            Run('ws-sessions send reports " "'),
            Run("printf '' | ws-sessions send reports -"),
            Run("ws-sessions send reports " + "é" * 2049),
            Run("ws-sessions send reports --wake hello"),
            Run("ws-sessions send reports"),
            Run("ws-sessions send --help"),
            Run("ws-sessions directory"),
            Inbox("reports"),
            Run("ws-sessions send reports " + "é" * 2048),
        ),
    ),
)


if __name__ == "__main__":
    FILE.write_text(export())
    print(f"wrote {FILE}")
