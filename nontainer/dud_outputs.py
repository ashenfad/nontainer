"""Guest-side flattening of rich ``ui`` values, for dud's ``outputs_hook``.

This used to live inside dud, as ``dud/guest/ui.py``. dud 0.4.0 moved it
out: the guest no longer knows what a plotly figure is, nor that anyone
calls their output dict ``ui``. It offers every top-level binding to a
hook the host names, and drops the names the hook returns. So the
vocabulary (``ui``) and the formats (``.plotly.json``, ``.table.json``)
are nontainer's again, which is where they belong — they are this
layer's convention, and dud having known them meant dud knew about the
layer above it.

**Why a guest-side copy exists at all.** Most ``ui`` values cross the
wire as ordinary codec values and
:mod:`nontainer.adapters.render` materializes them host-side, which
keeps one authority for the shape rules. Four types cannot cross: a
plotly ``Figure``, a pandas ``DataFrame``, a matplotlib figure and a
PIL image are live objects, not data. On the ``subprocess`` rung that
is merely inconvenient; on a VM rung there is no shared address space
at all. So those four are serialized *here*, where the libraries and
the objects live, writing the same files the host would — and they
ride home as ordinary workspace writes.

Everything else is deliberately left alone. The host renderer has tiers
this does not (cards, html, image magic bytes, the json floor), and
duplicating them would be two implementations of one contract drifting
apart on someone else's schedule.

**The failure this replaced is worth recording**, because nothing
caught it: with no hook configured, a ``ui`` dict holding one
DataFrame is wholly unrepresentable, so dud drops the *entire binding*
— including the plain strings beside it. The observable symptom is
``namespace["ui"]`` coming back ``None``, which reads like the agent
never set it.

Detection is duck-typed by module name plus method, so this imports no
third-party library and costs nothing in an image that has none of
them.
"""

from __future__ import annotations

import io
import json
import os
import re
from typing import Any

from .artifacts import (
    ArtifactTooLarge,
    capped_bytes,
    check_plotly_floor,
    is_rich,
    renderer_failed_note,
    too_large_note,
)

#: Wire tag for "this value became a file at <workspace-relative path>".
#: Read by ``DudExecutor._map_result``, which is the only place that
#: knows how a guest path maps onto the host's workspace root.
_CLAIM = "__nt_artifact__"

#: Wire name for "these ``ui`` values did not render as intended", as
#: ``{artifact name: note}``. A binding of its own rather than a tag on
#: the values, because a ``ui`` value is agent-authored: any shape the
#: host reads a diagnosis out of is a shape agent data can wear, and an
#: agent that assigned one would have had a note of its own choosing
#: injected into what it reads as the harness speaking.
#:
#: Nothing the agent binds can reach this name. The guest runner drops
#: every underscore-prefixed binding BEFORE offering the rest to this
#: hook, and the hook writes the name afterwards, from notes it made
#: while inspecting the values itself.
_PROBLEMS = "__nt_ui_problems__"

#: Wire name for the directory the exec ended in, as the guest names it:
#: an ``os.chdir`` in the code moves the runner, which the host cannot
#: see. Written by this hook after the agent's bindings are dropped, as
#: ``_PROBLEMS`` is, so nothing the agent binds reaches it. The runner
#: calls the hook only for an exec that succeeded and bound something;
#: for any other, the host has no answer and reports where it started.
_CWD = "__nt_cwd__"

#: numpy dtype kind -> the column type the shell themes on. Mirrors
#: `render._COLUMN_KINDS`.
_COLUMN_KINDS = {
    "i": "number",
    "u": "number",
    "f": "number",
    "b": "boolean",
    "M": "datetime",
}


def flatten(harvest: dict, workspace: str) -> set[str]:
    """dud's ``outputs_hook``: serialize rich ``ui`` values to files.

    Receives *every* top-level binding (a shallow copy dud owns) and
    returns the names it fully consumed. Touches only ``ui``, and only
    the values in it that cannot cross the wire — a bare top-level
    DataFrame is the agent's variable, not a declared output, and
    turning it into an artifact would be this hook inventing a
    convention nobody asked for.

    Values that could not be rendered leave a note in ``_PROBLEMS``, a
    binding this hook adds beside ``ui``: the diagnoses travel on a
    channel of their own so that nothing an agent can assign is read as
    the harness explaining itself.

    Rebinds ``ui`` to the remainder rather than mutating it in place:
    the dict handed over is the agent's own object, and editing it
    would make a hook that raised halfway leave visible damage.
    """
    # The name is this hook's, whatever it held on the way in: the host
    # reads diagnoses from it and nothing else may speak through it.
    harvest.pop(_PROBLEMS, None)
    try:
        harvest[_CWD] = os.getcwd()
    except OSError:  # the directory was removed under the exec
        harvest.pop(_CWD, None)
    ui = harvest.get("ui")
    if not isinstance(ui, dict):
        return set()

    remaining: dict[Any, Any] = {}
    problems: dict[str, str] = {}
    consumed = False
    for raw_name, value in ui.items():
        name = _safe_name(raw_name)
        problem = None
        try:
            written, problem = _materialize(name, value, workspace)
        except Exception as exc:  # noqa: BLE001 - serializers raise anything
            # A value in the set whose serializer raised: the rule is a
            # problem note and NO file, from the same function the host
            # renderer uses for the same condition, because a file
            # holding an explanation and announced as an artifact tells
            # the agent its figure arrived.
            #
            # The NAME is still consumed. Handing the live object back
            # would recreate exactly the data loss this hook exists to
            # prevent: it is the thing dud cannot encode, so the whole
            # `ui` binding becomes unrepresentable and its plain
            # siblings vanish with it.
            problems[name] = renderer_failed_note(raw_name, value, exc)
            consumed = True
            continue
        if written is None:
            remaining[raw_name] = value
        else:
            # A CLAIM, not a removal. The name the agent chose is the
            # only place the artifact is identified, so dropping it lost
            # information the host had no way to recover. The executor
            # turns this into an `ArtifactPath` once it can resolve the
            # guest path against the host root; the relative form is
            # what keeps this module ignorant of a namespace it cannot
            # see. `ui` therefore stays fully representable and crosses
            # as data.
            remaining[raw_name] = {_CLAIM: written}
            if problem is not None:
                problems[name] = problem
            consumed = True

    if consumed:
        harvest["ui"] = remaining
    if problems:
        harvest[_PROBLEMS] = problems
    return set()


def _safe_name(raw_name: Any) -> str:
    """The filename for a ``ui`` key, sanitized exactly as the host
    renderer sanitizes it (``adapters/render.py``).

    Not cosmetic. A key like ``"sales chart"`` written verbatim
    produces a path with a space, and the artifacts note is parsed as
    ``([\\w.-]+) -> (/\\S+)`` — so the file would be written and
    consumed and then fail to display. A key containing ``/`` would
    additionally create a nested directory the adapter's flat ``ui``
    scan never looks in.

    And it has to be the *same* transform on both sides, or the same
    figure lands at two different paths depending on which rung
    produced it — which is the exact parity this module exists to keep.
    """
    return re.sub(r"[^\w.-]+", "-", str(raw_name)).strip("-.") or "artifact"


def _note(workspace: str, name: str, message: str) -> str | None:
    """Write a representable explanation in place of an artifact, for
    the one condition whose rule is a note IN the artifact slot: a
    value over the size cap, where the human sees why the figure is
    missing where the figure would have been.

    Returns None only if even this fails, where there is nothing better
    left to do than let the value cross and be dropped.
    """
    try:
        # `.txt`, matching what the host renderer writes for the same
        # condition. A `.json` here meant one rung produced kind "json"
        # and the other "text" for an identical failure.
        return _put(workspace, f"ui/{name}.txt", message.encode())
    except OSError:
        return None


def _put(workspace: str, relpath: str, data: bytes) -> str:
    full = os.path.join(workspace, relpath)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as f:
        f.write(data)
    return relpath


def _write(
    workspace: str, relpath: str, data: str | bytes, name: str, mod: str
) -> tuple[str | None, str | None]:
    """Write one artifact, or a note saying why it could not be.

    Over the cap the *note* is written in the artifact's place and the
    name is consumed: returning None here would leave a live object in
    ``ui``, which makes the whole binding unrepresentable and silently
    takes its representable siblings down with it.
    """
    try:
        data = capped_bytes(data)
    except ArtifactTooLarge as e:
        return _too_large(workspace, name, mod, e)
    return _put(workspace, relpath, data), None


def _too_large(
    workspace: str, name: str, mod: str, e: ArtifactTooLarge
) -> tuple[str | None, str | None]:
    # Same text the host renderer produces for the same condition, from
    # the same function -- two copies of this message drifted once
    # already.
    problem = too_large_note(name, e.size, mod, at_least=e.at_least)
    return _note(workspace, name, problem), problem


def _materialize(
    name: str, value: Any, workspace: str
) -> tuple[str | None, str | None]:
    """One rich value -> one ``ui/`` file. None if it can cross as data.

    Gated on the shared predicate rather than on these branches alone,
    so the set of types this claims cannot drift from the set the
    in-process path replaces.
    """
    if not is_rich(value):
        return None, None
    mod = type(value).__module__ or ""

    if mod.startswith("plotly") and hasattr(value, "to_json"):
        try:
            check_plotly_floor(value)  # before the encoder builds it
        except ArtifactTooLarge as e:
            return _too_large(workspace, name, mod, e)
        return _write(workspace, f"ui/{name}.plotly.json", value.to_json(), name, mod)

    if mod.startswith("pandas") and hasattr(value, "columns"):
        payload = json.loads(value.head(200).to_json(orient="split", date_format="iso"))
        payload["total"] = len(value)  # renderers say "showing N of total"
        kinds = _column_types(value)
        if kinds is not None:
            payload["columnTypes"] = kinds
        return _write(
            workspace, f"ui/{name}.table.json", json.dumps(payload), name, mod
        )

    if mod.startswith("matplotlib") and hasattr(value, "savefig"):
        buf = io.BytesIO()
        value.savefig(buf, format="png", bbox_inches="tight")
        return _write(workspace, f"ui/{name}.png", buf.getvalue(), name, mod)

    if mod.startswith("PIL") and hasattr(value, "save"):
        buf = io.BytesIO()
        value.save(buf, format="PNG")
        return _write(workspace, f"ui/{name}.png", buf.getvalue(), name, mod)

    return None, None  # representable: let it cross to the host renderer


def _column_types(frame: Any) -> list[str] | None:
    """Per-column kinds, or None if unreadable — metadata must never be
    the reason an artifact fails to render."""
    try:
        return [
            _COLUMN_KINDS.get(getattr(dt, "kind", ""), "string") for dt in frame.dtypes
        ]
    except Exception:  # noqa: BLE001 - pandas internals, best effort
        return None
