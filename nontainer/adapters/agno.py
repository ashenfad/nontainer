"""agno adapter: a Toolkit exposing one Workspace to an agno Agent.

Usage::

    from agno.agent import Agent
    from nontainer import workspace
    from nontainer.adapters.agno import WorkspaceTools

    ws = workspace("user-42")
    agent = Agent(model=..., tools=[WorkspaceTools(ws)])

One toolkit == one workspace == one session. For per-conversation
sessions, construct a fresh ``workspace(session_id)`` + toolkit per
conversation (kvgit branches make this cheap).

Concurrency: agno's ``arun()`` executes sync tools CONCURRENTLY on
separate threads — including parallel tool calls from a single model
turn. ``Workspace`` enforces its own single-writer invariant (mutating
calls hold an internal lock), so parallel calls serialize safely (each
atomic + committed) even without adapter help. The tools come from a
shared :class:`~nontainer.adapters.tools.Toolset`, whose per-workspace
``threading.Lock`` additionally fences work around the call
(``test_app`` + screenshot reads) and, here, the turn-commit checks; it
is uncontended under sync ``run()``. The
toolkit ``instructions`` carry the one-call-per-turn convention so
serialization stays a backstop, not the norm.

Run-level seams, all optional and all bound as instance attributes so
an embedder names them at the call site: ``tk.end_turn`` (post hook)
commits the turn; ``tk.begin_turn`` (pre hook) re-queues notes a
retried attempt threw away, warns when agno restarts a run, and has
the agent's model send notes in a message of their own
(:func:`move_notes_apart`); and ``tk.deliver`` / ``tk.adeliver`` (tool
hooks, one per tool-entrypoint style — ``tk.deliver`` for sync tools,
which is everything this toolkit registers) deliver ``tk.inbox``'s
notes with the next tool result — the only moment a running agent
reads new text. The notes ride on the result in the stored run, and
go to the model in a user message after the round's tool results
(:func:`notes_apart`).

A run that errors or is cancelled is an interrupt, not a rollback: the
workspace keeps what it wrote, and ``keep_aborted_run(db, session_id,
run_id, note)`` keeps the run in the agent's memory to match.

An embedder's tool hook refuses a call before it runs with
``refuse(ws, reason, message, retry_after=...)``: the call fails in
agno's record with text that says it did not run, and
``tool_outcome(ws, tool)`` reads it back as ``"refused"``.

Exposure follows ``resolve_tools_mode`` (``"auto"`` default): a plain
python environment gets a single ``terminal`` tool (with the `python`
builtin); an augmented one (cache / host objects) additionally gets a
dedicated ``run_python`` tool whose description announces the magic.
"""

from __future__ import annotations

import inspect
import logging
import math
import sys
import threading
import weakref
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any, Literal, NoReturn

from agno.media import Image
from agno.models.message import Message
from agno.tools import Toolkit
from agno.tools.function import FunctionCall, ToolResult

from ..inbox import Inbox, Note
from ..schedule_tests import ScheduleTests
from ..turns import RunStatus, Turn
from ..workspace import Workspace
from . import _agno_calls
from .render import PYTHON_UI_NOTE, ToolsMode, toolkit_instructions
from .tools import Calls, SessionsInterface, ToolOutput, Toolset
from .wssessions import SessionDirectory, WakePeer

_logger = logging.getLogger("nontainer.adapters.agno")


class _FcSchemaLog(logging.Filter):
    """Drops agno 2.x's error for the toolkit's ``fc`` parameter.

    agno 3 leaves a ``FunctionCall`` parameter out of a tool's schema by
    its type. agno 2.x leaves out only a fixed list of names, so it tries
    to build a schema for ``fc``, fails, logs ``Error processing argument
    fc`` at ERROR (2.8 with a traceback), and leaves it out anyway. That
    is once per tool, every time agno reads the tools, for a parameter
    that works. Only that record from agno's schema module is dropped."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (
            record.module == "json_schema"
            and isinstance(record.msg, str)
            and (
                record.msg == "Error processing argument fc"
                or record.msg.startswith("Error processing argument fc: ")
            )
        )


def _hide_fc_schema_log() -> None:
    try:
        from agno.utils import json_schema
    except ImportError:  # pragma: no cover - every supported agno has it
        return
    logger = getattr(json_schema, "logger", None)
    if isinstance(logger, logging.Logger) and not any(
        isinstance(f, _FcSchemaLog) for f in logger.filters
    ):
        logger.addFilter(_FcSchemaLog())


_hide_fc_schema_log()


def _media_note(count: int, noted: int = 0) -> str:
    """Provenance line for tool results that carry images: ``count`` of
    the tool call's own, then ``noted`` that come with the notes
    delivered on the result.

    agno can't put image blocks on a tool-role message (many chat APIs
    reject them), so it re-delivers tool media as a synthetic USER
    message ("Take note of the following content"). Humble models read
    that as the human sharing an image — mint-satyr thought "the user
    is showing me the report I generated". The tool result text lands
    immediately above that injected message, so it pre-claims
    provenance. A note's images are claimed for the notes, whose frames
    say who sent them."""
    if noted and not count:
        what = "the image" if noted == 1 else f"the {noted} images"
        verb = "comes" if noted == 1 else "come"
        return (
            f"\n[{what} in the next message {verb} with the notes below, "
            "not from this tool call]"
        )
    if noted:
        own = (
            "the first is this tool call's result"
            if count == 1
            else f"the first {count} are this tool call's results"
        )
        rest = "the last comes" if noted == 1 else f"the last {noted} come"
        return (
            f"\n[of the {count + noted} images in the next message, {own}, "
            f"which the human did not send, and {rest} with the notes below]"
        )
    if count == 1:
        return (
            "\n[the image in the next message is this tool call's "
            "result — the human did not send it]"
        )
    return (
        f"\n[the {count} images in the next message are this tool "
        "call's results — the human did not send them]"
    )


def _tool_result(out: ToolOutput) -> ToolResult:
    """A toolset result as agno's ``ToolResult``: its images become agno
    media, and the text claims them as the tool's (:func:`_media_note`)."""
    if not out.images:
        return ToolResult(content=out.text)
    return ToolResult(
        content=out.text + _media_note(len(out.images)),
        images=[
            Image(content=image.data, format=image.format, id=image.source)
            for image in out.images
        ],
    )


def agno_images(notes: Iterable[Note]) -> list[Image]:
    """The images the notes carry, as agno media, in the order their
    rendered text names them: for a woken turn's opening message
    (``agent.run(turn.opening(), images=agno_images(turn.opened))``)."""
    from ..inbox import note_images

    return [Image(content=image.png, format="png") for image in note_images(notes)]


#: The id prefix of the images notes carry when they are delivered on a
#: tool result, which :func:`notes_apart` moves out with the notes.
NOTE_IMAGE_ID = "nontainer-note:"


def _tagged_images(notes: "list[Note]") -> list[Image]:
    """:func:`agno_images`, each carrying an id under
    :data:`NOTE_IMAGE_ID`, so :func:`notes_apart` can tell them from the
    tool's own once agno has moved them all into one message."""
    images: list[Image] = []
    for note in notes:
        for n, image in enumerate(note.images):
            images.append(
                Image(
                    content=image.png, format="png", id=f"{NOTE_IMAGE_ID}{note.id}/{n}"
                )
            )
    return images


def _has_media(message: Message) -> bool:
    return bool(message.images or message.videos or message.audio or message.files)


def _noted(image: Any) -> bool:
    image_id = getattr(image, "id", None)
    return isinstance(image_id, str) and image_id.startswith(NOTE_IMAGE_ID)


def notes_apart(messages: list[Message]) -> list[Message]:
    """A request's messages with the notes delivered on tool results moved
    into a user message of their own after each round.

    A model reads a tool result as the tool's output, and Claude can read
    a person's words found inside one as a prompt injection. The slot for
    words that arrive mid-turn is a user text block after the round's
    tool results. agno has no seam for adding that message, so the tool
    hook leaves the notes on the result (:data:`~nontainer.inbox.MARK`
    and its trailer), and this moves them as each request goes out:

    - each tool result loses its block (:func:`~nontainer.inbox.split`);
    - the round's notes follow it in one user message, unmarked, after
      the message agno adds for the round's images if there is one;
    - the images the notes carry (ids under :data:`NOTE_IMAGE_ID`) move
      from agno's message into that one, which is left out when it holds
      nothing else.

    The stored run keeps the notes on the tool results, and the same
    stored messages always give the same request, so the conversation
    stays append-only (a cached prefix and preserved thinking hold).
    Messages are copied, never changed; one with nothing to move is
    passed through as it is."""
    from ..inbox import split, unmark

    out: list[Message] = []
    texts: list[str] = []
    images: list[Image] = []
    held = False  # a round's notes are waiting for the round to end

    def flush() -> None:
        nonlocal held
        if held:
            out.append(
                Message(role="user", content="\n\n".join(texts), images=images or None)
            )
            texts.clear()
            images.clear()
            held = False

    after_tools = False
    for message in messages:
        if message.role == "tool":
            content = message.content
            if isinstance(content, str):
                bare, block = split(content)
                if block:
                    update: dict[str, Any] = {"content": bare}
                    # older agno Messages have no compressed_content
                    compressed = getattr(message, "compressed_content", None)
                    if isinstance(compressed, str) and split(compressed)[1]:
                        update["compressed_content"] = split(compressed)[0]
                    message = message.model_copy(update=update)
                    texts.append(unmark(block))
                    held = True
            out.append(message)
            after_tools = True
            continue
        if after_tools and message.role == "user" and _has_media(message):
            # agno's message for the round's media: it stays right after
            # the tool results it speaks of, and the notes follow it
            noted = [image for image in message.images or () if _noted(image)]
            own = [image for image in message.images or () if not _noted(image)]
            if noted:
                images.extend(noted)
                held = True
                if own or message.videos or message.audio or message.files:
                    out.append(message.model_copy(update={"images": own or None}))
            else:
                out.append(message)
            after_tools = False
            flush()
            continue
        flush()
        after_tools = False
        out.append(message)
    flush()
    return out


class _Strong:
    """A callback held as it is, answering like a weak reference to it."""

    def __init__(self, call: Callable[[], None]) -> None:
        self._call = call

    def __call__(self) -> Callable[[], None]:
        return self._call

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Strong) and other._call == self._call

    def __hash__(self) -> int:
        return hash(self._call)


class _Readers:
    """What a model with notes moved apart calls as each request goes
    out: what tells the open turn of each toolkit whose runs it serves
    (:meth:`~nontainer.turns.Turn.sending`), held weakly. A copy of the model starts with
    none: agno copies a model for a run of its own, whose pre hook adds
    its toolkit again."""

    def __init__(self) -> None:
        self._calls: list[Callable[[], Callable[[], None] | None]] = []
        self._lock = threading.Lock()

    def add(self, call: Callable[[], None]) -> None:
        """Add ``call``: held weakly when it is a bound method, so the
        model doesn't keep a toolkit alive, and as it is otherwise."""
        if inspect.ismethod(call):
            ref: Callable[[], Callable[[], None] | None] = weakref.WeakMethod(call)
        else:
            ref = _Strong(call)
        with self._lock:
            self._calls = [c for c in self._calls if c() is not None]
            if ref not in self._calls:
                self._calls.append(ref)

    def __call__(self) -> None:
        with self._lock:
            calls = [c() for c in self._calls]
        for call in calls:
            if call is not None:
                call()

    def __copy__(self) -> "_Readers":
        return _Readers()

    def __deepcopy__(self, memo: Any) -> "_Readers":
        return _Readers()


_READERS = "_nontainer_readers"
_APART_FLAG = "_nontainer_notes_apart"
_apart_classes: "dict[type, type]" = {}
_apart_lock = threading.Lock()


def _apart_class(cls: type) -> type:
    """``cls`` with each request's messages passed through
    :func:`notes_apart`, and the model's readers told first."""
    with _apart_lock:
        made = _apart_classes.get(cls)
        if made is not None:
            return made

        def request(
            model: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> tuple[tuple[Any, ...], dict[str, Any]]:
            # every agno model takes the messages first, by name or by place
            readers = model.__dict__.get(_READERS)
            if readers is not None:
                readers()
            if kwargs.get("messages") is not None:
                return args, {
                    **kwargs,
                    "messages": notes_apart(list(kwargs["messages"])),
                }
            if args and args[0] is not None:
                return (notes_apart(list(args[0])), *args[1:]), kwargs
            return args, kwargs

        def invoke(self: Any, *args: Any, **kwargs: Any) -> Any:
            args, kwargs = request(self, args, kwargs)
            return cls.invoke(self, *args, **kwargs)  # type: ignore[attr-defined]

        async def ainvoke(self: Any, *args: Any, **kwargs: Any) -> Any:
            args, kwargs = request(self, args, kwargs)
            return await cls.ainvoke(self, *args, **kwargs)  # type: ignore[attr-defined]

        def invoke_stream(self: Any, *args: Any, **kwargs: Any) -> Any:
            args, kwargs = request(self, args, kwargs)
            yield from cls.invoke_stream(self, *args, **kwargs)  # type: ignore[attr-defined]

        async def ainvoke_stream(self: Any, *args: Any, **kwargs: Any) -> Any:
            args, kwargs = request(self, args, kwargs)
            async for response in cls.ainvoke_stream(self, *args, **kwargs):  # type: ignore[attr-defined]
                yield response

        made = type(
            cls.__name__,
            (cls,),
            {
                "__module__": cls.__module__,
                "__qualname__": cls.__qualname__,
                "__doc__": cls.__doc__,
                _APART_FLAG: True,
                "invoke": invoke,
                "ainvoke": ainvoke,
                "invoke_stream": invoke_stream,
                "ainvoke_stream": ainvoke_stream,
            },
        )
        _apart_classes[cls] = made
        return made


def move_notes_apart(
    model: Any, *, on_request: "Callable[[], None] | None" = None
) -> None:
    """Make ``model`` (an agno ``Model``) send the notes delivered on tool
    results in a user message of their own (:func:`notes_apart`), from
    its next request on. ``on_request`` is called as each request goes
    out, before the model is sent anything; a bound method (a toolset's
    ``read``, say) is held weakly.

    :meth:`WorkspaceTools.begin_turn` does this for the agent it runs
    for; call it yourself for a model the pre hook never sees. It is
    done by giving the model a subclass of its own class that overrides
    ``invoke``, ``ainvoke``, ``invoke_stream`` and ``ainvoke_stream``,
    so a copy of the model keeps it. Calling it again adds only the
    callback."""
    if not getattr(type(model), _APART_FLAG, False):
        model.__class__ = _apart_class(type(model))
    readers = model.__dict__.get(_READERS)
    if readers is None:
        readers = _Readers()
        model.__dict__[_READERS] = readers
    if on_request is not None:
        readers.add(on_request)


def cut_off(note: str) -> str:
    """The result a kept run gives a tool call that never got one: a stop
    pressed while the call ran ends the run with the call recorded and
    its result never written. It says why the turn ended (``note``), as
    the run's closing note does: told only that the turn ended, a model
    guesses at why, and takes a stop for a time limit."""
    return (
        f"no result: the turn ended before this call returned ({note}); it "
        "may have finished anyway, so check the workspace before repeating it"
    )


def _answer_cut_calls(messages: list[Any], note: str) -> list[Any]:
    """``messages`` with a :func:`cut_off` result after each tool call
    that has none, among its call's other results.

    A provider refuses a conversation with a tool call and no result
    ("No tool output found for function call"), so a run kept without
    one would fail every request after it. A call's results are the tool
    messages right after its assistant message: ids repeat across a
    conversation (a model that numbers each reply's calls from zero), so
    a result elsewhere answers some other call.
    """
    from agno.models.message import Message

    out: list[Any] = []
    calls: list[dict] = []  # the open assistant message's tool calls
    answered: set[Any] = set()

    def close() -> None:
        out.extend(
            Message(
                role="tool",
                tool_call_id=call.get("id"),
                tool_name=(call.get("function") or {}).get("name"),
                content=cut_off(note),
                tool_call_error=True,
            )
            for call in calls
            if call.get("id") not in answered
        )

    for message in messages:
        if message.role == "tool":
            answered.add(message.tool_call_id)
        else:
            close()
            calls, answered = [], set()
            if message.role == "assistant":
                calls = list(message.tool_calls or [])
        out.append(message)
    close()
    return out


def keep_aborted_run(db: Any, session_id: str, run_id: str | None, note: str) -> bool:
    """Keep a run that errored or was cancelled in the agent's memory.

    agno's history builder skips runs whose status is error or
    cancelled. A run cut short by a provider failure or a stop
    therefore vanishes from what the model is shown next turn, while
    every file its tool calls wrote is still in the workspace — memory
    and files disagree, and a model that cannot remember its own work
    confabulates around it rather than saying it does not know. The
    messages up to the cut are real work, so this treats the abort as
    an interrupt: the run is marked completed and closed with an
    assistant message, ``[turn aborted early: {note} — the work above
    this point is real and completed]``, so the model keeps what it did
    AND knows the turn ended early. A tool call the cut left without a
    result gets one saying so, and why (:func:`cut_off`), since a provider
    refuses a call with no result. Nothing in the workspace changes.

    Call it after an errored or cancelled run, once the embedder has
    stopped trying to finish that run. Ordering matters: an embedder
    that resumes an errored run in place (agno 3's ``continue_run``
    resumes an ERROR run where it stopped, and forks a COMPLETED one
    instead) must attempt that first, because this marks the run
    completed.

    ``db`` is the agent's db (``agent.db``). Returns whether anything
    changed: ``False`` for no db, no run id, a session or run the db
    does not hold, or a run in any other status — and then nothing is
    written. Older agno releases store no aborted run at all (a
    provider error raises out of ``run()``), which leaves nothing to
    keep and returns ``False``.

    Both storage layouts are written. agno 2.x keeps a session's runs
    inline, so ``upsert_session`` stores the change; agno 3 keeps runs
    in their own table and ``upsert_session`` writes the session row
    alone, so the run also goes through ``upsert_run`` — skipped, as
    agno's own storage layer skips it, by a db that raises
    ``NotImplementedError`` there because it still stores runs inline.
    """
    if db is None or run_id is None:
        return False
    from agno.db.base import SessionType
    from agno.models.message import Message
    from agno.run.base import RunStatus

    session = db.get_session(session_id=session_id, session_type=SessionType.AGENT)
    if session is None or not getattr(session, "runs", None):
        return False
    run = next((r for r in session.runs if getattr(r, "run_id", None) == run_id), None)
    if run is None or run.status not in (RunStatus.error, RunStatus.cancelled):
        return False
    run.status = RunStatus.completed
    run.messages = _answer_cut_calls(list(run.messages or []), note) + [
        Message(
            role="assistant",
            content=f"[turn aborted early: {note} — the work above this point "
            "is real and completed]",
        )
    ]
    db.upsert_session(session)
    upsert_run = getattr(db, "upsert_run", None)
    if upsert_run is not None:
        try:
            upsert_run(
                run=run,
                session_id=session_id,
                user_id=getattr(session, "user_id", None),
            )
        except NotImplementedError:
            pass  # runs are stored inline, and upsert_session wrote this one
    return True


#: agno's ``error_type`` on a ``RunError`` for a failed provider call
#: (an overloaded or rate-limited endpoint): the errors worth resuming.
PROVIDER_ERRORS = frozenset({"model_provider_error", "model_rate_limit_error"})


def status_of_error(error_type: str | None) -> RunStatus:
    """How a run that ended in agno's ``RunError`` ended, by the event's
    ``error_type``: ``"interrupted"`` for a provider error, which the run
    can resume from in place (``acontinue_run``), and ``"failed"`` for
    anything else."""
    return "interrupted" if error_type in PROVIDER_ERRORS else "failed"


def run_cancelled(fc: Any) -> Callable[[], bool] | None:
    """A check, repeatable while a call runs, of whether the agno run
    that made the call has been cancelled (``Agent.cancel_run``).
    ``None`` when there is no telling: no ``FunctionCall`` with a run in
    hand, or an agno without run cancellation. agno stops a cancelled
    run between steps and never interrupts a tool, so a long tool asks
    this to stop sooner."""
    run_context = getattr(getattr(fc, "function", None), "_run_context", None)
    run_id = getattr(run_context, "run_id", None)
    if run_id is None:
        return None
    try:
        from agno.run.cancel import is_cancelled
    except ImportError:
        # Before is_cancelled, the registry answered only by raising.
        try:
            from agno.exceptions import RunCancelledException
            from agno.run.cancel import raise_if_cancelled
        except ImportError:
            return None

        def is_cancelled(run_id: str) -> bool:
            try:
                raise_if_cancelled(run_id)
            except RunCancelledException:
                return True
            return False

    def cancelled() -> bool:
        return bool(is_cancelled(run_id))

    return cancelled


def tool_failed(workspace: Any, tool: Any) -> bool:
    """Whether a tool call failed, by its outcome rather than by whether
    it raised: ``ToolEnded.is_error`` for a ``ToolCallCompleted`` event.

    ``tool`` is the event's ``ToolExecution``. agno flags a call failed
    (``tool_call_error``) only when the function raised. A call through
    :class:`WorkspaceTools` returns normally and says in its text that it
    failed (a non-zero exit, python that raised, an edit that missed);
    the toolkit logs that outcome by the call's id and tool name, and
    this reads it. Read it as the event arrives: the log keeps a run's
    calls only until the run is stored, and a later reply may reuse the
    id. A call refused before it ran (:func:`refuse`) failed too;
    :func:`tool_outcome` tells the two apart."""
    if getattr(tool, "tool_call_error", False):
        return True
    call = _logged_call(workspace, tool)
    return call is not None and call.kind != "ok"


def _logged_call(workspace: Any, tool: Any) -> "_agno_calls.Call | None":
    """The latest call the workspace's log holds under ``tool``'s call
    id and tool name."""
    call_id = getattr(tool, "tool_call_id", None)
    name = getattr(tool, "tool_name", None)
    log = _agno_calls.log_of(workspace)
    if call_id is None or name is None or log is None:
        return None
    return log.last((str(call_id), str(name)))


def _refusal_text(reason: str, message: str, retry_after: float | None) -> str:
    """What the model reads for a refused call. It says the call did
    not run and changed nothing, and, given a delay, to make the same
    call again after it: a model told only that a call failed tends to
    change its approach rather than wait."""
    text = (
        f"not run: the call was refused before it started ({message or reason}); "
        "nothing changed"
    )
    if retry_after is None:
        return text
    seconds = math.ceil(retry_after)
    if seconds == 0:
        return text + ", so make the same call again"
    unit = "second" if seconds == 1 else "seconds"
    return f"{text}, so make the same call again after {seconds} {unit}"


class ToolRefused(Exception):
    """A tool call refused before it ran. Raise it with :func:`refuse`.

    agno records a call whose hooks or function raise as failed:
    ``tool_call_error`` on its tool message, on its ``ToolExecution``
    and in the stored run, with the exception's text as the result the
    model reads. That text, ``str(refused)``, says the call did not run
    and nothing changed, and, given ``retry_after``, when to make the
    same call again.

    ``reason`` is a stable code for the embedder's own records, such as
    ``"busy"``. ``message`` is the reason in words for the model, and
    ``reason`` stands in when it is empty. ``retry_after`` is the delay
    in seconds before the call is worth making again, or ``None`` when
    the refusal promises no retry. The model reads it rounded up to
    whole seconds.

    This is not one of agno's run exceptions (``AgentRunException``),
    which stop or retry the whole run. A refusal ends one call and the
    run goes on.
    """

    def __init__(
        self, reason: str, message: str = "", retry_after: float | None = None
    ) -> None:
        if not isinstance(reason, str) or not reason:
            raise ValueError(f"reason must be a non-empty string: {reason!r}")
        if retry_after is not None:
            retry_after = float(retry_after)
            if not math.isfinite(retry_after) or retry_after < 0:
                raise ValueError(
                    f"retry_after must be a finite number of seconds >= 0: {retry_after!r}"
                )
        self.reason = reason
        self.message = message
        self.retry_after = retry_after
        super().__init__(_refusal_text(reason, message, retry_after))

    def __reduce__(self) -> Any:
        # A copy or a pickle rebuilds from the fields; the text follows
        # from them.
        return type(self), (self.reason, self.message, self.retry_after)


def _running_call() -> FunctionCall | None:
    """The agno ``FunctionCall`` this code runs in: the nearest one
    bound as ``self`` up the stack.

    agno hands a tool hook no ``FunctionCall``. It runs a call's hooks
    and its function inside that call's own ``execute`` (``aexecute``
    for async, whose awaiting frames chain the same way), so the call a
    hook belongs to is the nearest one above it. A nested call, such as
    a tool that runs an agent of its own, is nearer than the call that
    started it, and parallel calls run on stacks of their own."""
    frame: Any = sys._getframe(1)
    while frame is not None:
        candidate = frame.f_locals.get("self")
        if isinstance(candidate, FunctionCall):
            return candidate
        frame = frame.f_back
    return None


def refuse(
    workspace: Any,
    reason: str,
    message: str = "",
    *,
    retry_after: float | None = None,
) -> NoReturn:
    """Refuse the agno tool call this runs in, before it starts: raise
    :class:`ToolRefused`, logged as the call's outcome.

    Call it from an agno tool hook in place of calling ``function``::

        def gate(function_name, function, arguments):
            if not slots.acquire(blocking=False):
                refuse(ws, "busy", "every sandbox slot is in use", retry_after=30)
            try:
                return function(**arguments)
            finally:
                slots.release()

    The call keeps its id and its started and completed events. agno
    flags it failed (``tool_call_error``) on its tool message, its
    ``ToolExecution`` and the stored run, and the model reads the
    refusal's text. A call of one of the workspace toolkit's tools is
    also logged as refused, so :func:`tool_outcome` reads it as
    ``"refused"`` and :func:`tool_refusal` gives back the reason. A
    refused call of any other tool reaches the model and agno's flag
    the same way and reads as ``"failed"``: the log holds only the
    toolkit's calls.

    The call is found on the stack (agno hands a hook none), so this
    must run inside it: in a tool hook, or in the tool's own function.
    Outside an agno call it raises all the same, and logs nothing.
    """
    error = ToolRefused(reason, message, retry_after)
    call = _running_call()
    if call is not None:
        # The log keeps a copy that is never raised: a raised exception
        # holds its traceback, and through it every frame on the stack.
        _agno_calls.refused(workspace, call, ToolRefused(reason, message, retry_after))
    raise error


def tool_refusal(workspace: Any, tool: Any) -> ToolRefused | None:
    """The refusal a tool call ended in, or ``None`` for a call that was
    not refused: a :class:`ToolRefused` with the reason, message and
    retry delay :func:`refuse` was given (a copy, not the one raised).

    ``tool`` is a ``ToolCallCompleted`` event's ``ToolExecution``. Read
    it as the event arrives, as :func:`tool_failed` is read. Only a
    refusal of one of the toolkit's tools is known. A refused call
    raised, so a call agno did not flag was not refused, whatever the
    log holds under its id."""
    if not getattr(tool, "tool_call_error", False):
        return None
    call = _logged_call(workspace, tool)
    if call is None or call.kind != "refused":
        return None
    return call.refusal


def tool_outcome(workspace: Any, tool: Any) -> Literal["ok", "failed", "refused"]:
    """How a tool call came out: ``"refused"`` before it ran
    (:func:`refuse`), ``"failed"`` (it ran and did not come out as
    asked, or raised), or ``"ok"``. :func:`tool_failed` is true for the
    first two. ``tool`` is a ``ToolCallCompleted`` event's
    ``ToolExecution``, read as the event arrives."""
    if tool_refusal(workspace, tool) is not None:
        return "refused"
    return "failed" if tool_failed(workspace, tool) else "ok"


class _RefusalLog(logging.Filter):
    """Keeps a refused call's traceback out of agno's log.

    agno logs a call that raises twice: a warning that the function
    could not run, then the exception itself at ERROR, with its
    traceback. A refusal is the embedder's decision, not a fault. So
    the exception's own record is dropped, and so is any traceback
    agno attaches to the warning (``AGNO_LOG_TRACEBACKS``). The
    warning's one line stays."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, ToolRefused):
            return False
        if record.exc_info and isinstance(record.exc_info[1], ToolRefused):
            record.exc_info = None
            record.exc_text = None
        return True


def _hide_refusal_tracebacks() -> None:
    try:
        from agno.utils import log
    except ImportError:  # pragma: no cover - every supported agno has it
        return
    for logger in list(vars(log).values()):
        if isinstance(logger, logging.Logger) and not any(
            isinstance(f, _RefusalLog) for f in logger.filters
        ):
            logger.addFilter(_RefusalLog())


_hide_refusal_tracebacks()


def finish_turn(
    turn: Turn,
    db: Any,
    session_id: str,
    status: RunStatus,
    message: str | None = None,
) -> str | None:
    """End the turn of an agno run; the commit it landed, or ``None``.

    A cancelled or failed run is kept first (:func:`keep_aborted_run`),
    with ``message`` as its closing note, so the model remembers the
    work it did before the cut. Under the open turn that write is
    staged, so the turn's end lands the run, the files and the settled
    inbox in one commit, stamped with ``status``. An interrupted run is
    left as agno stored it, for a resume to continue.

    Keeping the run is best-effort: a failure there is logged and the
    turn still ends, because losing the note costs the model some
    memory while leaving the turn open would refuse every turn after.
    """
    if status in ("cancelled", "failed"):
        try:
            keep_aborted_run(db, session_id, turn.run_id, message or status)
        except Exception:  # noqa: BLE001 - the turn must still end
            _logger.warning(
                "could not keep aborted run %s of session %s",
                turn.run_id,
                session_id,
                exc_info=True,
            )
    return turn.end(status, message=message)


class WorkspaceTools(Toolkit):
    """agno Toolkit over a nontainer :class:`Workspace`."""

    def _begin_turn(self, *args: Any, run_context: Any = None, **kwargs: Any) -> None:
        """Re-queue notes an abandoned attempt delivered, and have the
        agent's model send notes in a message of their own. Tolerant
        signature so it slots into agno ``pre_hooks``.

        agno hands a pre hook the ``agent``; its model gets
        :func:`move_notes_apart`, so the notes :meth:`deliver` puts on a
        tool result reach the model in a user message after the round,
        and the open turn hears as each request goes out, which ends the
        notes' wait (:meth:`~nontainer.turns.Turn.sending`).
        A run whose hook gets no agent leaves the notes in the tool
        result, as an MCP server must.

        A pre hook runs once per attempt, so on a run's first attempt
        nothing has been delivered yet and this does nothing. It earns
        its place on the second: a provider-error retry rebuilds the
        run from the user message and drops the attempt's tool calls,
        so notes that rode out on one of those tool results went with
        them and the model never saw them. What this toolkit's attempt
        delivered and nothing settled is exactly that set, and it goes
        back to the front of the queue for the retry to deliver again
        (``inbox.begin()``), which then delivers under an attempt of its
        own. Only this inbox object's attempts move: another process
        sharing the inbox keeps what it delivered.

        Cancellation needs the same care from the other side: agno
        runs no post hook for a cancelled run, so an embedder that
        keeps a cancelled run's messages — the model DID see the
        notes — should call ``tk.inbox.settle()`` in its cancel path.
        Otherwise the next turn re-delivers them.

        It also says, once per run, when agno has restarted one. A pre
        hook that sees a ``run_context`` whose ``run_id`` it has
        already seen is on a run-level retry (``Agent(retries=N)``),
        and that retry forgets the failed attempt's tool calls while
        the files they wrote stay in the workspace — memory and files
        no longer agree. Nothing is undone here: the workspace may hold
        writes that are not the attempt's, and a hook cannot tell them
        apart. The warning names the fix instead: ``Agent(retries=0)``,
        with ``retries`` set on the model (agno's ``Model.retries``,
        which defaults to 0) to absorb transient provider errors — it
        retries one model call and keeps the turn's tool results. agno releases that hand pre hooks no run context skip
        the check and only re-queue.
        """
        run_id = getattr(run_context, "run_id", None)
        if run_id is not None:
            if run_id != self._run_seen:
                self._run_seen = run_id
            elif run_id != self._run_warned:
                self._run_warned = run_id
                _logger.warning(
                    "agno restarted run %s (Agent(retries=...)): the restart "
                    "forgets the failed attempt's tool calls, but the files "
                    "they wrote remain in the workspace, so the model's memory "
                    "and the files disagree. Set Agent(retries=0) and put the "
                    "retries on the model (Model.retries), which retries one "
                    "model call and keeps the turn's tool results; call "
                    "keep_aborted_run after a run that errors.",
                    run_id,
                )
        self._sending()
        model = getattr(kwargs.get("agent"), "model", None)
        if model is not None:
            try:
                move_notes_apart(model, on_request=self._sending)
                self._apart = True
            except Exception:  # noqa: BLE001 - notes stay in the tool result
                _logger.warning(
                    "notes can't be moved out of tool results for %r; they "
                    "stay in them",
                    model,
                    exc_info=True,
                )
        self.inbox.begin()

    def _deliver(
        self,
        function_name: str,
        function: Any,
        arguments: dict[str, Any],
    ) -> Any:
        """agno ``tool_hook``, sync: run the tool, deliver the inbox.

        A tool result is the one moment a running agent reads new text,
        so it is when a mid-run message is delivered. Nothing is
        interrupted and no message is rewritten: the notes queued
        while this call ran are added to the text it returns, which the
        model's request then moves into a message of their own
        (:func:`notes_apart`; see :meth:`begin_turn`).

        A tool that RAISES delivers nothing — the exception propagates
        untouched and the notes stay pending for the next result that
        lands, rather than being spent on a message the model may
        never see.

        This is the right hook whenever the tool entrypoints are
        sync, which is every tool this toolkit registers — under
        ``run()`` and under ``arun()`` alike. agno picks the execution
        path per TOOL CALL, not per run loop: a sync entrypoint runs
        in a thread via ``asyncio.to_thread`` unless one of the tool
        hooks is a coroutine function, in which case the whole call
        runs inline on the event loop. An async hook over sync tools
        therefore holds the loop for the length of every tool call: a
        cancel cannot reach the run, and nothing else on that loop
        moves. Pair with :meth:`_adeliver` only for async tools.
        """
        result = function(**arguments)
        notes = self._collect()
        if not notes:
            return result
        out = self._attach(result, notes, function_name)
        if out is None:
            return result
        self._announce(notes, allow_async=False)
        return out

    async def _adeliver(
        self,
        function_name: str,
        function: Any,
        arguments: dict[str, Any],
    ) -> Any:
        """agno ``tool_hook``, async: :meth:`_deliver` for ASYNC tool
        entrypoints, awaiting the tool and any awaitable the inbox's
        ``on_delivered`` returns.

        Match the hook to the tool entrypoints, not to ``run()``
        versus ``arun()``. agno's async chain hands a hook a coroutine
        ``next_func`` that only a coroutine hook can drive, so a tool
        whose entrypoint is async needs this spelling. Every tool this
        toolkit registers is sync, so this one is for an embedder that
        registers async tools of its own beside the toolkit — and then
        it is bound on THOSE functions (``@tool(tool_hooks=[...])``),
        never on the agent: an agent-level ``tool_hooks`` replaces every
        function's own hooks rather than adding to them, and this hook
        over a sync tool makes agno run the call inline on the event
        loop. The toolkit's own functions take :meth:`_deliver` on
        each of them in that setup, and both hooks drain one inbox.
        """
        result = await function(**arguments)
        notes = self._collect()
        if not notes:
            return result
        out = self._attach(result, notes, function_name)
        if out is None:
            return result
        await self._aannounce(notes)
        return out

    def _sending(self) -> None:
        """The model is being sent every note delivered so far: none of
        them counts as waiting any more, on the open turn or off it."""
        turn = self._ws.turns.current
        if turn is not None:
            turn.sending()
        self._toolset._sent()

    def _collect(self) -> "list[Note]":
        """Everything to deliver with this tool result: the queued
        notes, delegate answers among them (a helper puts them in its
        inbox as they land). Through the open turn on this inbox once the
        model moves notes apart, which tells the turn as each request
        goes out: until then, the turn counts a note from the person as
        unsent, and the round's later calls detach for it. With no such
        turn, the toolset counts it the same way."""
        turn = self._ws.turns.current
        if self._apart and turn is not None and turn.inbox is self.inbox:
            return turn.collect()
        notes = self.inbox.drain()
        if self._apart:
            self._toolset._delivered(notes)
        return notes

    def _with_notes(self, result: Any, notes: "list[Note]") -> Any:
        """The tool's result with the rendered notes appended, keeping
        whatever shape it had, and the images the notes carry added.

        A ``ToolResult`` is copied with its text replaced rather than
        mutated, and everything else on it comes across untouched:
        dropping the images off a screenshot's result to deliver a
        sentence would cost the model the thing it called the tool
        for. The copy carries fields by name rather than being rebuilt
        from a fixed list, so a field one agno version has and another
        does not is neither dropped nor demanded.

        The notes' images go after the result's own; a plain-text result
        becomes a ``ToolResult`` to carry them. Once the notes go apart
        (:meth:`begin_turn`), the images carry ids that
        :func:`notes_apart` moves with them. Until then the line that
        claims the result's images (:func:`_media_note`) is rewritten to
        count both. For a model without vision they stay off, and the
        notes' text says they were left out.
        """
        rendered = self.inbox.render(notes, vision=self._vision)
        if not self._vision:
            noted: list[Image] = []
        elif self._apart:
            noted = _tagged_images(notes)
        else:
            noted = agno_images(notes)
        if isinstance(result, ToolResult):
            content = result.content
            if not isinstance(content, str):
                content = "" if content is None else str(content)
            update: dict[str, Any] = {}
            if noted and self._apart:
                update["images"] = list(result.images or []) + noted
            elif noted:
                own = list(result.images or [])
                claim = _media_note(len(own)) if own else ""
                if claim and content.endswith(claim):
                    content = content[: -len(claim)]
                content += _media_note(len(own), len(noted))
                update["images"] = own + noted
            update["content"] = content + rendered
            return result.model_copy(update=update)
        text = result if isinstance(result, str) else str(result)
        if noted:
            claim = "" if self._apart else _media_note(0, len(noted))
            return ToolResult(content=text + claim + rendered, images=noted)
        return text + rendered

    def _attach(self, result: Any, notes: "list[Note]", function_name: str) -> Any:
        """:meth:`_with_notes`, or ``None`` when the notes could not be
        attached — and then the notes are pending again.

        The notes were drained before this ran, so a failure here (a
        frame that raises, a result shape the text cannot be added
        to) would otherwise spend them on a message the model never
        sees AND replace a tool result that succeeded with an
        exception. The tool result wins: it goes back untouched, and
        the notes go back to the head of the queue for the next result
        that lands.
        """
        try:
            return self._with_notes(result, notes)
        except Exception:  # noqa: BLE001 - the tool result wins
            _logger.warning(
                "inbox: %d note(s) could not be attached to the result of %s; "
                "they stay pending for the next tool result",
                len(notes),
                function_name,
                exc_info=True,
            )
            self.inbox.restore(notes)
            return None

    def _announce(self, notes: "list[Note]", *, allow_async: bool) -> Any:
        """Tell the inbox's ``on_delivered`` that these notes landed
        (:meth:`~nontainer.inbox.Inbox.announce`)."""
        return self.inbox.announce(notes, allow_async=allow_async)

    async def _aannounce(self, notes: "list[Note]") -> None:
        outcome = self._announce(notes, allow_async=True)
        if outcome is None:
            return
        try:
            await outcome
        except Exception:  # noqa: BLE001 - the tool result wins
            _logger.warning("inbox on_delivered raised", exc_info=True)

    def _end_turn(self, *args: Any, **kwargs: Any) -> str | None:
        """Commit the turn's staged work (one commit per agent turn).
        Tolerant signature so it slots into agno ``post_hooks``; also
        callable directly by embedders after ``agent.run(...)``.
        Returns the turn's commit id, or None when nothing changed or
        the workspace is unversioned.

        A no-op when the toolkit was given a ``session_db``: that db
        commits the turn itself, at the moment agno persists the run,
        so the conversation lands in the same commit as the files.
        Post hooks run BEFORE the session is persisted, so committing
        here would leave the conversation for the next turn's commit.

        An agent that left a ws-git composition open across the turn
        boundary keeps it: the turn commit is the framework's, and
        ws-git measures against the agent's own last commit, so its
        staged set is still staged and its work in progress still
        uncommitted afterwards.

        A no-op too while a turn is open on the workspace (``ws.turn``):
        the turn's end commits.

        It also settles the inbox — the turn that read this turn's
        notes is over, so nothing will redeliver them. That happens
        first, whether or not this toolkit owns the commit, because
        settling is about the conversation rather than the files. A
        cancelled run runs no post hook at all, so an embedder that
        keeps a cancelled run's messages should call
        ``tk.inbox.settle()`` in its cancel path; otherwise the next
        turn re-delivers what the model has already read."""
        self.inbox.settle()
        if self._session_db is not None or self._ws.turns.current is not None:
            return None
        with self._lock:
            ws = self._ws
            if ws.frozen or not ws.caps.versioned or not ws.uncommitted:
                return None
            return ws.commit(info={"tool": "turn"})

    def __init__(
        self,
        workspace: Workspace,
        *,
        tools: ToolsMode = "auto",
        apps: Any = None,
        sessions: Any = None,
        sessions_interface: SessionsInterface = "tool",
        session_directory: SessionDirectory | None = None,
        send_to: Iterable[str] | Callable[[], Iterable[str]] | None = None,
        wake_peer: WakePeer | None = None,
        commit: str = "call",
        session_db: Any = None,
        inbox: Inbox | None = None,
        terminal_primer: str | None = None,
        python_primer: str | None = None,
        vision: bool = True,
        calls: Calls = "in_place",
        detach: bool | float | None = None,
        wakes: bool = False,
        schedules: bool = True,
        schedule_tests: ScheduleTests = True,
        schedule_registry: Any = None,
        schedule_timezone: str = "UTC",
        **kwargs,
    ) -> None:
        """``apps``: an ``AppRuntime`` (from ``nontainer.apps.
        enable_apps``) — when given, a ``test_app`` tool is registered
        whose captures come back as real images (agno ``ToolResult``
        media); nothing is saved to the workspace.

        ``sessions``: a ``SessionRunner`` (the embedder's loop) or an
        already-built ``nontainer.sessions.Sessions`` — when given, a
        ``sessions`` tool is registered by default. Choose
        ``sessions_interface="terminal"`` for ``ws-sessions`` in the terminal
        instead. No runner, no tool: an agent that cannot
        delegate is never told about delegation. Which ACTIONS a
        deployment allows is the embedder's policy on top of this.
        The built helper is on the toolkit as ``tk.sessions``, and puts
        its answers into ``tk.inbox`` as they land; pass a ``Sessions``
        yourself when you need to close it (closing joins the delegate
        workers and leaves their branches). Its inbox is then
        ``tk.inbox`` unless you pass one here, which must be the one its
        call table tells.

        ``session_directory`` lists host-selected peers in the terminal.
        ``send_to`` separately permits passive notes to the named sessions
        from the terminal, even without a delegation runner. ``wake_peer``
        lets them start a turn there (see
        :class:`~nontainer.adapters.tools.Toolset`).

        ``vision``: whether the driving model accepts image input.
        With ``False``, ``view_image`` isn't registered and ``test_app``
        returns its text alone, which numbers the captures it took —
        attaching media a model can't take errors the whole next call
        ("no endpoints support image input"), losing the turn.

        ``commit``: commit granularity on versioned workspaces.
        ``"call"`` (default) commits after each mutating tool call —
        maximum durability, chattier history. ``"turn"`` is the agex
        model — one commit per agent turn; wire :meth:`end_turn` as an
        agno run-level hook::

            tk = WorkspaceTools(ws, commit="turn")
            agent = Agent(model=..., tools=[tk], post_hooks=[tk.end_turn])

        Turn mode defers commits to the hook, so a crash mid-turn can
        lose that turn's staged work (kvgit staging is in-memory).

        ``calls="fork"`` runs each ``terminal``, ``run_python`` and
        ``test_app`` call on a fork of the workspace, landed when the
        call ends, so the
        workspace's lock is not held while it runs (see
        :class:`~nontainer.adapters.tools.Toolset`). Turn mode's calls
        don't commit, so they run in place either way.

        The toolkit records its ``terminal``, ``run_python`` and
        ``test_app`` calls, and its ``sessions`` asks while they wait, in
        the call table attached to the workspace, for ``ws-ps`` and a
        host's stop button (:mod:`nontainer.calltable`): the helper's,
        else one attached (``store.calls(session).attach(ws)`` for one
        every process sees), else one in memory. The toolkit's
        :attr:`call_table`.

        ``detach``: with ``calls="fork"``, unless ``False``, a
        ``terminal``, ``run_python`` or ``test_app`` call comes back
        before it ends when a note from the person the agent works for
        has waited in ``tk.inbox`` for a grace window (``DETACH_GRACE``
        seconds unless given a number): its result is a stand-in saying the call still runs, and
        :meth:`deliver` puts the note with it, so the agent answers at
        once. The call runs on and lands when it ends, and its end
        arrives as a note in ``tk.inbox`` (a ``test_app`` run's with its
        captures), delivered with a later tool result or waking the
        agent (:mod:`nontainer.wake`). See
        :class:`~nontainer.adapters.tools.Toolset`.

        ``wakes``: the embedder starts a run when a note lands while the
        agent is idle (:mod:`nontainer.wake`), so a stand-in, a delegate
        sent off without a wait and a wait that ended early tell the
        agent to end its turn rather than sleep or poll for the result.

        ``schedules=False`` omits the workspace's ``ws-at``, ``ws-cron`` and
        ``ws-wake`` commands and terminal guidance. Inbox delivery and
        ``wakes`` are independent of this setting.

        ``schedule_tests=False`` disables just ``ws-cron run``. A callback
        routes its disposable tests as on ``Toolset``.

        ``schedule_registry`` supplies the clock's registry so schedule
        verbs see the same holds and history. ``schedule_timezone`` is
        the default IANA time zone for new schedule definitions.

        ``session_db``: a ``nontainer.adapters.agno_db.KvgitSessionDb``
        over the SAME workspace, or a ``KvgitStoreDb`` whose ``open``
        hands back this workspace for its session, when the conversation
        is stored in the branch too. Naming it here is what makes
        :meth:`end_turn` stand down — the db commits the turn when agno
        persists the run, so files and conversation land in one commit —
        and it is wired explicitly rather than sniffed off the workspace
        so a reader of the call site can see which object owns the
        commit. The db's ``owns(workspace)`` is the check.

        ``inbox``: the :class:`~nontainer.inbox.Inbox` whose notes
        :meth:`deliver` delivers with tool results. ``tk.inbox`` uses
        the shared inbox of a live session that supports schedules, or
        an in-memory queue where no shared inbox is available. Pass
        your own to use the queue an embedder already fills or to set its framing and
        ``on_delivered`` callback. Delivery needs the hook wired::

            tk = WorkspaceTools(ws, commit="turn")
            agent = Agent(model=..., tools=[tk],
                          pre_hooks=[tk.begin_turn],
                          post_hooks=[tk.end_turn],
                          # sync tools take the sync hook, under
                          # run() and arun() alike
                          tool_hooks=[tk.deliver])

        Without ``tool_hooks`` the queue simply fills and the
        embedder reads it between turns."""
        self._ws = workspace
        if inbox is None and sessions is not None:
            from ..sessions import Sessions

            if isinstance(sessions, Sessions):
                inbox = sessions.inbox
        if inbox is None and workspace.call_table is not None:
            # the attached table's, which tells a call's end and a
            # delegate's answer there
            inbox = workspace.call_table.inbox
        store = workspace.store
        if (
            inbox is None
            and store is not None
            and store.supports_schedules
            and not workspace.frozen
        ):
            inbox = workspace.inbox()
        self.inbox = inbox if inbox is not None else Inbox()
        self._vision = vision
        self._apart = False
        """Whether :meth:`begin_turn` has had the agent's model send notes
        apart (:func:`move_notes_apart`); until it has, they stay in the
        tool result, with lines saying whose images are whose."""
        self._run_seen: str | None = None
        self._run_warned: str | None = None
        if session_db is not None:
            owns = getattr(session_db, "owns", None)
            if owns is None or not owns(workspace):
                raise ValueError(
                    "session_db must cover this same workspace; it holds the "
                    "conversation in the branch the tools write to."
                )
        self._session_db = session_db
        if commit not in ("call", "turn"):
            raise ValueError(f"commit must be 'call' or 'turn': {commit!r}")
        self._turn_commits = commit == "turn"
        if self._turn_commits:
            workspace.autocommit = False
        toolset = Toolset(
            workspace,
            tools=tools,
            apps=apps,
            sessions=sessions,
            sessions_interface=sessions_interface,
            session_directory=session_directory,
            send_to=send_to,
            wake_peer=wake_peer,
            terminal_primer=terminal_primer,
            python_primer=python_primer,
            vision=vision,
            inbox=self.inbox,
            calls=calls,
            detach=detach,
            wakes=wakes,
            schedules=schedules,
            schedule_tests=schedule_tests,
            schedule_registry=schedule_registry,
            schedule_timezone=schedule_timezone,
        )
        self._toolset = toolset
        self.call_table = toolset.call_table
        # The toolset's fence is the toolkit's: end_turn commits under
        # the same lock the tools work under.
        self._lock = toolset.lock
        split = toolset.split
        if python_primer and not split:
            import warnings

            warnings.warn(
                "python_primer set but tools resolved to terminal-only "
                "(no run_python tool); it will appear in the terminal "
                "tool's python section. Put python-tool guidance in "
                "terminal_primer if that's not intended.",
                stacklevel=2,
            )

        # Thin typed wrappers: agno derives each tool's schema from the
        # signature, and the toolset does the work. Each takes the
        # FunctionCall agno hands an entrypoint that asks for ``fc``
        # (the annotation keeps it out of the schema; agno 2.x logs an
        # error for it first, which _FcSchemaLog drops), and logs whether
        # the call failed, which agno's record can't hold: the session
        # db flags it in the stored run (_agno_calls).
        def noted(fc: Any, out: ToolOutput) -> ToolOutput:
            _agno_calls.note(workspace, fc, out.is_error)
            return out

        def terminal(
            command: str,
            cwd: str = "",
            fc: FunctionCall = None,  # type: ignore[assignment]
        ) -> str:
            """Run a shell script in the persistent workspace."""
            return noted(
                fc,
                toolset.terminal(
                    command,
                    cwd,
                    cancelled=run_cancelled(fc) if toolset.terminal_sessions else None,
                ),
            ).text

        terminal.__doc__ = toolset.description("terminal")

        def file_write(path: str, content: str, fc: FunctionCall = None) -> str:  # type: ignore[assignment]
            """Write a file in the workspace."""
            return noted(fc, toolset.file_write(path, content)).text

        file_write.__doc__ = toolset.description("file_write")

        def file_edit(
            path: str,
            old_string: str,
            new_string: str,
            replace_all: bool = False,
            fc: FunctionCall = None,  # type: ignore[assignment]
        ) -> str:
            """Exact-string replacement in a workspace file."""
            out = toolset.file_edit(
                path, old_string, new_string, replace_all=replace_all
            )
            return noted(fc, out).text

        file_edit.__doc__ = toolset.description("file_edit")

        def view_image(path: str, fc: FunctionCall = None) -> ToolResult:  # type: ignore[assignment]
            """View an image file from the workspace."""
            return _tool_result(noted(fc, toolset.view_image(path)))

        view_image.__doc__ = toolset.description("view_image")

        registered = [terminal, file_write, file_edit]
        if vision:
            registered.append(view_image)

        if split:

            def run_python(
                code: str,
                cwd: str = "",
                fc: FunctionCall = None,  # type: ignore[assignment]
            ) -> str:
                """Run Python in the sandboxed workspace environment."""
                return noted(fc, toolset.run_python(code, cwd)).text

            # The ui note promises that artifacts display beside the
            # reply, which a host rendering this toolkit's conversation
            # does; it is this adapter's to make, not the toolset's.
            run_python.__doc__ = toolset.description(
                "run_python"
            ) + PYTHON_UI_NOTE.replace(
                "__WS__", "" if workspace.root == "/" else workspace.root
            )
            registered.append(run_python)

        if apps is not None:
            # actions and viewport are annotated loose: models routinely
            # send a list or an object as a JSON STRING, and agno's
            # pydantic layer would reject it on the annotation BEFORE the
            # toolset's coercion gets its chance
            def test_app(
                actions: "list[dict] | str",
                viewport: "str | dict" = "desktop",
                bind: "dict | str | None" = None,
                log: "bool | str" = False,
                fc: FunctionCall = None,  # type: ignore[assignment]
            ) -> ToolResult:
                """Verify the app headlessly."""
                out = toolset.test_app(
                    actions, viewport, bind, log, cancelled=run_cancelled(fc)
                )
                if not vision:
                    out = replace(out, images=())
                return _tool_result(noted(fc, out))

            test_app.__doc__ = toolset.description("test_app")
            registered.append(test_app)

        self.sessions = toolset.sessions
        if toolset.sessions is not None and not toolset.terminal_sessions:
            # One tool with an action argument, as test_app has: the
            # model learns one spelling for delegation, and ws-git keeps
            # the versioning verbs. paths is annotated loose for the
            # same reason test_app's actions are — models send lists as
            # JSON strings, and pydantic would reject one on the
            # annotation before coerce_paths got its chance.
            # ``fork_from`` rather than ``from``: a JSON argument's
            # name is the python parameter's name in both adapters,
            # and ``from`` is a python keyword, so it can name neither
            # the parameter here nor the argument a model sends. The
            # tool takes the word the host API takes, one spelling
            # everywhere.
            def sessions_tool(
                action: str,
                task: str = "",
                name: str = "",
                paths: "list[str] | str | None" = None,
                inherit: str = "",
                fork_from: str = "",
                resume: str = "",
                wait: bool = False,
                fc: FunctionCall = None,  # type: ignore[assignment]
            ) -> str:
                """Delegate to a fork of this session, and read it back."""
                out = toolset.sessions_action(
                    action,
                    task=task,
                    name=name,
                    paths=paths,
                    inherit=inherit,
                    fork_from=fork_from,
                    resume=resume,
                    wait=wait,
                    cancelled=run_cancelled(fc),
                )
                return noted(fc, out).text

            sessions_tool.__name__ = "sessions"
            sessions_tool.__doc__ = toolset.description("sessions")
            registered.append(sessions_tool)

        # Every call of these tools is logged, so a refusal of one is
        # logged too (refuse).
        _agno_calls.track(workspace, [fn.__name__ for fn in registered])

        instructions = toolkit_instructions(
            workspace, split=split, turn_commits=self._turn_commits
        )

        self.end_turn = self._end_turn  # bindable as an agno post_hook
        self.begin_turn = self._begin_turn  # bindable as an agno pre_hook
        self.deliver = self._deliver  # agno tool_hook, sync tools
        self.adeliver = self._adeliver  # agno tool_hook, async tools

        super().__init__(
            name="nontainer_workspace",
            tools=registered,
            instructions=instructions,
            add_instructions=True,
            **kwargs,
        )
