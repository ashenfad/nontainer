"""A delegate's answer as its parent reads it.

Pure functions over :class:`~nontainer.Answer` and the asks a run was
sent: the text an answer is rendered as, the report a lost run gets in
place of an answer, and the follow-ups a run that ended without
answering leaves. The call table tells a delegate's run with them, and
:mod:`nontainer.sessions` builds on them.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from .protocol import Answer

if TYPE_CHECKING:
    from .calltable import Call
    from .protocol import Ask

__all__ = [
    "killed_answer",
    "leave_unanswered",
    "lost_answer",
    "render_answer",
    "unanswered_text",
]


def render_answer(answer: Answer, *, terminal: bool = False) -> str:
    """The delegate's reply, then what it changed, then the terminal
    verb that brings the work back.

    The changed paths come after the prose and before the next step
    because that is the order the decision is made in: what it says,
    what it touched, what to do about it. Nothing is merged here — the
    parent decides, in the terminal.
    """
    name = answer.branch or "the delegate"
    ended = (
        "lost"
        if answer.provenance.get("lost")
        else "stopped"
        if answer.provenance.get("killed")
        else None
    )
    if ended is not None:
        # No run finished, so nothing was landed or described: the
        # branch is as the run left it, and resuming continues it.
        resume = (
            f"ws-sessions ask --resume {name}"
            if terminal
            else f'sessions ask with resume="{name}"'
        )
        return (
            f"{answer.text.rstrip()}\n\n-- {name} {ended}\n"
            f"next: ws-git diff {name} --stat (what it got done), then "
            f"{resume} to have it carry on, or "
            "ask afresh"
        )
    seed = answer.changed.get("seed", ())
    elsewhere = answer.changed.get("elsewhere", ())
    lines = [answer.text.rstrip(), "", f"-- {name} {answer.status} at {answer.ref}"]
    if not seed and not elsewhere:
        lines.append("it changed no files; its answer is the whole result.")
        return "\n".join(lines)
    if seed:
        lines.append(f"changed, in what you sent it to do: {', '.join(seed)}")
    if elsewhere:
        lines.append(f"changed, elsewhere: {', '.join(elsewhere)}")
    if answer.uncommitted:
        # Say what will happen, not what would be nice: the delegate
        # committed some of this and wrote past it, and a merge refuses
        # a source in that state rather than bringing back a version it
        # has moved on from.
        lines.append(
            f"{name} left work uncommitted, so what it committed is not "
            f"everything it did; ws-git merge will refuse it — take paths "
            f"with ws-git checkout {name} -- <paths>, or ask again."
        )
    elif answer.provenance.get("outside"):
        # Forked from a state this session never held: a merge brings
        # that state's files along with the delegate's work, which is
        # rarely what an asker means by taking the answer.
        source = answer.provenance.get("from", "another session")
        lines.append(
            f"next, in the terminal: ws-git diff {name} --stat (what it "
            f"touched), then ws-git diff {name} -- <paths> (read it) | "
            f"ws-git checkout {name} -- <paths> (take it). It began at "
            f"{source}, which your history does not hold: ws-git merge "
            f"{name} would bring {source}'s files too"
        )
    else:
        lines.append(
            # The summary first: a delegate's whole diff, or several
            # of them in one call, is cut off long before it is read.
            f"next, in the terminal: ws-git diff {name} --stat (what it "
            f"touched), then ws-git diff {name} -- <paths> (read it) | "
            f"ws-git merge {name} (take all of it) | "
            f"ws-git checkout {name} -- <paths> (take some)"
        )
    return "\n".join(lines)


def lost_answer(call: Call) -> Answer:
    """What the parent reads for a delegate's run ``call`` that was
    lost: the process running it ended, or stopped renewing its lease."""
    name = call.child or ""
    asks, _ = leave_unanswered(call.asks, call.child_run or "")
    unanswered = [ask for ask in asks if ask.state == "unanswered"]
    return Answer(
        text=(
            f"{name} stopped without answering: the process running it ended, "
            "or stopped renewing its hold on the job, before it finished. Its "
            "branch holds whatever it did by then." + unanswered_text(unanswered)
        ),
        status="failed",
        branch=name,
        provenance={"lost": True, "started": call.started},
    )


def killed_answer(call: Call) -> Answer:
    """What the parent reads for a delegate's run ``call`` that was
    stopped (a cancel, ``ws-ps kill``, a stop of the turn that asked for
    it) before it answered: whatever it would have answered is
    discarded."""
    name = call.child or ""
    asks, _ = leave_unanswered(call.asks, call.child_run or "")
    unanswered = [ask for ask in asks if ask.state == "unanswered"]
    return Answer(
        text=(
            f"{name} was stopped before it answered, so its answer is "
            "discarded. Its branch holds whatever it did by then."
            + unanswered_text(unanswered)
        ),
        status="failed",
        branch=name,
        provenance={"killed": True, "started": call.started},
    )


def leave_unanswered(
    asks: "tuple[Ask, ...]", run: str
) -> "tuple[tuple[Ask, ...], list[Ask]]":
    """Every ask run ``run`` was to answer, left unanswered: the run was
    killed, or lost. Returns the asks and the ones newly left."""
    marked: list[Ask] = []
    left: list[Ask] = []
    for ask in asks:
        if ask.state == "sent" or (ask.state == "carried" and ask.run == run):
            ask = replace(ask, state="unanswered")
            left.append(ask)
        marked.append(ask)
    return tuple(marked), left


def unanswered_text(asks: "list[Ask]") -> str:
    """The asks left unanswered, as a parent reads them."""
    if not asks:
        return ""
    listed = "\n".join(f"{n}. {ask.task}" for n, ask in enumerate(asks, 1))
    return (
        "\n\nThese follow-ups you sent it were left unanswered; ask again "
        f"if they still matter:\n{listed}"
    )
