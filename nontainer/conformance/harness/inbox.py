"""Tier 3: notes queued mid-turn ride the next tool result, once."""

from __future__ import annotations

from ..corpus import (
    Expect,
    InboxExp,
    Scenario,
    TurnExp,
    World,
    cancel,
    queue_note,
    queue_schedule_note,
    says,
    turn,
    wake,
    writes,
)

A = "/workspace/a.txt"
B = "/workspace/b.txt"

SCENARIOS = (
    Scenario(
        name="a-note-rides-the-next-tool-result-once",
        summary=(
            "A note queued while the turn runs is delivered with the next tool "
            "result, before that result's end event, and not again with the "
            "one after. The model gets it in a message of its own after that "
            "round's tool results, not inside one. The completed turn settles "
            "it."
        ),
        tiers=(3,),
        acts=(
            turn(
                "write a and b",
                queue_note("also mention the date"),
                writes(A, "a"),
                writes(B, "b"),
                says("wrote both"),
            ),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=(
                        "RunStarted",
                        "ToolStarted",
                        "Delivered",
                        "ToolEnded",
                        "ToolStarted",
                        "ToolEnded",
                        "TextDelta",
                        "RunEnded:completed",
                    ),
                    notes_apart=("also mention the date",),
                ),
            ),
            files={A: "a", B: "b"},
            inbox=InboxExp(),
        ),
    ),
    Scenario(
        name="a-note-after-the-last-tool-waits-for-the-next-turn",
        summary=(
            "A note queued after the turn's last tool call has no result to "
            "ride: it stays queued, and the next turn's first tool result "
            "delivers it."
        ),
        tiers=(3,),
        acts=(
            turn("write a", writes(A, "a"), queue_note("and b"), says("wrote a")),
            turn("go on", writes(B, "b"), says("wrote b")),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=(
                        "RunStarted",
                        "ToolStarted",
                        "ToolEnded",
                        "TextDelta",
                        "RunEnded:completed",
                    ),
                ),
                TurnExp(
                    status="completed",
                    events=(
                        "RunStarted",
                        "ToolStarted",
                        "Delivered",
                        "ToolEnded",
                        "TextDelta",
                        "RunEnded:completed",
                    ),
                    notes_apart=("and b",),
                ),
            ),
            files={A: "a", B: "b"},
            inbox=InboxExp(),
        ),
    ),
    Scenario(
        name="a-cancel-settles-what-was-delivered",
        summary=(
            "A cancelled run keeps its messages, so the model read the notes "
            "on its tool results. The cancel settles them, and the next turn "
            "does not deliver them again."
        ),
        tiers=(3,),
        needs=("keeps-aborted-runs",),
        acts=(
            turn(
                "write a",
                queue_note("and b"),
                writes(A, "a"),
                cancel(),
                says("never reached"),
            ),
            turn("go on", writes(B, "b"), says("wrote b")),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="cancelled",
                    events=(
                        "RunStarted",
                        "ToolStarted",
                        "Delivered",
                        "ToolEnded",
                        "RunEnded:cancelled",
                    ),
                ),
                TurnExp(
                    status="completed",
                    events=(
                        "RunStarted",
                        "ToolStarted",
                        "ToolEnded",
                        "TextDelta",
                        "RunEnded:completed",
                    ),
                ),
            ),
            files={A: "a", B: "b"},
            inbox=InboxExp(),
        ),
    ),
    Scenario(
        name="fire-notes-open-the-next-turn-with-their-source",
        summary=(
            "A fire's wake note waits past the current turn's tool result, "
            "then opens a woken turn with its schedule and command. A "
            "failure from the schedule opens the person's next turn too."
        ),
        tiers=(3,),
        world=World(
            files={
                "/workspace/cron/check.cron": "@hourly python check.py | ws-wake -\n"
            }
        ),
        acts=(
            turn(
                "write a",
                queue_schedule_note("service restored"),
                writes(A, "a"),
                says("wrote a"),
            ),
            wake(says("read the check")),
            queue_schedule_note("check failed", failure=True),
            turn("review the latest result", says("read the failure")),
        ),
        expect=Expect(
            turns=(
                TurnExp(
                    status="completed",
                    events=(
                        "RunStarted",
                        "ToolStarted",
                        "ToolEnded",
                        "TextDelta",
                        "RunEnded:completed",
                    ),
                ),
                TurnExp(
                    status="completed",
                    notes_apart=(
                        "[ws-wake — a note from your schedule 'check' running",
                        "python check.py | ws-wake -",
                        "service restored",
                    ),
                ),
                TurnExp(
                    status="completed",
                    notes_apart=(
                        "[ws-cron — the workspace reporting on your own tool calls",
                        "check failed",
                        "review the latest result",
                    ),
                ),
            ),
            inbox=InboxExp(),
        ),
    ),
)
