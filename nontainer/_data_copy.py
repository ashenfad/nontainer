"""The data-only subset of copy exposed by the default Python preset.

The host copy module can call user-defined copy and serialization hooks.
Build ordinary containers directly, using exact type checks throughout.
"""

from typing import Any

_ATOMS = (type(None), bool, int, float, complex, str, bytes, range)


def copy(x: Any) -> Any:
    """Shallow copy a built-in value, retaining references to its elements."""
    kind = type(x)
    if any(kind is t for t in _ATOMS) or kind is tuple or kind is frozenset:
        return x
    if kind is list or kind is dict or kind is set or kind is bytearray:
        return x.copy()
    raise TypeError("copy supports only built-in data")


def deepcopy(x: Any) -> Any:
    """Copy a graph of built-in values, preserving aliases and cycles."""
    memo: dict[int, Any] = {}

    def clone(value: Any) -> Any:
        kind = type(value)
        if any(kind is t for t in _ATOMS):
            return value
        key = id(value)
        if key in memo:
            return memo[key]
        if kind is list:
            items: list[Any] = []
            memo[key] = items
            items.extend(clone(item) for item in value)
        elif kind is dict:
            mapping: dict[Any, Any] = {}
            memo[key] = mapping
            for k, v in value.items():
                mapping[clone(k)] = clone(v)
        elif kind is tuple:
            parts = tuple(clone(item) for item in value)
            # A mutable child can point back to this tuple. In that case
            # the inner traversal already constructed its unique copy.
            memo.setdefault(key, parts)
        elif kind is set or kind is frozenset:
            memo[key] = kind(clone(item) for item in value)
        elif kind is bytearray:
            memo[key] = value.copy()
        else:
            raise TypeError("deepcopy supports only built-in data")
        return memo[key]

    return clone(x)
