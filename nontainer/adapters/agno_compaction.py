"""Compaction for agno (``[agno]`` extra, agno 2.5 or later).

Wire it as the agent's compression manager::

    from nontainer.compaction import Policy
    from nontainer.adapters.agno_compaction import CompactingCompression

    agent = Agent(
        ...,
        db=db,
        add_history_to_context=True,
        num_history_runs=sys.maxsize,     # every earlier run; agno's default is 3
        compression_manager=CompactingCompression(ws, Policy(budget=150_000)),
    )

agno calls a compression manager before every model call with the
full list of messages that call will send. This one never compresses
a tool result. It splices the fold in force over the earlier runs'
messages, and when the request is still over budget it folds every
earlier run into a new summary first. docs/compaction.md is the design;
``nontainer.compaction`` is the harness-neutral half.

What it relies on, pinned by tests/test_agno_compaction_seam.py:

- the list is the request's own, and an edit made to it in place is
  what the model is sent, for the rest of the run;
- earlier runs arrive as copies flagged ``from_history``, which agno
  leaves out of the run it stores. That is only so while the agent's
  ``store_history_messages`` is off, its default, so the summary pair
  also carries ids marked as compaction's, and nontainer's session dbs
  drop marked messages from a run before writing it;
- every assistant message carries the input tokens of the call that
  produced it, history copies included, which is how a request is
  measured without a tokenizer.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any, Optional

try:
    _agno_version = version("agno")
except PackageNotFoundError:  # pragma: no cover - an unpackaged agno
    _agno_version = "unknown"

# Gated on what the adapter uses rather than on agno's major version: agno
# 2.x releases with a compression manager run it as 3.x does (#193). The
# behaviour behind these names is what tests/test_agno_compaction_seam.py
# pins, on the agno versions CI runs. One difference no name shows: agno
# 2.4 has every hook, but the summary the adapter splices into a request
# reaches the run it stores, so 2.5 is the floor as well.
_FLOOR = (2, 5)
_HOOKS = ("should_compress", "ashould_compress", "compress", "acompress")
try:
    from agno.compression.manager import CompressionManager
    from agno.models.message import Message
except ImportError as exc:
    raise ImportError(
        f"nontainer.adapters.agno_compaction needs an agno with a compression "
        f"manager (agno.compression.manager; installed: agno {_agno_version}). "
        "Upgrade agno."
    ) from exc
_missing = [h for h in _HOOKS if not callable(getattr(CompressionManager, h, None))]
if "from_history" not in getattr(Message, "model_fields", {}):
    _missing.append("Message.from_history")
if _missing:
    raise ImportError(
        f"nontainer.adapters.agno_compaction needs agno's compression manager "
        f"hooks, which agno {_agno_version} lacks: {', '.join(_missing)}. "
        "Upgrade agno."
    )


def _release(text: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(part) for part in text.split(".")[:2])
    except ValueError:  # an unpackaged or local agno: the hooks decided
        return None


if (_seen := _release(_agno_version)) is not None and _seen < _FLOOR:
    raise ImportError(
        f"nontainer.adapters.agno_compaction needs agno 2.5 or later "
        f"(installed: {_agno_version}): before 2.5, the summary compaction "
        "splices into a request is stored with the run."
    )

from ..compaction import (  # noqa: E402
    ACK,
    MARK,
    Fold,
    Item,
    Policy,
    chunks,
    estimate_tokens,
    folds,
    in_force,
    is_ours,
    record,
    reduce,
    summary_message,
    summary_request,
    transcript,
)

if TYPE_CHECKING:
    from ..workspace import Workspace

log = logging.getLogger(__name__)

__all__ = ["CompactingCompression"]

_SUMMARY_ID = MARK + "summary:"
_ACK_ID = MARK + "ack:"

#: The least one image is taken to cost in a request, in tokens: about
#: the most Claude charges for one (it scales an image down to fit, and
#: charges by area), and what an image of a size its bytes don't give is
#: taken at. Text alone would leave every screenshot sent since the last
#: reported call out of the request's size.
IMAGE_TOKENS = 1_600

#: Gemini tiles an image past 384 pixels into squares of this side, at
#: ``_GEMINI_TILE_TOKENS`` each: for a large screenshot (an ``hd`` or a
#: sized viewport) more than Claude's most.
_GEMINI_TILE = 768
_GEMINI_TILE_TOKENS = 258


class CompactingCompression(CompressionManager):
    """agno's compression manager, used to fold earlier runs.

    ``on_fold`` is called with each new ``Fold`` once it is recorded,
    which is the embedder's moment to show it (the studio puts a marker
    in the transcript).

    ``summary_model``, when given, writes summaries instead of the
    agent's own model. It is sent the conversation as a transcript, so
    it never benefits from the prompt cache the agent's model already
    holds; the default, the agent's own model sent the same messages
    and the same tools, usually costs less for a long history.
    """

    def __init__(
        self,
        ws: Workspace,
        policy: Policy,
        *,
        on_fold: Callable[[Fold], Any] | None = None,
        summary_model: Any = None,
    ) -> None:
        # True is agno's gate: it calls a manager only when this is
        # set. Nothing here compresses a tool result.
        super().__init__(compress_tool_results=True, compress_token_limit=policy.budget)
        self.ws = ws
        self.policy = policy
        self.on_fold = on_fold
        self.summary_model = summary_model
        self._tools: Any = None
        self._agent_model: Any = None

    # -- agno's calls --------------------------------------------------------

    def should_compress(
        self,
        messages: list[Message],
        tools: Optional[list] = None,
        model: Any = None,
        response_format: Any = None,
    ) -> bool:
        # `compress` is not handed the tools or the model, and the
        # summary request needs both to match the agent's own.
        self._tools = tools
        self._agent_model = model or self.model
        return any(m.from_history and m.role != "system" for m in messages)

    async def ashould_compress(
        self,
        messages: list[Message],
        tools: Optional[list] = None,
        model: Any = None,
        response_format: Any = None,
    ) -> bool:
        return self.should_compress(messages, tools, model, response_format)

    def compress(self, messages: list[Message], run_metrics: Any = None) -> None:
        try:
            self._compact(messages)
        except Exception:  # never fail the agent's own call over this
            log.exception("compaction failed; sending the request uncompacted")

    async def acompress(self, messages: list[Message], run_metrics: Any = None) -> None:
        # One implementation: the summary call goes through the model's
        # sync path in a worker thread, so the server's loop keeps
        # moving while it runs. The list is not touched by anything
        # else meanwhile; the run is waiting on this call. Recording a
        # fold takes the workspace lock from that thread, as the
        # workspace's own tools do from theirs, so the caller must not
        # hold it across a run (it could not run a tool either).
        await asyncio.to_thread(self.compress, messages, run_metrics)

    # -- the work ------------------------------------------------------------

    def _compact(self, messages: list[Message]) -> None:
        tokens = _measure(messages, self._tools, self._agent_model or self.model)
        before = _size(messages)
        self._apply(messages)
        tokens -= before - _size(messages)
        if not self.policy.due(tokens):
            return
        span = _history(messages)
        if not any(not is_ours(messages[i].id) for i in span):
            return  # the run in progress alone is over budget; see the docs
        self._fold(messages, span, tokens)

    def _apply(self, messages: list[Message]) -> None:
        """Splice the fold in force over the messages it covers.

        Applying is idempotent. The list persists across a run's calls,
        so the pair spliced in before the first is still there before
        the second; its id names the anchor of the fold it stands for,
        and a fold already applied is left alone.
        """
        span = _history(messages)
        if not span:
            return
        applied = _applied_anchor(messages, span)
        present = {messages[i].id for i in span if not is_ours(messages[i].id)}
        if applied is not None:
            present.add(applied)
        fold = in_force(folds(self.ws), present)
        if fold is None or fold.through == applied:
            return
        end = next(i for i in span if messages[i].id == fold.through)
        messages[span[0] : end + 1] = _pair(fold)

    def _fold(self, messages: list[Message], span: list[int], tokens: int) -> None:
        """Fold every earlier run into a new summary, record it, and
        splice it in."""
        start, end = span[0], span[-1]
        while is_ours(messages[end].id):
            end -= 1
        through = messages[end].id
        if not through:
            return  # nothing to anchor to; leave the request as it is
        prefix = messages[: end + 1]
        summary, wrote = self._summarize(prefix)
        if not summary:
            return
        # every turn the summary covers: those folded now, plus those the
        # summary it replaces already covered
        covered = [m for m in messages[start : end + 1] if not is_ours(m.id)]
        applied = _applied_anchor(messages, span)
        earlier = next(
            (f.runs for f in reversed(folds(self.ws)) if f.through == applied), 0
        )
        fold = Fold(
            through=through,
            summary=summary,
            runs=earlier + sum(1 for m in covered if m.role == "user"),
            tokens_before=tokens,
            model=wrote,
        )
        pair = _pair(fold)
        after = tokens - _size(messages[start : end + 1]) + _size(pair)
        fold = Fold(**{**fold.to_dict(), "tokens_after": max(after, 0)})
        record(self.ws, fold)
        messages[start : end + 1] = _pair(fold)
        if self.on_fold is not None:
            try:
                self.on_fold(fold)
            except Exception:
                log.exception("on_fold raised; the fold stands")

    def _summarize(self, prefix: list[Message]) -> tuple[str, str]:
        """The summary of ``prefix``, and the name of the model that
        wrote it; an empty summary when none could be written."""
        model = self._agent_model or self.model
        if self.summary_model is None and model is not None:
            request = list(prefix) + [Message(role="user", content=summary_request())]
            needed = _measure(prefix, self._tools, model) + estimate_tokens(
                summary_request()
            )
            if self.policy.fits(needed):
                try:
                    reply = model.response(
                        request, tools=self._tools, tool_choice="none"
                    )
                    text = _text(reply)
                    if text:
                        return text, _name(model)
                except Exception as exc:
                    log.warning(
                        "summary request failed (%s); summarising a reduced history",
                        exc,
                    )
        writer = self.summary_model or model
        if writer is None:
            return "", ""
        return self._summarize_reduced(prefix, writer), _name(writer)

    def _summarize_reduced(self, prefix: list[Message], writer: Any) -> str:
        """The fallback: the history as a transcript with tool output cut
        down, and in chunks when even that is too large, each folded
        into the summary so far."""
        items = reduce(_items(prefix))
        room = (self.policy.window or self.policy.budget) // 2
        parts = chunks(items, room)
        summary: str | None = None
        for n, part in enumerate(parts, 1):
            label = None if len(parts) == 1 else f"part {n} of {len(parts)}"
            text = summary_request(transcript(part), prior=summary, part=label)
            try:
                reply = writer.response([Message(role="user", content=text)])
            except Exception as exc:
                log.warning("reduced summary failed (%s); not folding", exc)
                return ""
            summary = _text(reply) or summary
        return summary or ""


# -- helpers -----------------------------------------------------------------------


def _history(messages: list[Message]) -> list[int]:
    """Indexes of the earlier runs' messages, compaction's own pair
    included: what a fold may cover."""
    return [i for i, m in enumerate(messages) if m.from_history and m.role != "system"]


def _applied_anchor(messages: list[Message], span: list[int]) -> str | None:
    for i in span:
        mid = messages[i].id
        if isinstance(mid, str) and mid.startswith(_SUMMARY_ID):
            return mid[len(_SUMMARY_ID) :]
    return None


def _pair(fold: Fold) -> list[Message]:
    return [
        Message(
            role="user",
            content=summary_message(fold.summary),
            from_history=True,
            id=_SUMMARY_ID + fold.through,
        ),
        Message(
            role="assistant", content=ACK, from_history=True, id=_ACK_ID + fold.through
        ),
    ]


def _content(message: Message) -> str:
    parts = [] if message.content is None else [str(message.content)]
    for call in message.tool_calls or []:
        parts.append(json.dumps(call, default=str))
    return "\n".join(parts)


def _size(messages: list[Message]) -> int:
    return sum(
        estimate_tokens(_content(m))
        + 4
        + sum(image_tokens(image) for image in m.images or ())
        for m in messages
    )


def image_size(data: bytes) -> tuple[int, int] | None:
    """An image's width and height, from its header: PNG, GIF, JPEG or
    WebP; ``None`` for anything else, or a header cut short."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8 ":
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            return width, int.from_bytes(data[28:30], "little") & 0x3FFF
        if kind == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if kind == b"VP8X":
            width = int.from_bytes(data[24:27], "little") + 1
            return width, int.from_bytes(data[27:30], "little") + 1
        return None
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 <= len(data) and data[i] == 0xFF:
            marker = data[i + 1]
            if marker == 0xFF:  # fill byte
                i += 1
                continue
            if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # no length
                i += 2
                continue
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height = int.from_bytes(data[i + 5 : i + 7], "big")
                return int.from_bytes(data[i + 7 : i + 9], "big"), height
            i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
        return None
    return None


def image_tokens(image: Any) -> int:
    """What an agno ``Image`` is taken to cost in a request: the more of
    Claude's most and Gemini's tiles for its size, read from its bytes
    (:func:`image_size`). OpenAI's tile models charge
    less; its patch models (the mini and nano ones) somewhat more for a
    large image. One held as a URL or a path counts as Claude's most."""
    content = getattr(image, "content", None)
    size = image_size(content) if isinstance(content, (bytes, bytearray)) else None
    if size is None:
        return IMAGE_TOKENS
    width, height = size
    tiles = -(-width // _GEMINI_TILE) * -(-height // _GEMINI_TILE)
    return max(IMAGE_TOKENS, _GEMINI_TILE_TOKENS * tiles)


def _measure(messages: list[Message], tools: Any, model: Any = None) -> int:
    """The request's size in tokens: what the provider reported for the
    latest call that produced one of these messages, plus an estimate
    for everything after it; all estimated when nothing was reported."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        reported = _reported_input(getattr(m, "metrics", None), model)
        if m.role == "assistant" and reported:
            # the reply itself is input to the next call, as is all after it
            return reported + _size(messages[i:])
    tool_text = json.dumps(tools, default=str) if tools else ""
    return _size(messages) + estimate_tokens(tool_text)


def _reported_input(metrics: Any, model: Any) -> int:
    """The whole input a call was charged for.

    Providers disagree on what ``input_tokens`` counts. OpenAI's, and
    so OpenRouter's, and Gemini's include the tokens read from the
    prompt cache. Anthropic's count only the uncached part, with cache
    reads and writes reported beside them, and agno passes those
    numbers through as they come. Read alone, a mostly cached request
    there would look small however close it is to the window, and
    would never fold.
    """
    if metrics is None:
        return 0
    total = int(getattr(metrics, "input_tokens", 0) or 0)
    if total and _cache_reported_apart(model):
        total += int(getattr(metrics, "cache_read_tokens", 0) or 0)
        total += int(getattr(metrics, "cache_write_tokens", 0) or 0)
    return total


def _cache_reported_apart(model: Any) -> bool:
    """Whether ``model`` reports cached input apart from ``input_tokens``:
    agno's Claude, which Bedrock's and Vertex's Claude extend. Checked
    by module rather than imported, since that needs the anthropic SDK.

    It is the model in use that is asked. After a switch to another
    provider, the first request is measured from the previous model's
    report under the new one's rule, and is off by the cached part for
    that one call.
    """
    return any(
        getattr(cls, "__module__", "") == "agno.models.anthropic.claude"
        for cls in type(model).__mro__
    )


def _items(messages: list[Message]) -> list[Item]:
    out = []
    for m in messages:
        if m.role == "system":
            continue
        if m.content is not None and str(m.content):
            kind = "tool_result" if m.role == "tool" else "text"
            out.append(Item(m.role, str(m.content), kind))
        for call in m.tool_calls or []:
            out.append(Item(m.role, json.dumps(call, default=str), "tool_call"))
    return out


def _text(reply: Any) -> str:
    content = getattr(reply, "content", None)
    return content.strip() if isinstance(content, str) else ""


def _name(model: Any) -> str:
    return str(getattr(model, "id", None) or type(model).__name__)
