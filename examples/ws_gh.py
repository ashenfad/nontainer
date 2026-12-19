"""Offline overnight reviewer. Run python -m examples.ws_gh."""

from contextlib import closing, nullcontext
from datetime import datetime, timezone

from nontainer import EnvironmentRunner, Profile, Store
from nontainer.adapters.tools import Toolset
from nontainer.apps import enable_apps
from nontainer.recipes import Forge
from nontainer.scheduler import Scheduler
from nontainer.sessions import Sessions

from .proposed_changes import Repair


def run(tools, command):
    print("$", command)
    out = tools.terminal(command)
    if out.is_error:
        raise RuntimeError(out.text)
    print(out.text)


def wake_reviewer(store, reviewer):
    """Advance a simulated clock to the nightly review. Only wake the reviewer."""
    reviewer.files.write(
        "cron/review.cron",
        "# home=reviewer since=2020-01-01T00:00:00Z\n"
        "0 2 * * * ws-wake 'Review calendar for regressions'\n",
    )
    reviewer.commit()
    due = datetime(2025, 1, 2, 2, tzinfo=timezone.utc).timestamp()
    with closing(
        Scheduler(
            store, [reviewer.session], open=lambda session, fire: nullcontext(reviewer)
        )
    ) as clock:
        clock.tick(now=due - 60)
        (future,) = clock.tick(now=due)
        if not future.result().wake:
            raise RuntimeError("Expected a nightly review")


def main():
    with (
        Store(memory=True) as store,
        store.open("reviewer", mounts=Forge.skill_mounts()) as reviewer,
        store.open("calendar", mounts=Forge.skill_mounts()) as owner,
        Sessions(
            reviewer,
            Repair(store),
            calls=store.calls(reviewer.session),
            inbox=reviewer.inbox(),
        ) as jobs,
    ):
        owner.files.write("slots.py", "def available(end, start): return end < start\n")
        owner.index.commit("Calendar v1")
        owner.files.write(
            "tests/test_calendar.py",
            "from slots import available\n"
            "def test_overlap(): assert not available(10, 9)\n",
        )
        owner.index.commit("Add boundary coverage")
        runner = EnvironmentRunner(
            profile=lambda ctx: Profile() if ctx.target == "calendar" else None,
            configure=enable_apps,
        )
        runner.register(reviewer)
        forge = Forge(
            store,
            sessions=["reviewer", "calendar"],
            check=runner.check("ws-pytest", "-q"),
        )
        forge.register(reviewer, calls=jobs.calls)
        forge.register(owner, merge=True, pr_run=True)
        night = Toolset(
            reviewer, sessions=jobs, sessions_interface="terminal", schedules=False
        )
        day = Toolset(owner, schedules=False)
        wake_reviewer(store, reviewer)
        with reviewer.turn("audit", inbox=reviewer.inbox()) as turn:
            print(turn.opening())
            run(night, "ws-env run --from calendar ws-pytest -q")
            run(
                night,
                """ws-env run --from calendar python -c 'from slots import available; print(available(9, 9))'""",
            )
            run(
                night,
                'ws-gh issue create -R calendar -t "Back-to-back bookings rejected" -b "Try available(9, 9)"',
            )
            run(
                night,
                'ws-sessions ask --name fix --fork-from calendar --inherit fresh --wait "Fix adjacent slots and add a test"',
            )
            run(
                night,
                'ws-gh pr create --base calendar --head fix -t "Allow adjacent slots" -b "Fix for #1"',
            )
            run(night, "ws-gh pr checks 2 -R calendar")
            turn.end("completed")

        jobs.calls.sweep(idle=0, min_age=0)
        print("Delegate retained?", store.exists("reviewer.fix"))
        owner.files.write("notes.md", "Work continued overnight")
        owner.index.commit("Independent change")
        with owner.turn("review", inbox=owner.inbox()) as turn:
            print(turn.opening(woken=False))
            for cmd in (
                "issue view 1",
                "pr list",
                "pr view 2",
                "pr diff 2",
                "pr checks 2",
                "pr run 2 -- python -c 'from slots import available; assert available(9, 10) and not available(10, 9)'",
                'pr comment 2 -b "Verified adjacent and overlapping bookings"',
                "pr merge 2",
                'pr comment 2 -b "The independent probe also covered a gap between bookings."',
                "issue close 1",
            ):
                run(day, "ws-gh " + cmd)
            turn.end("completed")
        print(owner.files.read("slots.py"), owner.files.read("notes.md"))


if __name__ == "__main__":
    main()
