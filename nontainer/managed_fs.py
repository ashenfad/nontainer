"""Workspace write policy for host-managed files. Store history stays ordinary."""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

_installing: ContextVar[object | None] = ContextVar(
    "managed_fs_installer", default=None
)


class ManagedFS:
    """Guard writes beneath mounts, including redirects and bulk operations.

    Each writer still goes through the caller's filesystem so sparse
    views, frozen workspaces and read-only executions keep their own guards.
    """

    def __init__(self, fs: Any, root: str, protected: Mapping[str, str]):
        self._fs = fs
        self._protected = {
            posixpath.join(root, path): detail for path, detail in protected.items()
        }

    def _check(self, path: str, *, ancestor: bool = False) -> None:
        if _installing.get() is self:
            return
        absolute = self._fs.resolve_path(path)
        for target in (absolute, self._fs.realpath(absolute)):
            for root, detail in self._protected.items():
                if (
                    target == root
                    or target.startswith(root + "/")
                    or (ancestor and root.startswith(target.rstrip("/") + "/"))
                ):
                    raise PermissionError(f"{path} is managed by {detail}")

    def open(self, path: str, mode: str = "r", **kwargs: Any) -> Any:
        if any(c in mode for c in "wax+"):
            self._check(path)
        return self._fs.open(path, mode, **kwargs)

    def write_many(self, files: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        for path in files:
            self._check(path)
        return self._fs.write_many(files, *args, **kwargs)

    def remove_many(self, paths: list[str], *args: Any, **kwargs: Any) -> Any:
        paths = list(paths)
        for path in paths:
            self._check(path, ancestor=True)
        return self._fs.remove_many(paths, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        method = getattr(self._fs, name)
        if name in {
            "write",
            "truncate",
            "touch",
            "chmod",
            "chown",
            "utime",
            "mkdir",
            "makedirs",
            "remove",
            "rmdir",
        }:

            def one(path: str, *args: Any, **kwargs: Any) -> Any:
                self._check(path, ancestor=name in ("remove", "rmdir"))
                return method(path, *args, **kwargs)

            return one
        if name in {"rename", "replace", "link", "symlink"}:

            def two(src: str, dst: str, *args: Any, **kwargs: Any) -> Any:
                self._check(dst, ancestor=True)
                source = (
                    posixpath.join(posixpath.dirname(self._fs.resolve_path(dst)), src)
                    if name == "symlink"
                    else src
                )
                self._check(source, ancestor=True)
                return method(src, dst, *args, **kwargs)

            return two
        return method
