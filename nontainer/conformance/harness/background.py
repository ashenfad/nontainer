"""Tier 6: calls in the background. A ``terminal`` call runs on a fork;
once a note from the person has waited while it runs, it comes back to
the agent as a stand-in and runs on.

- The note is delivered with the stand-in, and the agent can answer at
  once.
- When the call ends, its change lands, and a note telling how it ended
  is delivered on the next tool result, in a message of its own.
- A change that no longer applies is held on the call's scratch
  session, and the note says where.
- A stopped call applies nothing, and its note says it was stopped.
- A call that ends after its turn wakes the next one, which opens with
  the note.
- A checkout that cuts the turn a call came back in unsays it: no note
  ever comes.

Each call runs ``gate <name>``, which the runner gives every session:
it blocks until a ``call_ends`` event opens it, so where the call's end
lands is fixed by the script. A ``queue_note`` just before the call is
the person speaking while it runs.
"""

from __future__ import annotations

from ..corpus import (
    CallExp,
    Expect,
    InboxExp,
    Scenario,
    TurnExp,
    call_ends,
    checkout,
    gated,
    queue_note,
    says,
    stop_call,
    turn,
    wake,
    writes,
)

A = "/workspace/a.txt"
B = "/workspace/b.txt"
OUT = "/workspace/out.txt"

BUILD = f"echo built > {OUT}"
SPEAKS = "are you there?"

#: A tool call that comes back with notes delivered beside it.
DELIVERED = ("ToolStarted", "Delivered", "ToolEnded")
#: One that comes back with none.
PLAIN = ("ToolStarted", "ToolEnded")
ENDS = ("TextDelta", "RunEnded:completed")


SCENARIOS = (
    Scenario(
        name="a-call-spoken-over-runs-on-and-tells-how-it-ended",
        summary=(
            "A terminal call still running when the person speaks comes back "
            "as a stand-in once their note has waited, with the note delivered "
            "beside it, and runs on in the background. When it ends, its "
            "change lands, and the note telling how it ended rides the next "
            "tool result, in a message of its own, in the shape a host parses."
        ),
        tiers=(6,),
        needs=("detach",),
        acts=(
            turn(
                "build it",
                queue_note(SPEAKS),
                gated("build", then=BUILD),
                call_ends("build"),
                writes(A, "a"),
                says("built"),
            ),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=("RunStarted", *DELIVERED, *DELIVERED, *ENDS),
                    notes_apart=(SPEAKS, f"(terminal: gate build && {BUILD}) finished"),
                ),
            ),
            files={OUT: "built\n", A: "a"},
            inbox=InboxExp(),
            calls={"build": CallExp(state="done")},
        ),
    ),
    Scenario(
        name="a-background-change-that-no-longer-applies-is-held",
        summary=(
            "A call in the background whose change no longer applies when it "
            "ends (the agent wrote the same file meanwhile) lands nothing: the "
            "change is held on the call's scratch session, the workspace keeps "
            "the agent's write, and the note telling of the end says where the "
            "change is held."
        ),
        tiers=(6,),
        needs=("detach",),
        acts=(
            turn(
                "build it",
                queue_note(SPEAKS),
                gated("build", then=f"echo built > {A}"),
                writes(A, "mine"),
                call_ends("build"),
                writes(B, "b"),
                says("kept mine"),
            ),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=("RunStarted", *DELIVERED, *PLAIN, *DELIVERED, *ENDS),
                    notes_apart=(SPEAKS, "They are held on session"),
                ),
            ),
            files={A: "mine", B: "b"},
            inbox=InboxExp(),
            calls={"build": CallExp(state="held")},
        ),
    ),
    Scenario(
        name="a-stopped-background-call-applies-nothing",
        summary=(
            "A call in the background that is stopped through the call table "
            "(as ws-ps kill or a host's stop button does) ends killed, lands "
            "none of its change, and the note telling of its end says it was "
            "stopped."
        ),
        tiers=(6,),
        needs=("detach",),
        acts=(
            turn(
                "build it",
                queue_note(SPEAKS),
                gated("build", then=BUILD),
                stop_call("build"),
                writes(A, "a"),
                says("stopped it"),
            ),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=("RunStarted", *DELIVERED, *DELIVERED, *ENDS),
                    notes_apart=(
                        SPEAKS,
                        f"(terminal: gate build && {BUILD}) was stopped",
                    ),
                ),
            ),
            files={A: "a"},
            absent=(OUT,),
            inbox=InboxExp(),
            calls={"build": CallExp(state="killed")},
        ),
    ),
    Scenario(
        name="a-background-call-that-ends-after-its-turn-wakes-the-next",
        summary=(
            "A call still running in the background when its turn ends goes "
            "on. When it ends, the note telling of it waits in the inbox, and "
            "the woken turn that follows opens with it, in a message of its "
            "own; that turn settles it."
        ),
        tiers=(6,),
        needs=("detach",),
        acts=(
            turn(
                "build it",
                queue_note(SPEAKS),
                gated("build", then=BUILD),
                says("it runs on; I'll say when it ends"),
            ),
            call_ends("build"),
            wake(says("the build finished")),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=("RunStarted", *DELIVERED, *ENDS),
                    notes_apart=(SPEAKS,),
                ),
                TurnExp(
                    status="completed",
                    notes_apart=(f"(terminal: gate build && {BUILD}) finished",),
                ),
            ),
            files={OUT: "built\n"},
            inbox=InboxExp(),
            calls={"build": CallExp(state="done")},
        ),
    ),
    Scenario(
        name="a-checkout-that-cuts-a-background-call-tells-nothing",
        summary=(
            "A checkout back past the turn a call came back in unsays the "
            "call: it is stopped, lands nothing, and puts no note when it "
            "ends, so the next turn's tool result delivers nothing. A harness "
            "passes only if its calls' rows carry the run id its RunStarted "
            "named."
        ),
        tiers=(6,),
        needs=("detach",),
        acts=(
            turn("write a", writes(A, "a"), says("wrote a")),
            turn(
                "build it",
                queue_note(SPEAKS),
                gated("build", then=BUILD),
                says("it runs on"),
            ),
            checkout(1),
            call_ends("build"),
            turn("write b", writes(B, "b"), says("wrote b")),
        ),
        expect=Expect(
            turns=(
                TurnExp(status="completed", events=("RunStarted", *PLAIN, *ENDS)),
                TurnExp(status="completed", events=("RunStarted", *DELIVERED, *ENDS)),
                TurnExp(status="completed", events=("RunStarted", *PLAIN, *ENDS)),
            ),
            files={A: "a", B: "b"},
            absent=(OUT,),
            inbox=InboxExp(),
            calls={"build": CallExp(state="killed", told=False)},
        ),
    ),
)
