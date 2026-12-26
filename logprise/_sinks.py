"""Loguru sinks that survive ``logger.remove()``.

logprise needs a few sinks to stay alive whatever the host does to loguru:
every installed Appriser's accumulator (otherwise notifications silently
stop) and, under pytest, the plugin's capture sink. ``logger.remove()`` is
wrapped once; after the real remove it re-adds any protected sink the call
took out.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import inspect
import logging
import sys
from typing import TYPE_CHECKING, Final

from loguru import logger


if TYPE_CHECKING:
    from collections.abc import Callable

    import loguru
    from loguru._handler import Handler

_original_remove: Final[Callable[[loguru.Logger, int | None], None]] = type(logger).remove

# sink -> (current handler id, the level it was added with)
protected: dict[Callable[[loguru.Message], None], tuple[int, int | str]] = {}


def _add(to: loguru.Logger, sink: Callable[[loguru.Message], None], level: int | str) -> int:
    # Without diagnose, which prints the values of variables in a traceback: this text goes out as an alert,
    # and they may be passwords. The other options can be set in the environment, for the console.
    return to.add(
        sink, level=level, filter=None, catch=False, diagnose=False, colorize=False, serialize=False, enqueue=False
    )


def protect(sink: Callable[[loguru.Message], None], *, level: int | str = "DEBUG") -> None:
    """Add ``sink`` to loguru and keep it there across ``logger.remove()``."""
    protected[sink] = (_add(logger, sink, level), level)


def unprotect(sink: Callable[[loguru.Message], None]) -> None:
    """Remove a protected sink for good; a no-op for a sink that is not (or no longer) protected."""
    entry = protected.pop(sink, None)
    if entry is not None:
        _original_remove(logger, entry[0])


@functools.wraps(_original_remove)
def _remove_keeping_protected(self: loguru.Logger, handler_id: int | None = None) -> None:
    _original_remove(self, handler_id)
    is_copy = getattr(self, "_core", None) is not getattr(logger, "_core", None)  # made by copy.deepcopy
    for sink, (current_id, level) in protected.items():
        if handler_id is None or (handler_id == current_id and not is_copy):
            new_id = _add(self, sink, level)
            if not is_copy:
                protected[sink] = (new_id, level)


def comes_from_loguru(record: logging.LogRecord) -> bool:
    """Whether loguru passes this on, with a handler such as the PropagateHandler in its README."""
    if not isinstance(getattr(record, "extra", None), dict):  # a program can have that in its own records as well
        return False
    frame = inspect.currentframe()
    while frame is not None and frame.f_globals.get("__name__") != "loguru._simple_sinks":
        frame = frame.f_back
    return frame is not None


def _console_handlers() -> dict[int, Handler]:
    """The handlers of loguru that write to the console, as far as can be told. All of this is private to loguru."""
    ours = {handler_id for handler_id, _ in protected.values()}
    found = {}
    for handler_id, handler in logger._core.handlers.items():  # type: ignore[attr-defined]
        sink = handler._sink
        target = getattr(sink, "_handler", None)  # of logging
        if handler_id in ours or type(sink).__name__ == "FileSink" or isinstance(target, logging.FileHandler):
            continue
        stream = getattr(target, "stream", None) or getattr(sink, "_stream", None)
        # Anything without a stream, such as a function, may print what it gets.
        if stream is None or handler._name in ("<stdout>", "<stderr>") or stream in (sys.stdout, sys.stderr):
            found[handler_id] = handler
    return found


def _lets_pass(handler: Handler, record: loguru.Record) -> bool:
    """Whether the filter of the program does. When that fails, loguru shows its error instead."""
    accept = handler._filter
    with contextlib.suppress(Exception):
        return accept is None or bool(accept(record))
    return False


def is_shown(record: loguru.Record) -> bool:
    """Whether loguru has shown this on the console."""
    with contextlib.suppress(AttributeError):
        handlers = [handler for handler in _console_handlers().values() if handler.levelno <= record["level"].no]
        return any(_lets_pass(handler, record) for handler in handlers)
    return True


def without_console() -> loguru.Logger:
    """The logger, for something that the console has shown already."""
    with contextlib.suppress(AttributeError, TypeError):
        core, console = copy.copy(logger._core), _console_handlers()  # type: ignore[attr-defined]
        core.handlers = {number: handler for number, handler in core.handlers.items() if number not in console}
        return type(logger)(core, *logger._options)  # type: ignore[attr-defined, call-arg]
    return logger


def patch_logger_remove() -> None:
    """Install the wrapper on loguru's Logger class; safe to call more than once."""
    type(logger).remove = _remove_keeping_protected  # type: ignore[method-assign]
