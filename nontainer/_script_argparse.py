"""Script-only argparse surface. Never expose the stdlib parser or its actions."""

from __future__ import annotations

import argparse
import posixpath
import sys
from typing import Any

from sandtrap import current_sys


def _script():
    script = current_sys()
    if script is None:
        raise RuntimeError("argparse needs a script (use terminal python)")
    return script


class _Parser(argparse.ArgumentParser):
    """Keep even implicit --help and error paths inside the current execution."""

    def print_help(self, file=None):
        _script().stdout.write(self.format_help())

    def error(self, message):
        self.exit(2, f"{self.format_usage()}{self.prog}: error: {message}\n")

    def exit(self, status=0, message=None):
        script = _script()
        if message:
            script.stderr.write(message)
        script.exit(status)


class ArgumentParser:
    """Common flags and positionals without file expansion or custom actions."""

    __slots__ = ("_parser",)

    def __init__(
        self,
        prog=None,
        usage=None,
        description=None,
        epilog=None,
        *,
        add_help=True,
        allow_abbrev=True,
    ):
        argv = list(_script().argv)
        if prog is None:
            prog = posixpath.basename(argv[0] if argv else "")
        # Explicit program and width avoid consulting the host command and tty.
        self._parser = _Parser(
            prog=prog,
            usage=usage,
            description=description,
            epilog=epilog,
            add_help=add_help,
            allow_abbrev=allow_abbrev,
            formatter_class=lambda prog: argparse.HelpFormatter(prog, width=80),
            **({"color": False} if sys.version_info >= (3, 14) else {}),
        )

    def add_argument(self, *names: str, **kwargs: Any) -> None:
        # A callable action would receive the real parser. Neither an action
        # nor an argument group may escape through the return value either.
        action = kwargs.get("action", "store")
        if type(action) is not str or action not in {
            "store",
            "store_const",
            "store_true",
            "store_false",
            "append",
            "append_const",
            "count",
            "extend",
            "help",
        }:
            raise ValueError("unsupported argument action")
        if "deprecated" in kwargs:
            raise TypeError("deprecated argument warnings are unavailable")
        self._parser.add_argument(*names, **kwargs)

    def parse_args(self, args=None):
        # None has a special meaning to argparse (read the host's argv).
        values = list(_script().argv)[1:] if args is None else list(args)
        return self._parser.parse_args(values)

    def format_help(self):
        return self._parser.format_help()

    def format_usage(self):
        return self._parser.format_usage()

    def print_help(self):
        self._parser.print_help()

    def print_usage(self):
        _script().stdout.write(self.format_usage())

    def error(self, message):
        self._parser.error(message)

    def exit(self, status=0, message=None):
        self._parser.exit(status, message)
