"""What pandas looks up by a name in a string, held to the sandbox's rules.

sandtrap rewrites the source it is given so that attributes are checked, and
a name in a string isn't part of that. pandas looks two kinds of them up.

``DataFrame.query("a > @x.mean()")`` is code that pandas runs itself: it
takes ``@`` names from its caller's frame, reads attributes with a plain
``getattr`` and calls what it finds. So a query could use what the same words
outside it could not: a module some library imports, a private member, or,
with ``level=``, the host's own variables.

``df.agg("mean")`` names a method, as ``apply``, ``transform``, ``filter``
and ``pivot_table`` can, of a frame, a group or a window. So
``df.agg("to_hdf", ...)`` called what the preset excludes.

When sandboxed code is what asks, both are now read through the gate its own
code uses, and a query's names come only from sandboxed frames. Host code
that does the same, called from the sandbox or not, is left alone.
``DataFrame.eval`` and ``pandas.eval`` are excluded by the preset, but share
all of this, so they are covered however they are reached.
"""

from __future__ import annotations

import ast
import functools
import re
import sys
from types import FrameType
from typing import Any

#: What sandtrap names its attribute check, in a sandboxed frame's globals.
_GATE = "__st_getattr__"

#: Where pandas calls a method its caller named. These modules use
#: ``getattr`` for that and for public names of their own, and nothing else.
_BY_NAME = (
    "pandas.core.apply",
    "pandas.core.groupby.generic",
    "pandas.core.groupby.groupby",
)

#: Library code between the sandbox and pandas doesn't make it the host's.
_BETWEEN = ("pandas", "numpy", __name__)


def _asker() -> FrameType | None:
    """The sandboxed code that called pandas, or None when host code did."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        names = frame.f_globals
        if _GATE in names:
            return frame
        module = names.get("__name__") or ""
        if module != __name__ and module.partition(".")[0] not in _BETWEEN:
            return None
        frame = frame.f_back
    return None


def _read(asker: FrameType, owner: Any, name: str) -> Any:
    """An attribute, by the rules for the code that asks."""
    try:
        return asker.f_globals[_GATE](owner, name)
    except AttributeError as error:
        # the gate names its caller's line, which is the one above
        line = f"(line {asker.f_lineno})"
        message = re.sub(r"\(line \d+\)$", line, str(error))
        raise AttributeError(message) from None


def _getattr(owner: Any, name: str, *default: Any) -> Any:
    """``getattr``, for the modules in ``_BY_NAME``."""
    asker = _asker()
    if asker is None:
        return getattr(owner, name, *default)
    try:
        return _read(asker, owner, name)
    except AttributeError:
        if default:
            return default[0]
        raise


def _visible(frame: FrameType | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """A frame's globals and locals, as its own source could name them."""
    if frame is None or _GATE not in frame.f_globals:
        return {}, {}
    hidden = ("__builtins__", "__import__")
    globals_, locals_ = (
        {
            name: value
            for name, value in names.items()
            if not name.startswith("__st_") and name not in hidden
        }
        for names in (frame.f_globals, frame.f_locals)
    )
    return globals_, locals_


def _gate_names(real: Any, scope_type: type) -> Any:
    @functools.wraps(real)
    def ensure_scope(
        level: int, global_dict: Any = None, local_dict: Any = None, **kwargs: Any
    ) -> Any:
        if _asker() is None:
            return real(level + 1, global_dict, local_dict, **kwargs)
        if isinstance(local_dict, scope_type):
            # part of an expression, which has its names already
            return real(level + 1, global_dict or {}, local_dict, **kwargs)
        frame: FrameType | None = sys._getframe(1)
        for _ in range(level):
            frame = frame and frame.f_back
        globals_, locals_ = _visible(frame)
        return real(
            0,
            globals_ if global_dict is None else global_dict,
            locals_ if local_dict is None else local_dict,
            **kwargs,
        )

    ensure_scope._nontainer = True  # type: ignore[attr-defined]
    return ensure_scope


def _gate_attributes(real: Any) -> Any:
    @functools.wraps(real)
    def visit_Attribute(self: Any, node: ast.Attribute, **kwargs: Any) -> Any:
        asker = _asker()
        if asker is None:
            return real(self, node, **kwargs)
        # as pandas has it, but for the gate
        owner = self.visit(node.value)
        owner = owner.value if hasattr(owner, "value") else owner(self.env)
        try:
            value = _read(asker, owner, node.attr)
        except AttributeError:
            # ``datetime.datetime``, where the name is the class already
            if isinstance(node.value, ast.Name) and node.value.id == node.attr:
                return owner
            raise
        return self.term_type(self.env.add_tmp(value), self.env)

    visit_Attribute._nontainer = True  # type: ignore[attr-defined]
    return visit_Attribute


def _install() -> None:
    try:
        import pandas  # noqa: F401
        import pandas.core.groupby  # noqa: F401
        from pandas.core.computation import expr, scope
    except ImportError:  # pragma: no cover - the preset imports pandas first
        return
    # `pandas.core.computation.eval` as an attribute is the function
    evaluate = sys.modules["pandas.core.computation.eval"]
    if not getattr(evaluate.ensure_scope, "_nontainer", False):
        evaluate.ensure_scope = _gate_names(  # type: ignore[attr-defined]
            evaluate.ensure_scope, scope.Scope
        )
    visitor = expr.BaseExprVisitor
    if not getattr(visitor.visit_Attribute, "_nontainer", False):
        visitor.visit_Attribute = _gate_attributes(visitor.visit_Attribute)
    for name in _BY_NAME:
        sys.modules[name].getattr = _getattr  # type: ignore[attr-defined]


_install()
