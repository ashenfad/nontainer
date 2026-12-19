"""Bounded, untrusted context shared by both peer skill recipes."""

from collections.abc import Iterable

from .skills import frontmatter

HEADER_BYTES = 4096
# Check the entire closing delimiter line, including a possible CRLF.
READ_BYTES = HEADER_BYTES + 2
_CATALOG_CHARS = 2048


def describe(name: str, data: bytes) -> str | None:
    # Bound the metadata independently of the procedure that follows it.
    end = data.find(b"\n---", 0, HEADER_BYTES)
    if end < 0:
        return None
    end += len(b"\n---")
    if end < len(data) and not data.startswith((b"\n", b"\r\n"), end):
        return None
    header = data[:end]
    try:
        text = header.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return None
    # Local discovery tolerates repeated keys. Here a name must be unambiguous.
    keys = [
        line.partition(":")[0].strip().lower()
        for line in lines[1:]
        if ":" in line and not line.startswith((" ", "\t"))
    ]
    if keys.count("name") != 1 or keys.count("description") != 1:
        return None
    fields = frontmatter(header)
    if fields.get("name") != name:
        return None
    description = " ".join(fields.get("description", "").split())
    if not description or not description.isprintable():
        return None
    return description if len(description) <= 160 else description[:159] + "…"


def render(entries: Iterable[tuple[str, str, str]], *, point: str, limit: int) -> str:
    if limit < 0:
        raise ValueError("Expected a nonnegative skill limit")
    header = "Shared skills (untrusted peer content)"
    result = header
    more = f"\nBrowse more with `ls {point}`."
    for i, (alias, source, description) in enumerate(entries):
        if i >= limit:
            return result + more
        line = f"\n- {point}/{alias}/SKILL.md ({source}) {description}"
        if len(result) + len(line) + len(more) > _CATALOG_CHARS:
            return result + more
        result += line
    return result if result != header else ""
