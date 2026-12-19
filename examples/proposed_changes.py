"""One possible host recipe. Run python -m examples.proposed_changes.

A single coordinator owns the proposal tags and serializes decisions.
Use within one trusted store. No Commons, scheduler or model required.
"""

from nontainer import Ref, Store
from nontainer.recipes import preview
from nontainer.recipes.proposals import accept, close, notify, offer, pending, review
from nontainer.sessions import Sessions


def adjacent_slots(ws):
    return ws.run_python(
        "from slots import available\nassert available(9, 9) and not available(10, 9)"
    )


class Repair:
    """Scripted substitute for an agent with no live business resources."""

    def __init__(self, store):
        self.store = store

    def run(self, session, task, *, budget=None):
        with self.store.open(session, create=False) as child:
            child.files.write(
                "slots.py", "def available(end, start): return end <= start\n"
            )
            child.files.write(
                "tests/test_slots.py",
                "from slots import available\ndef test_adjacent(): assert available(9, 9)\n",
            )
            child.index.commit("Allow back-to-back bookings")
        return "Two bookings can meet at the same minute. Includes a boundary test."


def main():
    with Store(memory=True) as store, store.open("calendar") as owner:
        owner.files.write("slots.py", "def available(end, start): return end < start\n")
        owner.index.commit("Check slot availability")
        with store.resolve(owner.ref) as before:
            if "AssertionError" not in (adjacent_slots(before).error or ""):
                raise ValueError("Expected a failing boundary check on the original")
        base = owner.ref
        with (
            store.open("reviewer") as reviewer,
            Sessions(reviewer, Repair(store), inbox=reviewer.inbox()) as jobs,
        ):
            answer = jobs.ask(
                "Fix adjacent slots", fork_from=str(base), inherit="fresh", wait=True
            )
            if answer.status != "answered" or not answer.ref or answer.uncommitted:
                raise ValueError("No committed answer")
            item = offer(store, base, Ref.parse(answer.ref), answer.text)
            notify(store, item)
            jobs.calls.sweep(idle=0, min_age=0)
            print("Delegate retained?", store.exists(answer.branch))

        owner.files.write("notes.md", "New work since the review started.")
        owner.index.commit("Keep iterating")
        [item] = pending(store, owner.session)
        check = review(owner, item)
        print(item.summary, [f.path for f in check.changes.files])
        # Exercise the combined tree with an independent owner check.
        with preview(store, check.target, check.changes) as trial:
            test = adjacent_slots(trial)
            if test.error:
                raise ValueError(test.error)
            print("Checked adjacent and overlapping bookings")
        # Scripted owner decision. A UI or an agent could review the snapshots.
        commit = accept(owner, check)
        print("Accepted", commit, "alongside", owner.files.read("notes.md"))
        close(store, item, inbox=owner.inbox())


if __name__ == "__main__":
    main()
