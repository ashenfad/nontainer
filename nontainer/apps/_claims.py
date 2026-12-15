"""Exact claims in recording order. A block is a timestamp or [first, stride, count].

Only consecutive, evenly spaced decisions form a run. We cannot infer claims
from a schedule's current cadence, or assume that workers finish in order.
"""

from bisect import bisect_left
from collections.abc import Sequence
from math import floor
from operator import index


def _offset(first, due):
    # A rounded subtraction can look integral for two different fractions.
    # Require the same exact fraction so trimming a run can safely rebase it.
    # Keep the full span exactly representable as a float, including
    # across zero. Unusually large synthetic times stay as singletons.
    if abs(first) > 2**52 or abs(due) > 2**52:
        return None
    a, b = first.as_integer_ratio()
    c, d = due.as_integer_ratio()
    if b == d and a % b == c % d:
        return floor(due) - floor(first)
    return None


def append_claim(blocks, due):
    if blocks and isinstance(blocks[-1], list):
        first, step, count = blocks[-1]
        if _offset(first, due) == step * count:
            blocks[-1][2] += 1
            return
    elif len(blocks) >= 2 and not isinstance(blocks[-2], list):
        first, second = blocks[-2:]
        step = _offset(first, second)
        if step is not None and step > 0 and _offset(second, due) == step:
            blocks[-2:] = [[first, step, 3]]
            return
    blocks.append(due)


def compact(dues):
    blocks = []
    for due in dues:
        append_claim(blocks, due)
    return blocks


def _last(block):
    if isinstance(block, list):
        first, step, count = block
        return first + step * (count - 1)
    return block


def prune(blocks, now, retention, *, keep_latest):
    """Drop expired decisions in place. Return whether evidence was removed."""
    latest = max(map(_last, blocks), default=None) if keep_latest else None
    kept = []
    removed = False
    for block in blocks:
        if not isinstance(block, list):
            if block == latest or block + retention >= now:
                kept.append(block)
            else:
                removed = True
            continue

        first, step, count = block
        # Match due + retention >= now exactly, even at float boundaries.
        skip = bisect_left(
            range(count), now, key=lambda i: first + step * i + retention
        )
        if skip == count and _last(block) == latest:
            skip -= 1
        if skip < count:
            kept.append([first + step * skip, step, count - skip])
        removed |= skip > 0
    blocks[:] = kept
    return removed


class ClaimTimes(Sequence[float]):
    """Read-only nominal times. Only iteration and slicing expand runs."""

    def __init__(self, blocks):
        self._blocks = blocks

    def __eq__(self, other):
        # Snapshots of the same state should compare by value, even when
        # the same timestamps are split into different runs.
        if isinstance(other, ClaimTimes) and self._blocks == other._blocks:
            return True
        if not isinstance(other, (ClaimTimes, list)):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other))

    def __len__(self):
        return sum(b[2] if isinstance(b, list) else 1 for b in self._blocks)

    def __iter__(self):
        for block in self._blocks:
            if isinstance(block, list):
                first, step, count = block
                for i in range(count):
                    yield first + step * i
            else:
                yield block

    def __getitem__(self, position):
        if isinstance(position, slice):
            return list(self)[position]
        i = index(position)
        if i < 0:
            i += len(self)
        if i >= 0:
            for block in self._blocks:
                if isinstance(block, list):
                    first, step, count = block
                    if i < count:
                        return first + step * i
                    i -= count
                elif i == 0:
                    return block
                else:
                    i -= 1
        raise IndexError(position)

    def __contains__(self, due):
        for block in self._blocks:
            if isinstance(block, list):
                first, step, _ = block
                if isinstance(due, (int, float)) and first <= due <= _last(block):
                    offset = _offset(first, due)
                    if offset is not None and offset % step == 0:
                        return True
            elif due == block:
                return True
        return False
