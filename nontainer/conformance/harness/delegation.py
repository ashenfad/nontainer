"""Tier 5: delegation. A session asks delegates through its ``sessions``
tool; each delegate runs as a session of the same harness, on a branch
of its own, until nothing it waits on is outstanding
(:func:`~nontainer.sessions.until_settled`).

- A delegate's answer is delivered on its asker's next tool result,
  exactly once.
- A delegate that asked delegates of its own answers only after hearing
  from them, through a woken turn that opens with their answers.
- One that runs out of woken turns answers anyway, naming who it did
  not hear from.
- A note left in a delegate's inbox after its last tool call is read,
  in a woken turn, before it answers.
- A delegate's runner returns with its work committed (checked always).
- A cancelled turn stops the delegates it asked, and only those; the
  asker is told, in a note, that a stopped one never answered.
- A checkout that cuts turns unsays the delegates they asked: no note
  comes back from them, and a note already waiting is withdrawn.

Delegates start held, and a ``delegate_answers`` event releases one and
waits for its answer, so where an answer lands is fixed by the script.
"""

from __future__ import annotations

from ..corpus import (
    DelegateExp,
    Expect,
    InboxExp,
    RunExp,
    Scenario,
    Turn,
    TurnExp,
    asks,
    cancel,
    checkout,
    delegate,
    delegate_answers,
    queue_note,
    says,
    turn,
    writes,
)

A = "/workspace/a.txt"
B = "/workspace/b.txt"

ASKED = ("RunStarted", "ToolStarted", "ToolEnded")
DELIVERED = ("ToolStarted", "Delivered", "ToolEnded")
ENDS = ("TextDelta", "RunEnded:completed")


def _asks_scout() -> Turn:
    """The parent's turn: ask the scout, let it answer, and read its
    answer on the next tool result."""
    return turn(
        "Find the rates.",
        asks("scout", "find the rates"),
        delegate_answers("scout"),
        writes(A, "a"),
        says("done"),
    )


SCENARIOS = (
    Scenario(
        name="a-delegates-answer-is-delivered-once-on-the-next-tool-result",
        summary=(
            "A delegate's answer lands on its asker's next tool result, "
            "mid-turn, and is delivered there only: the next turn's tool "
            "results carry nothing, and nothing is left in the inbox."
        ),
        tiers=(5,),
        needs=("delegation",),
        delegates={"scout": delegate(says("the rates are 4 and 7"))},
        acts=(
            _asks_scout(),
            turn("And then?", writes(B, "b"), says("ok")),
        ),
        expect=Expect(
            turns=(
                TurnExp(status="completed", events=(*ASKED, *DELIVERED, *ENDS)),
                TurnExp(
                    status="completed",
                    events=("RunStarted", "ToolStarted", "ToolEnded", *ENDS),
                ),
            ),
            files={A: "a", B: "b"},
            runs=(RunExp(tool_results=2), RunExp(tool_results=1)),
            inbox=InboxExp(pending=0, delivered=0),
            delegates={"scout": DelegateExp(mentions=("4 and 7",), wakes=0)},
        ),
    ),
    Scenario(
        name="a-delegate-hears-from-its-own-delegate-before-answering",
        summary=(
            "A delegate that asks a delegate of its own and ends its turn "
            "waiting is woken when that answer lands, reads it in a turn "
            "that opens with it, and answers only then."
        ),
        tiers=(5,),
        needs=("delegation",),
        delegates={
            "scout": delegate(
                asks("helper", "check north"),
                delegate_answers("helper"),
                says("waiting on the helper"),
                says("north is 4, from the helper"),
            ),
            "helper": delegate(says("north is 4")),
        },
        acts=(_asks_scout(),),
        expect=Expect(
            turns=(TurnExp(status="completed", events=(*ASKED, *DELIVERED, *ENDS)),),
            delegates={
                "scout": DelegateExp(
                    mentions=("north is 4, from the helper",), wakes=1
                ),
                "helper": DelegateExp(mentions=("north is 4",), wakes=0),
            },
        ),
    ),
    Scenario(
        name="a-delegate-out-of-wakes-names-who-it-did-not-hear-from",
        summary=(
            "A delegate whose woken turns are spent answers with what it has "
            "rather than wait on, and its answer names the delegate it did "
            "not hear from."
        ),
        tiers=(5,),
        needs=("delegation",),
        delegates={
            "scout": delegate(
                asks("helper", "check north"),
                says("waiting on the helper"),
                wakes=0,
            ),
            "helper": delegate(says("north is 4")),
        },
        acts=(_asks_scout(),),
        expect=Expect(
            turns=(TurnExp(status="completed", events=(*ASKED, *DELIVERED, *ENDS)),),
            delegates={
                "scout": DelegateExp(
                    mentions=("waiting on the helper", "helper"),
                    wakes=0,
                    unread=("helper",),
                ),
            },
        ),
    ),
    Scenario(
        name="a-note-left-for-a-delegate-is-read-before-it-answers",
        summary=(
            "A note that reaches a delegate's inbox after its last tool call "
            "is not stranded: the delegate is woken to read it, and its "
            "answer is the reply it gives then."
        ),
        tiers=(5,),
        needs=("delegation",),
        delegates={
            "scout": delegate(
                writes(B, "draft"),
                queue_note("also give the date"),
                says("draft written"),
                says("written, and dated today"),
            ),
        },
        acts=(_asks_scout(),),
        expect=Expect(
            turns=(TurnExp(status="completed", events=(*ASKED, *DELIVERED, *ENDS)),),
            delegates={"scout": DelegateExp(mentions=("dated today",), wakes=1)},
        ),
    ),
    Scenario(
        name="a-cancel-stops-the-turns-own-delegates",
        summary=(
            "A cancelled turn stops the delegates it asked, and only those: "
            "one asked in an earlier turn goes on and answers. The stopped "
            "one's answer is never delivered; its asker is told instead, in "
            "a note, that it stopped before it answered. A harness passes "
            "only if ending the turn cancelled closes the turn's scope on "
            "the call table its sessions helper records delegates in."
        ),
        tiers=(5,),
        needs=("delegation",),
        delegates={
            "survey": delegate(says("the repo has 3 modules")),
            "scout": delegate(says("the rates are 4 and 7")),
        },
        acts=(
            turn("Survey the repo.", asks("survey", "survey the repo"), says("asked")),
            turn(
                "Find the rates.",
                asks("scout", "find the rates"),
                cancel(),
                says("never reached"),
            ),
            turn(
                "Go on.",
                delegate_answers("survey"),
                delegate_answers("scout"),
                writes(A, "a"),
                says("done"),
            ),
        ),
        expect=Expect(
            turns=(
                TurnExp(status="completed", events=(*ASKED, *ENDS)),
                TurnExp(status="cancelled", events=(*ASKED, "RunEnded:cancelled")),
                TurnExp(status="completed", events=("RunStarted", *DELIVERED, *ENDS)),
            ),
            files={A: "a"},
            inbox=InboxExp(pending=0, delivered=0),
            delegates={
                "survey": DelegateExp(mentions=("3 modules",)),
                "scout": DelegateExp(
                    status="killed", mentions=("stopped before it answered",)
                ),
            },
        ),
    ),
    Scenario(
        name="a-checkout-unsays-the-delegates-of-the-turns-it-cuts",
        summary=(
            "A checkout back to an earlier turn cuts the turns after it and "
            "unsays the delegates they asked. One that answered is never "
            "told of: its note, still waiting, is withdrawn before the next "
            "turn's tool result would deliver it. One still running puts no "
            "note when it ends. A harness passes only if the delegates' rows "
            "carry the run id its RunStarted named."
        ),
        tiers=(5,),
        needs=("delegation",),
        delegates={
            "scout": delegate(says("the rates are 4 and 7")),
            "survey": delegate(says("the repo has 3 modules")),
        },
        acts=(
            turn("Write a.", writes(A, "a"), says("wrote a")),
            turn(
                "Find the rates and survey the repo.",
                asks("scout", "find the rates"),
                asks("survey", "survey the repo"),
                delegate_answers("scout"),
                says("asked both"),
            ),
            checkout(1),
            turn("Write b.", writes(B, "b"), says("wrote b")),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=("RunStarted", "ToolStarted", "ToolEnded", *ENDS),
                ),
                TurnExp(status="completed", events=(*ASKED, *ASKED[1:], *ENDS)),
                TurnExp(
                    status="completed",
                    events=("RunStarted", "ToolStarted", "ToolEnded", *ENDS),
                ),
            ),
            files={A: "a", B: "b"},
            runs=(RunExp(tool_results=1), RunExp(tool_results=1)),
            inbox=InboxExp(pending=0, delivered=0),
            delegates={
                "scout": DelegateExp(status="unsaid"),
                "survey": DelegateExp(status="unsaid"),
            },
        ),
    ),
)
