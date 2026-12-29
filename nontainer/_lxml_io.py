"""pandas' use of lxml, kept in the workspace.

lxml is optional to pandas. Where it is installed, some calls hand it a path,
and its C library (or an ``open`` it saved when it was imported) opens that on
the host's disk, beneath what sandtrap routes to the workspace:

- ``read_html(path)`` and ``read_xml(path, iterparse=...)`` read there. They
  get the open file in place of the path.
- openpyxl, behind ``to_excel``, writes each sheet to a temporary file by
  name. The rows landed on the host, and the workbook was saved without them.
  It gets the open file too.
- a stylesheet given to ``read_xml`` or ``to_xml`` is a program, whose
  ``exsl:document`` writes any file. It is refused.

Each asks ``monkeyfs.current_fs`` who is calling, as :mod:`nontainer._pandas_io`
does, and host code is left alone. That module imports this one.
"""

from __future__ import annotations

import builtins
import functools
import io
import os
from typing import Any

import monkeyfs

__all__: list[str] = []

_NO_STYLESHEET = (
    "an XML stylesheet is not available in the workspace: it can write files "
    "outside it. Reshape the table with pandas instead."
)


def _takes_literal_html() -> bool:
    import pandas

    return int(pandas.__version__.split(".")[0]) < 3


def _open_html(source: Any) -> Any:
    """The open file, or on pandas 2 the text itself: ``read_html`` took HTML
    as well as a path there, and parsed what it couldn't open."""
    try:
        return builtins.open(source, "rb")
    except (OSError, ValueError):
        if not _takes_literal_html():
            raise
        if isinstance(source, str) and "<" in source:
            return io.StringIO(source)
        if isinstance(source, bytes) and b"<" in source:
            return io.BytesIO(source)
        raise


def _is_path(value: Any) -> bool:
    return isinstance(value, (str, bytes, os.PathLike))


def _in_sandbox() -> bool:
    return monkeyfs.current_fs.get() is not None


def _html_from_file(real: Any) -> Any:
    @functools.wraps(real)
    def _build_doc(self: Any) -> Any:
        from pandas.io.common import is_url

        path = self.io
        # pandas opens a URL itself, and passes on what it opened
        if not (_in_sandbox() and _is_path(path)) or is_url(path):
            return real(self)
        with _open_html(path) as file:
            self.io = file
            try:
                return real(self)
            finally:
                self.io = path

    return _build_doc


def _iterparse_from_file(real: Any) -> Any:
    @functools.wraps(real)
    def _iterparse_nodes(self: Any, iterparse: Any) -> Any:
        if not _in_sandbox():
            return real(self, iterparse)
        opened = []

        def from_file(source: Any, *args: Any, **kwargs: Any) -> Any:
            if _is_path(source):
                source = builtins.open(source, "rb")
                opened.append(source)
            # pandas 3.1 asks for this too: lxml before 6.1 would put a file
            # that the document names where its entity stands
            kwargs["resolve_entities"] = "internal"
            return iterparse(source, *args, **kwargs)

        try:
            return real(self, from_file)
        finally:
            for file in opened:
                file.close()

    return _iterparse_nodes


def _refuse_stylesheet(real: Any) -> Any:
    @functools.wraps(real)
    def _transform_doc(self: Any) -> Any:
        if _in_sandbox():
            raise PermissionError(_NO_STYLESHEET)
        return real(self)

    return _transform_doc


def _sheet_to_file(real: Any) -> Any:
    @functools.wraps(real, updated=())
    def xmlfile(target: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_sandbox() and _is_path(target):
            target = builtins.open(target, "wb")
            kwargs["close"] = True
        return real(target, *args, **kwargs)

    return xmlfile


def _with_openpyxl_patched(real: Any) -> Any:
    """pandas imports openpyxl at the first workbook, which is slow enough
    to leave there."""

    @functools.wraps(real)
    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        try:
            import openpyxl.worksheet._writer as writer
        except ImportError:
            pass  # pandas says so better
        else:
            # without lxml it is et_xmlfile's, which calls Python's open()
            if getattr(writer.xmlfile, "__module__", "") == "lxml.etree":
                _wrap(writer, "xmlfile", _sheet_to_file)
        real(self, *args, **kwargs)

    return __init__


def _wrap(owner: Any, name: str, wrapper: Any) -> None:
    real = getattr(owner, name)
    if not getattr(real, "_nontainer", False):
        wrapped = wrapper(real)
        wrapped._nontainer = True
        setattr(owner, name, wrapped)


def _install() -> None:
    try:
        import pandas.io.excel._openpyxl as excel
        import pandas.io.formats.xml as to_xml
        import pandas.io.html as html
        import pandas.io.xml as xml
    except ImportError:  # pragma: no cover - the preset imports pandas first
        return
    _wrap(html._LxmlFrameParser, "_build_doc", _html_from_file)
    _wrap(xml._LxmlFrameParser, "_iterparse_nodes", _iterparse_from_file)
    _wrap(xml._LxmlFrameParser, "_transform_doc", _refuse_stylesheet)
    _wrap(to_xml.LxmlXMLFormatter, "_transform_doc", _refuse_stylesheet)
    _wrap(excel.OpenpyxlWriter, "__init__", _with_openpyxl_patched)
    _wrap(excel.OpenpyxlReader, "__init__", _with_openpyxl_patched)


_install()
