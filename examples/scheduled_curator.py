"""One clock, two workers, one host decision per pass. No model or wall-clock wait.

Run with uv run python -m examples.scheduled_curator
"""

import json
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field

from nontainer import Answer, Ref, Store
from nontainer.adapters.wssessions import scheduled_sessions
from nontainer.scheduler import Scheduler
from nontainer.sessions import Sessions
from nontainer.traces import NeutralTraces, TraceEvent, TraceRun

COMMAND = "pending-traces | ws-sessions ask --allow-nothing -"
SCHEDULE = f"# home=coordinator since=2020-01-01T00:00:00Z\n* * * * * {COMMAND}\n"


def work(store, worker, run_id, reply):
    """A worker's file and conversation land together."""
    run = TraceRun(
        id=run_id,
        status="completed",
        events=(TraceEvent("user", "Find a document"), TraceEvent("assistant", reply)),
    )
    with store.open(worker, autocommit=False) as ws:
        with ws.turn(run_id, harness="neutral") as turn:
            ws.files.write("result.txt", reply)
            turn.complete(body=run.to_dict())
        return ws.ref


def inspect_worker(child, ref, since):
    """Follow just the new rows in the trace index for these scripted turns."""
    # A checkout itself appends a commit but can hide turns from the index.
    # Refuse a broken history or a dropped run instead of acknowledging it.
    expected = set()
    with child.store.resolve(ref) as snapshot:
        for commit in snapshot.log(kind="all"):
            if commit.id == since:
                break
            if len(commit.parents) > 1 or commit.info.get("tool") == "checkout":
                raise ValueError(f"{ref} needs review after merge or checkout")
            if commit.info.get("tool") == "turn":
                expected.update(commit.info["runs"])
        else:
            if since:
                raise ValueError(f"{ref} no longer descends from {since}")

    path = f"workers/{ref.session}"
    child.files.attach(ref, path, trace=True, since=since)
    index = child.files.read(f"{path}/.trace/index.md").decode()
    for line in index.splitlines():
        if since and not line.startswith("+ "):
            continue
        row = line.removeprefix("+ ")
        if row[:1].isdigit():
            run = row.split()[0]
            body = child.files.read(f"{path}/.trace/runs/{run}/run.md").decode()
            expected.remove(body.split("\n- id: ", 1)[1].splitlines()[0])
            if "Rebuilt the index" in body:
                yield f"{ref} .trace/runs/{run}/run.md"
    if expected:
        raise ValueError(f"{ref} missing trace runs: {sorted(expected)}")


@dataclass
class Pass:
    fire: str
    selected: list[Ref]
    since: dict[str, str]
    covered: dict[str, str] = field(default_factory=dict)
    child: str | None = None

    def task(self):
        return "\n".join(map(str, self.selected))


class Maintainer:
    """Trusted scripted runner. Only mount references the host selected."""

    def __init__(self, store, workers, trials):
        self.store = store
        self.workers = sorted(set(workers) - set(trials))
        self.batch = None

    def select(self, fire, watermark):
        # The host chooses the references. No store-wide session listing.
        selected = []
        for worker in self.workers:
            with self.store.open(worker, create=False) as ws:
                if ws.head != watermark.get(worker):
                    selected.append(ws.ref)
        self.batch = Pass(fire.id, selected, watermark)

    def pending(self, ctx):
        # Empty stdin skips the ask entirely, including the fork.
        ctx.stdout.write(self.batch.task())

    def run(self, session, task, *, budget, origin, allow_nothing):
        batch = self.batch
        if origin["fire"] != batch.fire or task != batch.task() or not allow_nothing:
            raise ValueError("unexpected delegation")
        batch.child = session
        citations = []
        with self.store.open(session, create=False) as child:
            for ref in batch.selected:
                since = batch.since.get(ref.session)
                citations.extend(inspect_worker(child, ref, since))
                batch.covered[ref.session] = ref.commit
        if not citations:
            return Answer("No index rebuilds.", status="nothing")
        return Answer("Consider sharing the document index.\n" + "\n".join(citations))


@contextmanager
def coordinator(store, workers, trials):
    """Host-driven clock. Process one due minute and decide before the next."""
    runner = Maintainer(store, workers, trials)
    with (
        store.open("coordinator", commands={"pending-traces": runner.pending}) as home,
        store.open("wiki") as wiki,
    ):
        home.files.write("cron/review.cron", SCHEDULE)
        calls = store.calls(home.session)
        state = {"watermark": {}, "proposals": []}
        if wiki.files.exists("passes.json"):
            state = json.loads(wiki.files.read("passes.json"))

        def open_for_fire(session, fire):
            if (
                session != home.session
                or fire.name != "review"
                or fire.command != COMMAND
            ):
                raise ValueError("unexpected schedule")
            runner.select(fire, state["watermark"])
            return nullcontext(scheduled_sessions(helper))

        def tick(accept):
            nonlocal due, state
            due += 60
            (future,) = clock.tick(now=due)
            result = future.result()
            batch = runner.batch
            if result.state != "ok" or not batch.child:
                return result
            answer = helper.result(batch.child)
            if answer.status not in ("answered", "nothing") or not accept(answer):
                return result

            # Commit the decision and its exact coverage together. A worker
            # might already have advanced beyond the state we just read.
            updated = {
                "watermark": state["watermark"] | batch.covered,
                "proposals": list(state["proposals"]),
            }
            if answer.status == "answered":
                updated["proposals"].append(answer.text)
            wiki.files.write("passes.json", json.dumps(updated))
            state = updated
            return result

        with (
            Sessions(home, runner, calls=calls, inbox=calls.inbox) as helper,
            closing(Scheduler(store, [home.session], open=open_for_fire)) as clock,
        ):
            # Start at the current UTC minute or resume the clock on this store.
            due = clock.registry.heartbeat(home.session) or int(time.time() // 60) * 60
            clock.tick(now=due)
            yield tick


def main():
    with Store(memory=True, traces={"neutral": NeutralTraces()}) as store:
        work(store, "trial", "held-out", "Rebuilt the index")
        work(store, "north", "first", "Found the invoice")
        work(store, "south", "first", "Found the contract")

        def accept(answer):
            print(answer.status, answer.text)
            return True

        with coordinator(store, ["north", "south", "trial"], ["trial"]) as tick:
            for step in ("new evidence", "unchanged", "proposal"):
                if step == "proposal":
                    for worker in ("north", "south"):
                        work(store, worker, "next", "Rebuilt the index")
                result = tick(accept)
                print(step, result.state, f"wake={result.wake}")


if __name__ == "__main__":
    main()
