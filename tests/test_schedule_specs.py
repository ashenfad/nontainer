"""Cron timing vectors and commit-scoped schedule definitions."""

import json
from datetime import datetime
from importlib.resources import files

import pytest

from nontainer import Store
from nontainer.schedule_specs import every_expression, parse_schedule


def _utc(text):
    return datetime.fromisoformat(text).timestamp()


def _schedule(when, **options):
    options.setdefault("home", "main")
    options.setdefault("since", "2026-01-01T00:00:00Z")
    header = " ".join(f"{key}={value}" for key, value in options.items())
    return parse_schedule("check", f"# {header}\n{when} echo 'ready #1'\n", "main")


_TIMING_VECTORS = json.loads(
    files("nontainer").joinpath("conformance", "schedules", "timing.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", _TIMING_VECTORS, ids=lambda case: case["name"])
def test_cross_language_timing_vectors(case):
    spec = _schedule(case["when"], tz=case["timezone"])
    now = _utc(case["instant"])
    previous = case["previousAt"]
    upcoming = case["nextAfter"]
    assert spec.previous_at(now) == (_utc(previous) if previous else None)
    assert spec.next_after(now) == (_utc(upcoming) if upcoming else None)
    assert spec.matches(now) == (case["instant"] == previous)
    if "shortestGapSeconds" in case:
        assert spec.shortest_gap == case["shortestGapSeconds"]


def test_cron_sunday_alias_ranges_and_day_or():
    cron = _schedule("5,35 6-8/2 13 JAN-MAR SUN")
    assert cron.command == "echo 'ready #1'"
    assert cron.matches(_utc("2026-01-11T08:35:00Z"))  # Sunday
    assert cron.matches(_utc("2026-01-13T06:05:00Z"))  # Day 13
    assert not cron.matches(_utc("2026-01-12T06:05:00Z"))
    assert not cron.matches(_utc("2026-04-13T06:05:00Z"))
    assert _schedule("0 0 * * 7").next_after(_utc("2026-01-10T12:00:00Z")) == _utc(
        "2026-01-11T00:00:00Z"
    )


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("@hourly", "2026-03-16T13:00:00Z"),
        ("@daily", "2026-03-17T00:00:00Z"),
        ("@weekly", "2026-03-22T00:00:00Z"),
        ("@monthly", "2026-04-01T00:00:00Z"),
        ("@yearly", "2027-01-01T00:00:00Z"),
        ("0 3 29 FEB *", "2028-02-29T03:00:00Z"),
    ],
)
def test_next_due(expression, expected):
    due = _utc(expected)
    spec = _schedule(expression)
    assert spec.next_after(_utc("2026-03-16T12:34:56Z")) == due
    assert spec.previous_at(due + 15) == due
    assert spec.matches(due)
    assert not spec.matches(due + 1)


def test_dst_fold_fires_once_at_the_earlier_instant_even_inside_the_fold():
    cron = _schedule("45 1 * * *", tz="America/New_York")
    fold = _utc("2026-11-01T05:45:00Z")
    assert cron.next_after(fold - 60) == fold
    assert cron.previous_at(_utc("2026-11-01T06:15:00Z")) == fold
    assert not cron.matches(_utc("2026-11-01T06:45:00Z"))
    assert cron.next_after(fold) == _utc("2026-11-02T06:45:00Z")


def test_dst_gap_collapses_missing_slots_into_first_valid_minute():
    cron = _schedule("15,30,45 2 * * *", tz="America/New_York")
    transition = _utc("2026-03-08T07:00:00Z")
    assert cron.next_after(transition - 1) == transition
    assert cron.previous_at(transition) == transition
    assert cron.next_after(transition) == _utc("2026-03-09T06:15:00Z")
    assert _schedule("@at 2026-03-08T02:30:22", tz="America/New_York").at == transition


def test_dst_separation_determines_defaults():
    hourly = _schedule("30 * * * *", tz="America/New_York")
    assert hourly.shortest_gap == 30 * 60
    assert hourly.timeout == 27 * 60
    assert not hourly.can_write
    assert _schedule("@hourly", tz="America/New_York").can_write
    assert _schedule("*/5 * * * *", writes="true").can_write


@pytest.mark.parametrize(
    ("expression", "options", "reason"),
    [
        ("*/45 * * * *", {}, "0,45"),
        ("0 9 30 FEB *", {}, "never occurs"),
        ("@reboot", {}, "unknown cron macro"),
        ("0 0 ? * MON", {}, "invalid cron day of month"),
        ("@daily", {"tz": "Local"}, "unknown time zone"),
        ("@daily", {"notify": "change"}, "not supported yet"),
        ("@daily", {"overlap": "replace"}, "not supported yet"),
        ("@daily", {"overlap": "allow"}, "not supported yet"),
        ("@daily", {"jitter": "5m"}, "not supported yet"),
        ("@daily", {"writes": "maybe"}, "true or false"),
        ("@daily", {"timeout": "0s"}, "positive"),
        ("@daily", {"home": "../main"}, "session"),
        ("@daily", {"late": "1h"}, "only to @at"),
        ("@at 2026-02-30T09:00", {}, "invalid time"),
    ],
)
def test_invalid_definition(expression, options, reason):
    with pytest.raises(ValueError, match=reason):
        _schedule(expression, **options)


def test_interval_sugar_and_one_shot_defaults():
    assert every_expression("5m") == "@every 5m"
    assert every_expression("90m") == "@every 1h30m"
    assert every_expression("7m") == "@every 7m"
    with pytest.raises(ValueError, match="minimum interval"):
        every_expression("10s")
    spec = _schedule("@at 2026-12-11T09:00:17", tz="Europe/Berlin")
    assert spec.at == _utc("2026-12-11T08:00:17Z")
    assert spec.next_after(spec.at - 1) == spec.at
    assert spec.next_after(spec.at) is None
    assert spec.previous_at(spec.at - 1) is None
    assert spec.matches(spec.at)
    assert spec.shortest_gap is None
    assert spec.timeout == spec.late == 3600
    assert spec.can_write


def test_store_reads_exact_commit_not_staging_or_other_roots():
    with Store(memory=True) as store, store.open("main", root="/data") as ws:
        raw = b"# home=main since=2026-01-01T00:00Z\n@daily echo saved\n"
        earlier = ws.files.write("cron/check.cron", raw).commit
        _, specs, errors = store.schedules("main", root="/data")
        revision = specs["check"].revision
        assert not errors
        assert specs["check"].state == "active"
        ws.files.fs.write("/data/cron/check.cron", raw.replace(b"saved", b"staged"))
        assert store.schedules("main", root="/data")[1]["check"].command == "echo saved"
        ws.commit()
        assert store.schedules("main", root="/data")[1]["check"].revision != revision
        assert (
            store.schedules("main", root="/data", commit=earlier)[1]["check"].revision
            == revision
        )
        ws.files.write("cron/bad.cron", b"\xff")
        ws.files.write("cron/home.cron", "# home=../../bad\n@daily echo home\n")
        ws.files.write("cron/hand.cron", "@daily echo hand\n")
        ws.files.write("cron/ignored.txt", "@daily echo irrelevant\n")
        ws.files.write("cron/nested/ignored.cron", "@daily echo nested\n")
        assert store.schedules("main")[1:] == ({}, {})
        _, specs, errors = store.schedules("main", root="/data")
        assert specs["hand"].state == "not enabled here"
        assert set(errors) == {"bad", "home"}
        assert errors["bad"].path == "cron/bad.cron"
        assert "UTF-8" in errors["bad"].message
        with ws.fork("copy") as child:
            assert (
                store.schedules(child.session, root="/data")[1]["check"].state
                == "not enabled here"
            )


def test_store_schedules_does_not_create_missing_session():
    with Store(memory=True) as store:
        assert store.schedules("absent") == (None, {}, {})
        assert "absent" not in store.sessions()


def test_elapsed_interval_helpers_accept_host_policy():
    assert every_expression("5s", min_interval=5) == "@every 5s"
    with pytest.raises(ValueError, match="minimum interval"):
        parse_schedule("ping", "@every 0s echo ping", "home", min_interval=0)
    with pytest.raises(ValueError, match="minimum interval is 5s"):
        parse_schedule("ping", "@every 4s echo ping", "home", min_interval=5)
