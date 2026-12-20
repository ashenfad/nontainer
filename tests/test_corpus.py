"""The conformance corpus: its format, its codec, the turn events, and
the runner.

The runner is checked against a reference harness written here: a
minimal loop that honors the contract exactly, keeping its conversation
on core's own plane. Every scenario passes on it with no known gaps, so
the scenarios hold together and the runner observes what it should,
apart from any one harness.
"""

import json
import time
import typing
import uuid
from dataclasses import dataclass, replace
from unittest.mock import patch

import pytest

from nontainer import Store, compaction, conversation
from nontainer.adapters.corpus_delegates import CorpusDelegates
from nontainer.adapters.tools import Toolset
from nontainer.conformance import Clock, RunView, check, event_names, run
from nontainer.conformance.codec import dump, dumps, json_schema, load
from nontainer.conformance.corpus import (
    Expect,
    Scenario,
    TurnExp,
    cancel,
    delegate,
    queue_note,
    says,
    turn,
    writes,
)
from nontainer.conformance.harness import SCENARIOS, by_name
from nontainer.inbox import Inbox, Note
from nontainer.protocol import Answer
from nontainer.sessions import run_action
from nontainer.turns import (
    TURN_EVENTS,
    Compacted,
    Delivered,
    DeliveredNote,
    RunEnded,
    RunStarted,
    TextDelta,
    ThinkingDelta,
    ToolEnded,
    ToolStarted,
    TurnEvent,
    Usage,
    event_from_dict,
)

# -- a reference harness ------------------------------------------------------


#: How long a note from the person waits, in seconds, before the
#: reference detaches the call running: short, since a gated call runs
#: until the script ends it, and nothing else runs long.
GRACE = 0.05


def _sent(messages):
    """A request as the clock takes it: ``(role, text)`` per message, a
    closing note sent as the user's."""
    return [("user" if m["role"] == "note" else m["role"], m["text"]) for m in messages]


class ReferenceSession:
    """The contract, and nothing else, on the turn API: each run is a
    turn (``ws.turn``) that runs the clock's replies, writes files
    through the workspace (one commit per call), delivers queued notes
    as tool results land (``turn.deliver``) in a user message after
    the round's results, and ends by handing the turn its
    body (with a closing note when it was cancelled or failed). The turn
    stores it, settles the inbox and commits once, stamped with the
    run's status. It asks delegates through ``sessions`` directly, and
    runs ``terminal`` through a toolset that forks each call and detaches
    it once a note from the person has waited; the toolset records calls
    on the helper's table, attached to the workspace, so a turn that
    ends cancelled stops its calls and delegates on that table."""

    def __init__(self, ws, clock, budget=None, sessions=None):
        self.ws = ws
        self.clock = clock
        self.budget = budget
        self.sessions = sessions
        # the session's own shared inbox: where a note put by its name,
        # from this process or another, arrives
        self.inbox = ws.inbox()
        # The helper's table, attached to ws, is the one the toolset
        # records calls on and a stopped turn closes its scope on, so its
        # delegates stop with its calls.
        if sessions is not None:
            sessions.calls.attach(ws)
        # forks each call and detaches it over the session's inbox
        self.tools = Toolset(ws, calls="fork", detach=GRACE)
        self._cancelled = False
        self._interrupted = None
        self._run_id = None

    def turn(self, prompt):
        turn = self._begin()
        opening = turn.opening(woken=False)
        if opening:
            prompt = f"{opening}\n\n{prompt}"
        return self._run(turn, [{"role": "user", "text": prompt}])

    def wake(self):
        """A woken turn: it opens with what is waiting to be delivered."""
        turn = self._begin()
        return self._run(turn, [{"role": "user", "text": turn.opening() or ""}])

    def _begin(self):
        return self.ws.turn(uuid.uuid4().hex, inbox=self.inbox, harness="reference")

    def resume(self):
        run_id = self._interrupted
        held = conversation.read_runs(self.ws.provider.kv, [run_id])[run_id]
        turn = self.ws.turn(run_id, resume=True, inbox=self.inbox)
        return self._run(turn, held["messages"])

    def cancel(self):
        self._cancelled = True

    def _run(self, turn, messages):
        run_id = self._run_id = turn.run_id
        events = [RunStarted(run_id=run_id)]
        self._cancelled = False
        status, message = "completed", None
        calls = 0
        while True:
            request = self._request(messages, events)
            turn.sending()  # every note delivered so far goes out now
            step = self.clock.next(_sent(request))
            if self._cancelled:
                status, message = "cancelled", "stopped"
                break
            if step.fail:
                status = "interrupted" if step.fail == "provider" else "failed"
                message = f"{step.fail} error"
                break
            if step.thinking:
                events.append(ThinkingDelta(text=step.thinking))
            if step.text:
                events.append(TextDelta(text=step.text))
                messages.append(
                    {
                        "role": "assistant",
                        "text": step.text,
                        "tokens": step.input_tokens,
                    }
                )
            if not step.tool_calls:
                break
            held = []
            for call in step.tool_calls:
                calls += 1
                call_id = f"{run_id}-{calls}"
                events.append(
                    ToolStarted(call_id=call_id, name=call.name, args=call.args)
                )
                failed = False
                if call.name == "sessions":
                    output = run_action(self.sessions, **call.args)
                elif call.name == "terminal":
                    # a failed command is a failed call, though the tool ran
                    result = self.tools.terminal(call.args["command"])
                    output, failed = result.text, result.is_error
                else:
                    self.ws.files.write(call.args["path"], call.args["content"])
                    self.ws.commit(info={"tool": call.name})
                    output = "ok"
                text, notes = turn.deliver()
                if notes:
                    held.append(text)
                    events.append(
                        Delivered(
                            notes=tuple(
                                DeliveredNote(id=n.id, text=n.text) for n in notes
                            )
                        )
                    )
                messages.append({"role": "tool", "text": output})
                events.append(
                    ToolEnded(
                        call_id=call_id, name=call.name, result=output, is_error=failed
                    )
                )
            if held:
                messages.append({"role": "user", "text": "\n\n".join(held)})
        if status in ("cancelled", "failed"):
            messages.append({"role": "note", "text": f"ended early: {message}"})
        turn.end(status, body={"messages": messages}, message=message)
        self._interrupted = run_id if status == "interrupted" else None
        events.append(RunEnded(status=status, message=message))
        return events

    # -- compaction: the reference's own folding, on the core's records --

    def _earlier(self):
        """The earlier runs' messages, each with an id to anchor a fold."""
        kv = self.ws.provider.kv
        index = conversation.read_index(kv)
        if index is None:
            return []
        bodies = conversation.read_runs(kv, index.runs, index)
        return [
            {**m, "id": f"{run_id}:{i}"}
            for run_id in index.runs
            if run_id != self._run_id
            for i, m in enumerate(bodies[run_id]["messages"])
        ]

    def _spliced(self, earlier):
        fold = compaction.in_force(self.ws, [m["id"] for m in earlier])
        if fold is None:
            return earlier
        end = next(i for i, m in enumerate(earlier) if m["id"] == fold.through)
        summary = {"role": "user", "text": compaction.summary_message(fold.summary)}
        return [{**summary, "summary": True}, *earlier[end + 1 :]]

    def _request(self, current, events):
        """What the model is sent: the earlier turns with the fold in
        force spliced in, then the run in progress. Over budget, every
        earlier turn is folded first, the model writing the summary."""
        earlier = self._earlier()
        if self.budget is None:
            return earlier + current
        view = self._spliced(earlier)
        reported = [m.get("tokens", 0) for m in view + current if m.get("tokens")]
        size = reported[-1] if reported else 0
        unfolded = [m for m in view if not m.get("summary")]
        if compaction.Policy(budget=self.budget).due(size) and unfolded:
            sent = _sent(view + current)
            step = self.clock.next([*sent, ("user", compaction.summary_request())])
            fold = compaction.Fold(
                through=earlier[-1]["id"],
                summary=step.text,
                runs=sum(1 for m in earlier if m["role"] == "user"),
            )
            compaction.record(self.ws, fold)
            events.append(Compacted(through=fold.through, runs=fold.runs))
            view = self._spliced(earlier)
        return view + current

    def runs(self):
        kv = self.ws.provider.kv
        index = conversation.read_index(kv)
        if index is None:
            return []
        bodies = conversation.read_runs(kv, index.runs, index)
        views = []
        for run_id in index.runs:
            messages = bodies[run_id]["messages"]
            views.append(
                RunView(
                    closing_note=messages[-1]["role"] == "note",
                    tool_results=sum(1 for m in messages if m["role"] == "tool"),
                )
            )
        return views

    def run_statuses(self, info):
        runs = info.get("runs")
        return tuple(runs.values()) if isinstance(runs, dict) else ()

    def close(self):
        pass


class ReferenceHarness:
    name = "reference"
    capabilities = frozenset(
        {"resume", "keeps-aborted-runs", "compaction", "delegation", "detach"}
    )
    known_gaps = {}

    def open(self, ws, clock, *, budget=None, sessions=None):
        return ReferenceSession(ws, clock, budget, sessions)

    def delegation(self, store, scenario):
        return CorpusDelegates(self, store, scenario)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_the_reference_harness_honors_every_scenario(scenario):
    assert check(scenario, run(scenario, ReferenceHarness())) == {}


def test_a_harness_that_breaks_the_contract_is_caught():
    """The same harness with the inbox never settled: the checks that
    look at the inbox fail, and only those."""

    class Leaky(ReferenceSession):
        def _run(self, run_id, messages):
            settle, self.inbox.settle = self.inbox.settle, lambda: None
            try:
                return super()._run(run_id, messages)
            finally:
                self.inbox.settle = settle

    class LeakyHarness(ReferenceHarness):
        def open(self, ws, clock):
            return Leaky(ws, clock)

    scenario = by_name("a-note-rides-the-next-tool-result-once")
    assert set(check(scenario, run(scenario, LeakyHarness()))) == {"inbox"}


def test_a_harness_with_an_inbox_of_its_own_is_caught():
    """A note is put by the session's name, the way a parent's ask
    reaches its running delegate: a harness that reads a private inbox
    never delivers it."""

    class Private(ReferenceSession):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.inbox = Inbox()

    class PrivateHarness(ReferenceHarness):
        def open(self, ws, clock):
            return Private(ws, clock)

    scenario = by_name("a-note-rides-the-next-tool-result-once")
    assert "turn1.events" in check(scenario, run(scenario, PrivateHarness()))


def test_a_harness_that_sends_notes_inside_a_tool_result_is_caught():
    """A note goes to the model in a message of its own after the
    round's tool results: one sent inside a tool result reads as the
    tool's output."""

    class InBand(ReferenceSession):
        def _request(self, current, events):
            out = []
            for m in super()._request(current, events):
                if m["role"] == "user" and out and out[-1]["role"] == "tool":
                    out[-1] = {**out[-1], "text": out[-1]["text"] + m["text"]}
                else:
                    out.append(m)
            return out

    class InBandHarness(ReferenceHarness):
        def open(self, ws, clock):
            return InBand(ws, clock)

    scenario = by_name("a-note-rides-the-next-tool-result-once")
    failures = check(scenario, run(scenario, InBandHarness()))
    assert failures == {
        "turn1.notes_apart": (
            "note 'also mention the date' reached the model inside a tool result"
        )
    }


def test_a_harness_that_asks_for_more_than_the_script_is_caught():
    scenario = Scenario(
        name="short",
        summary="One reply.",
        tiers=(1,),
        acts=(turn("go", says("done")),),
        expect=Expect(turns=(TurnExp(status="completed"),)),
    )

    class Greedy(ReferenceSession):
        def turn(self, prompt):
            self.clock.next()
            return super().turn(prompt)

    class GreedyHarness(ReferenceHarness):
        def open(self, ws, clock):
            return Greedy(ws, clock)

    assert "script" in check(scenario, run(scenario, GreedyHarness()))


def test_a_harness_that_stops_before_the_last_reply_is_caught():
    """A turn must use every reply its script holds. One that ends right
    after its tool calls, never asking for the reply that follows, still
    leaves the files, runs and commits a fork scenario checks."""

    class Hasty(ReferenceSession):
        def __init__(self, ws, clock, budget=None, sessions=None):
            super().__init__(ws, clock, budget, sessions)
            asked = clock.next
            last = [None]

            def next_reply(sent=None):
                if last[0] is not None and last[0].tool_calls:
                    last[0] = None
                    return says("")  # ends the run without asking
                last[0] = asked(sent)
                return last[0]

            self.clock = type(
                "Hasty", (), {"next": lambda _, sent=None: next_reply(sent)}
            )()

    class HastyHarness(ReferenceHarness):
        def open(self, ws, clock):
            return Hasty(ws, clock)

    scenario = by_name("a-full-fork-carries-the-conversation")
    problems = check(scenario, run(scenario, HastyHarness()))
    assert set(problems) == {"turn1.script"}
    assert "1 step(s)" in problems["turn1.script"]


def test_a_harness_whose_cancel_leaves_the_turns_delegates_running_is_caught():
    """A turn that ends cancelled stops its calls on the call table
    attached to its workspace. A harness that asks through a helper
    whose table it never attached stops nothing: the delegate its
    cancelled turn asked answers as if nothing happened."""

    class Unattached(ReferenceSession):
        def __init__(self, ws, clock, budget=None, sessions=None):
            super().__init__(ws, clock, budget, None)
            self.sessions = sessions

    class UnattachedHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None, sessions=None):
            return Unattached(ws, clock, budget, sessions)

    scenario = by_name("a-cancel-stops-the-turns-own-delegates")
    problems = check(scenario, run(scenario, UnattachedHarness()))
    assert set(problems) == {"delegate.scout.status", "delegate.scout.mentions"}


def test_a_harness_whose_rows_name_another_run_is_caught():
    """A checkout unsays the cut turns by the run ids their RunStarted
    named. A harness that streams one id and runs its turn under
    another leaves the cut turns' delegates said: the answer waiting
    is delivered, and the one still running answers."""

    class Misnamed(ReferenceSession):
        def _run(self, turn, messages):
            events = super()._run(turn, messages)
            return [RunStarted(run_id=f"other-{turn.run_id}"), *events[1:]]

    class MisnamedHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None, sessions=None):
            return Misnamed(ws, clock, budget, sessions)

    scenario = by_name("a-checkout-unsays-the-delegates-of-the-turns-it-cuts")
    problems = check(scenario, run(scenario, MisnamedHarness()))
    assert set(problems) == {
        "turn3.events",
        "inbox",
        "delegate.scout.status",
        "delegate.survey.status",
    }


def test_a_delegate_that_answers_before_its_last_reply_is_caught():
    """A delegate must use every reply of its script too, across its
    woken turns: one whose woken turn never asks the model answers with
    the reply it was woken for still unread."""

    class Drowsy(ReferenceSession):
        def wake(self):
            turn = self._begin()
            turn.opening()
            turn.end("completed", body={"messages": []})
            return [RunStarted(run_id=turn.run_id), RunEnded(status="completed")]

    class DrowsyHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None, sessions=None):
            return Drowsy(ws, clock, budget, sessions)

    scenario = by_name("a-delegate-hears-from-its-own-delegate-before-answering")
    problems = check(scenario, run(scenario, DrowsyHarness()))
    assert "delegate.scout.script" in problems
    assert "delegate.helper.script" not in problems


def test_a_harness_that_never_detaches_is_caught(monkeypatch):
    """A harness that runs a gated call to its end, however long the
    person has been waiting, never answers them while it runs: the gate
    gives up (sooner here), and the call never came back as a stand-in
    or told its end."""
    import nontainer.conformance.runner as runner_mod

    monkeypatch.setattr(runner_mod, "CALL_PATIENCE", 0.3)

    class Deaf(ReferenceSession):
        def __init__(self, ws, clock, budget=None, sessions=None):
            super().__init__(ws, clock, budget, sessions)
            self.tools = Toolset(ws, calls="fork", detach=False)

    class DeafHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None, sessions=None):
            return Deaf(ws, clock, budget, sessions)

    scenario = by_name("a-call-spoken-over-runs-on-and-tells-how-it-ended")
    problems = check(scenario, run(scenario, DeafHarness()))
    assert {"call.build.detached", "call.build.told"} <= set(problems)


def test_an_end_note_in_another_shape_is_caught():
    """A host parses the note telling of a call's end, so every harness
    writes it the same way: one that words it otherwise, names another
    call, or leaves out where a held change is kept fails ``note``."""
    scenario = by_name("a-call-spoken-over-runs-on-and-tells-how-it-ended")
    observed = run(scenario, ReferenceHarness())
    seen = observed.calls["build"]
    assert check(scenario, observed) == {}

    def noted(**changes):
        calls = {"build": replace(seen, **changes)}
        return check(scenario, replace(observed, calls=calls)).get("call.build.note")

    assert "doesn't open" in noted(note="The build is done: build done")
    assert "names call" in noted(note=seen.note.replace(seen.id, "t99", 1))
    assert "no note" in noted(note="")
    held = replace(seen, state="held")
    observed_held = replace(observed, calls={"build": held})
    problems = check(scenario, observed_held)
    assert "doesn't say where" in problems["call.build.note"]


def test_a_harness_that_stores_a_summary_is_caught():
    """A fold's summary must never reach the stored conversation,
    whatever a harness stores its runs as: checked for every scenario."""

    class Storing(ReferenceSession):
        def _request(self, current, events):
            request = super()._request(current, events)
            current.extend(m for m in request if m.get("summary") and m not in current)
            return request

    class StoringHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None):
            return Storing(ws, clock, budget)

    scenario = by_name("a-request-over-budget-folds-the-earlier-turns")
    assert "summary" in check(scenario, run(scenario, StoringHarness()))


def test_a_fold_unchecked_when_the_harness_passes_nothing_it_sent():
    """``folded`` needs what the request carried; a harness that keeps it
    from the clock fails that check rather than passing it unseen."""

    class Silent(ReferenceSession):
        def __init__(self, ws, clock, budget=None):
            super().__init__(ws, clock, budget)
            next_reply = clock.next
            self.clock = type(
                "Quiet", (), {"next": lambda _, sent=None: next_reply()}
            )()

    class SilentHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None):
            return Silent(ws, clock, budget)

    scenario = by_name("a-request-over-budget-folds-the-earlier-turns")
    problems = check(scenario, run(scenario, SilentHarness()))
    assert set(problems) == {"turn1.folded", "turn2.folded"}
    assert "didn't pass" in problems["turn2.folded"]


def test_a_harness_that_sends_a_stale_summary_is_caught():
    """After a second fold, the request must carry its summary, not the
    first fold's: that would drop the turns folded in between."""

    class Stale(ReferenceSession):
        def _spliced(self, earlier):
            recorded = compaction.folds(self.ws)
            if len(recorded) < 2:
                return super()._spliced(earlier)
            first = recorded[0]
            end = next(i for i, m in enumerate(earlier) if m["id"] == first.through)
            text = compaction.summary_message(first.summary)
            stale = {"role": "user", "text": text, "summary": True}
            return [stale, *earlier[end + 1 :]]

    class StaleHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None):
            return Stale(ws, clock, budget)

    scenario = by_name("a-second-fold-takes-in-the-first")
    problems = check(scenario, run(scenario, StaleHarness()))
    assert set(problems) == {"turn3.folded"}
    assert "fold in force" in problems["turn3.folded"]


def test_a_harness_whose_woken_turn_delivers_nothing_is_caught():
    """A woken turn must open with what is waiting: one that does not
    leaves the delegate waking for the same note until its wakes run
    out, and the answer is not the one the script ends on."""

    class Deaf(ReferenceSession):
        def wake(self):
            return self._run(self._begin(), [{"role": "user", "text": ""}])

    class DeafHarness(ReferenceHarness):
        def open(self, ws, clock, *, budget=None, sessions=None):
            return Deaf(ws, clock, budget, sessions)

    scenario = by_name("a-note-left-for-a-delegate-is-read-before-it-answers")
    problems = check(scenario, run(scenario, DeafHarness()))
    assert "delegate.scout.wakes" in problems and "script" in problems


def test_the_runner_finishes_the_delegation_once():
    finished = []

    class Counted(CorpusDelegates):
        def finish(self):
            finished.append(True)
            return super().finish()

    class CountedHarness(ReferenceHarness):
        def delegation(self, store, scenario):
            return Counted(self, store, scenario)

    scenario = by_name("a-delegates-answer-is-delivered-once-on-the-next-tool-result")
    assert check(scenario, run(scenario, CountedHarness())) == {}
    assert finished == [True]


def test_a_delegate_that_starts_as_the_scenario_finishes_is_not_held():
    """A run that begins after finish() has released the gates finds its
    own gate open, rather than waiting out the patience for a release
    nothing will send."""
    scenario = by_name("a-delegates-answer-is-delivered-once-on-the-next-tool-result")
    store = Store(memory=True)
    ws = store.open("scenario")
    try:
        ws.fork("scenario.late").close()
        delegates = CorpusDelegates(ReferenceHarness(), store, scenario)
        delegates.finish()
        started = time.monotonic()
        delegates.run("scenario.late", "a late task")
        assert time.monotonic() - started < 5
    finally:
        ws.close()
        store.close()


def test_delegates_need_delegation():
    with pytest.raises(ValueError, match="delegates need 'delegation'"):
        replace(
            by_name("a-delegates-answer-is-delivered-once-on-the-next-tool-result"),
            needs=(),
        )


def test_a_budget_needs_compaction():
    with pytest.raises(ValueError, match="a budget needs 'compaction'"):
        replace(by_name("a-request-over-budget-folds-the-earlier-turns"), needs=())


def test_a_script_ends_on_a_reply():
    """An event after the last reply would never fire, and the runner
    could not tell a harness that used every reply from one that
    stopped short; an empty script would pass one that never asked."""
    short = by_name("a-reply-alone-completes")
    with pytest.raises(ValueError, match="turn 1's script doesn't end on a reply"):
        replace(short, acts=(turn("go", says("done"), cancel()),))
    with pytest.raises(ValueError, match="turn 1's script doesn't end on a reply"):
        replace(short, acts=(turn("go"),))
    delegating = by_name("a-delegates-answer-is-delivered-once-on-the-next-tool-result")
    refused = "delegate 'scout''s script doesn't end on a reply"
    with pytest.raises(ValueError, match=refused):
        replace(delegating, delegates={"scout": delegate(says("hi"), cancel())})
    with pytest.raises(ValueError, match=refused):
        replace(delegating, delegates={"scout": delegate()})


def test_a_stream_must_open_with_run_started_and_close_with_run_ended():
    """Checked on the raw stream, for every turn: a usage report after
    the ending would otherwise pass, because the event comparison leaves
    usage out, and a scenario that asserts no events would not look."""

    class Late(ReferenceSession):
        def _run(self, run_id, messages):
            return [*super()._run(run_id, messages), Usage(input_tokens=1)]

    class Headless(ReferenceSession):
        def _run(self, run_id, messages):
            return super()._run(run_id, messages)[1:]

    def harness_of(cls):
        class Harness(ReferenceHarness):
            def open(self, ws, clock):
                return cls(ws, clock)

        return Harness()

    writes_a_file = by_name("a-turn-that-writes-a-file")
    failures = check(writes_a_file, run(writes_a_file, harness_of(Late)))
    assert set(failures) == {"turn1.stream"}
    assert "closed with Usage" in failures["turn1.stream"]

    rewinds = by_name("a-checkout-rewinds-the-conversation-with-the-files")
    assert all(t.events is None for t in rewinds.expect.turns)
    failures = check(rewinds, run(rewinds, harness_of(Headless)))
    assert set(failures) == {"turn1.stream", "turn2.stream", "turn3.stream"}


def test_the_session_is_closed_when_a_turn_raises():
    closed = []

    class Broken(ReferenceSession):
        def turn(self, prompt):
            raise RuntimeError("the loop broke")

        def close(self):
            closed.append(self)

    class BrokenHarness(ReferenceHarness):
        def open(self, ws, clock):
            return Broken(ws, clock)

    with pytest.raises(RuntimeError, match="the loop broke"):
        run(by_name("a-reply-alone-completes"), BrokenHarness())
    assert len(closed) == 1
    assert closed[0].ws._closed


def test_every_session_and_workspace_the_runner_opens_is_closed_once():
    opened, closed = [], []

    class Tracked(ReferenceSession):
        def close(self):
            closed.append(self)

    class TrackedHarness(ReferenceHarness):
        def open(self, ws, clock):
            opened.append(Tracked(ws, clock))
            return opened[-1]

    run(by_name("a-full-fork-carries-the-conversation"), TrackedHarness())
    assert len(opened) == 2 and closed == opened
    # the parent's workspace too, closed when the scenario moved to the fork
    assert all(session.ws._closed for session in opened)


# -- the format -----------------------------------------------------------------


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_every_scenario_reads_back_from_its_json(scenario):
    assert load(Scenario, json.loads(dumps(scenario))) == scenario


def test_repeated_records_resolve_hints_once_and_validate_each_value():
    @dataclass(frozen=True)
    class Record:
        text: str

    with patch.object(typing, "get_type_hints", wraps=typing.get_type_hints) as hints:
        assert load(Record, {"text": "one"}) == Record("one")
        assert load(Record, {"text": "two"}) == Record("two")
        with pytest.raises(ValueError, match="expected str"):
            load(Record, {"text": 3})
        hints.assert_called_once_with(Record)


def test_every_scenario_fits_the_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json_schema(Scenario, title="Scenario")
    for scenario in SCENARIOS:
        jsonschema.validate(dump(scenario), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**dump(SCENARIOS[0]), "acts": [{"kind": "nap"}]}, schema)


def test_scenario_names_are_unique_and_by_name_finds_them():
    names = [s.name for s in SCENARIOS]
    assert len(names) == len(set(names))
    assert by_name(names[0]) is SCENARIOS[0]
    with pytest.raises(KeyError):
        by_name("no-such-scenario")


def test_a_scenario_refuses_an_unknown_capability_or_a_missing_turn_expectation():
    base = SCENARIOS[0]
    with pytest.raises(ValueError, match="unknown capabilities"):
        replace(base, needs=("telepathy",))
    with pytest.raises(ValueError, match="turn expectation"):
        replace(base, expect=replace(base.expect, turns=()))


def test_the_loader_refuses_data_that_does_not_fit():
    data = dump(SCENARIOS[0])
    with pytest.raises(ValueError, match="unknown field"):
        load(Scenario, {**data, "extra": 1})
    with pytest.raises(ValueError, match="kind 'nap'"):
        load(Scenario, {**data, "acts": [{"kind": "nap"}]})
    turns = [{**data["expect"]["turns"][0], "status": "sideways"}]
    with pytest.raises(ValueError, match="sideways"):
        load(Scenario, {**data, "expect": {**data["expect"], "turns": turns}})


# -- the turn events ------------------------------------------------------------

EVENTS = (
    RunStarted(run_id="r1"),
    TextDelta(text="hi"),
    ThinkingDelta(text="hmm"),
    ToolStarted(call_id="c1", name="file_write", args={"path": "a"}),
    Delivered(notes=(DeliveredNote(id="n1", text="also b", kind="principal"),)),
    Delivered(
        notes=(
            DeliveredNote(
                id="n2",
                text="[delegate quiet-otter answered]",
                kind="mechanism",
                label="delegate quiet-otter",
                call="t3",
                answer=Answer(
                    text="done",
                    ref="quiet-otter@abc",
                    branch="quiet-otter",
                    changed={"seed": ("a.py",)},
                    artifacts=(("chart", "/workspace/ui/c.png"),),
                    provenance={"started": 1.5, "finished": 9.0, "chain": ["x@1"]},
                ),
            ),
        )
    ),
    ToolEnded(call_id="c1", name="file_write", result="ok", is_error=False),
    Usage(input_tokens=10, cached_tokens=4),
    Compacted(through="m9", runs=3),
    Compacted(
        through="m12",
        runs=4,
        summary="Built the app.",
        tokens_before=9000,
        tokens_after=2100,
    ),
    RunEnded(status="cancelled", message="stopped"),
)


def test_every_turn_event_kind_is_covered_here():
    assert {type(e) for e in EVENTS} == set(TURN_EVENTS)
    assert all(e.kind == type(e).__name__ for e in EVENTS)


@pytest.mark.parametrize("event", EVENTS, ids=lambda e: e.kind)
def test_a_turn_event_reads_back_from_its_dict(event):
    assert event_from_dict(json.loads(json.dumps(dump(event)))) == event


def test_turn_events_fit_their_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json_schema(TurnEvent, title="TurnEvent")
    for event in EVENTS:
        jsonschema.validate(dump(event), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"kind": "RunEnded", "status": "sideways"}, schema)


def test_a_delivered_note_and_a_fold_carry_what_a_transcript_shows():
    """A delegate's answer rides its delivered note, and a fold's summary
    and sizes ride its event, so a reader needs no lookup."""
    answer = Answer(text="done", status="declined", branch="otter")
    note = Note(
        id="n1",
        text="answered",
        kind="mechanism",
        label="delegate otter",
        call="t1",
        answer=answer,
    )
    assert DeliveredNote.of(note) == DeliveredNote(
        id="n1",
        text="answered",
        kind="mechanism",
        label="delegate otter",
        call="t1",
        answer=answer,
    )
    assert DeliveredNote.of(Note(id="n2", text="hi")).answer is None
    fold = compaction.Fold(
        through="m9", summary="s", runs=2, tokens_before=10, tokens_after=3
    )
    assert Compacted.of(fold) == Compacted(
        through="m9", runs=2, summary="s", tokens_before=10, tokens_after=3
    )


def test_an_unknown_event_kind_is_refused():
    with pytest.raises(ValueError, match="Telepathy"):
        event_from_dict({"kind": "Telepathy"})


def test_event_names_merge_deltas_and_name_the_ending():
    events = [
        RunStarted(run_id="r"),
        ThinkingDelta(text="a"),
        ThinkingDelta(text="b"),
        TextDelta(text="c"),
        TextDelta(text="d"),
        Usage(input_tokens=5),
        ToolStarted(call_id="1", name="t"),
        ToolEnded(call_id="1", name="t", is_error=True),
        RunEnded(status="failed"),
    ]
    assert event_names(events) == (
        "RunStarted",
        "ThinkingDelta",
        "TextDelta",
        "ToolStarted",
        "ToolEnded:error",
        "RunEnded:failed",
    )


# -- the clock ------------------------------------------------------------------


def test_the_clock_fires_events_before_the_reply_they_precede():
    fired = []
    clock = Clock(fired.append)
    clock.load([writes("/workspace/a", "a"), queue_note("x"), cancel(), says("y")])
    assert clock.next().tool_calls and fired == []
    assert clock.unused == 3
    assert clock.next().text == "y"
    assert [e.what for e in fired] == ["queue_note", "cancel"]
    assert not clock.exhausted and clock.unused == 0
    clock.next()
    assert clock.exhausted
