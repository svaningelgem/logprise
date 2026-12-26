from __future__ import annotations

import atexit
import concurrent.futures.thread  # noqa: F401  # registers the pool's shutdown hook before ours, so ours runs first
import contextlib
import copy
import functools
import html
import inspect
import logging
import math
import multiprocessing.process
import multiprocessing.util
import netrc  # noqa: F401  # else requests does it for the first alert, and a process forked right then waits for it forever
import os
import re
import sys
import sysconfig
import threading
import time
import traceback
from contextvars import ContextVar, copy_context
from functools import partial
from logging import StreamHandler
from pathlib import Path
from threading import get_ident
from typing import TYPE_CHECKING, ClassVar, Final, cast

import apprise.cli
import loguru
import loguru._logger
from apprise import NotifyType
from apprise.common import ConfigFormat, NotifyFormat, OverflowMode
from apprise.config.memory import ConfigMemory
from apprise.utils.disk import path_decode
from loguru import logger

from logprise._pool import PoolWorker
from logprise._sinks import comes_from_loguru, is_shown, patch_logger_remove, protect, without_console


if TYPE_CHECKING:
    import types
    from collections.abc import Callable, Iterator
    from typing import Any

    from apprise import AppriseAsset, AppriseConfig, ConfigBase, NotifyBase

    # What apprise.Apprise.add accepts, one at a time or as a list. dict values are apprise's own Any.
    _ServerSpec = str | dict[str, Any] | NotifyBase | AppriseConfig | ConfigBase

__all__ = ["appriser", "logger"]


# Sentinel for a send_notification argument that was not supplied. None is itself a
# meaningful value for body_format (it selects the preformatted-HTML default), so a
# distinct type is needed to tell "omitted" apart from "explicitly None" -- and a named
# type (rather than object()) lets it join the parameter annotations so mypy/stubtest pass.
class _UnsetType: ...


_UNSET: Final = _UnsetType()

# Attribute names used as markers on objects we do not own (loggers, the patched _log).
_INTERCEPTED_FLAG: Final = "_has_been_handled_by_interceptor"
_INTERCEPT_MARK: Final = "_intercepted_by_logprise"

# Set while an alert is being delivered, also in the threads that apprise uses for it.
_delivering: Final[ContextVar[bool]] = ContextVar("logprise_delivering", default=False)

# Who has taken each part of the alert that is being delivered, for a service that sends it to several recipients.
_parts: Final[ContextVar[dict[int, set[str]] | None]] = ContextVar("logprise_parts", default=None)

# The same for the part that is being sent right now.
_recipients: Final[ContextVar[set[str] | None]] = ContextVar("logprise_recipients", default=None)

# An alert that a service refuses for its length is sent in parts, and keeps about this many times the limit.
_MAX_PARTS: Final = 5

# How many seconds the end of the program waits for an alert that is still being sent.
_EXIT_TIMEOUT: Final = 30

# The plugin for pytest sets this in the environment, for the processes that a test starts.
_TEST_RUN: Final = "LOGPRISE_TEST_RUN"

# A section in a later file replaces the same section of an earlier one.
_CONFIG_PATHS: Final = ("/etc/logprise.conf", "~/.logprise.conf")

# A section header, perhaps with a comment after it. No valid line starts with "[", so the "]" may be missing.
# Something with a colon is a URL in brackets: as an unknown section it would be logged, password included.
_HEADER: Final = re.compile(r"\[([^\]:]*)\]?\s*([#;].*)?")

# A service URL, with or without apprise's tags in front: "ops=slack://...".
_SERVICE: Final = re.compile(r"([a-z0-9,_: \t-]*=)?\s*[a-z0-9]{1,32}://", re.IGNORECASE)

# apprise calls a service that has a time limit from a thread pool. That pool closes when the main script ends, and
# a forked process gets a copy without threads, so nothing would arrive any more. Without a limit it calls directly.
_asset: Final = partial(apprise.AppriseAsset, service_timeout=0)


@contextlib.contextmanager
def _without_time_limit(service: NotifyBase) -> Iterator[None]:
    """The same for a service that the program has made itself. Another thread may be sending to it as well."""
    original = vars(service.asset).get("_original", service.asset)
    service.asset = copy.copy(original)
    vars(service.asset).update(_service_timeout=0, _original=original)
    try:
        yield
    finally:
        service.asset = original


def _read_config(path: str) -> dict[str, list[str]]:
    """Read a logprise config: plain lines under ``[section]`` headers.

    Not configparser: that takes a service URL somebody forgot to indent for a setting, without any error.
    """
    sections: dict[str, list[str]] = {}
    name = "apprise"  # lines above the first header: an apprise text config is valid as it is
    for line in map(str.strip, Path(path).read_text(encoding="utf-8-sig").splitlines()):
        if header := _HEADER.fullmatch(line):
            name = header[1].strip().lower()
            sections.setdefault(name, [])
        elif line and not line.startswith(("#", ";")):
            sections.setdefault(name, []).append(line)
    return sections


def _main_file() -> str:
    """The script this process runs, or ``<stdin>``; empty for ``-c`` and whenever Python does not know it."""
    return getattr(sys.modules["__main__"], "__file__", None) or ""


def _is_worker_of_a_test() -> bool:
    """Whether a test has started this process with ``multiprocessing``."""
    is_starting = getattr(multiprocessing.process.current_process(), "_inheriting", False)  # it has no parent yet
    return _TEST_RUN in os.environ and (is_starting or multiprocessing.process.parent_process() is not None)


def _script_names(entry: str) -> set[str]:
    """What Python may call a script or folder that is listed under ``[ignore]``: nothing if it can never match."""
    if entry in ("<stdin>", "-c"):
        return {entry}
    path = os.path.expanduser(entry)
    if not os.path.isabs(path) or "\0" in path:
        return set()
    # Started from inside a symlinked folder, a script goes by its real path.
    return {path, os.path.realpath(path)}


def _text(value: object) -> str:
    """``str(value)``, also for something that cannot be turned into text."""
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__} that cannot be shown>"


@functools.lru_cache(maxsize=1024)
def _comparable(filename: str) -> str:
    """The full path of a source file. It takes a look at the disk, and every logging call needs that of some files."""
    path = Path(filename)
    with contextlib.suppress(OSError):  # one like "<stdin>" is not absolute, and the current folder may be gone
        path = path.resolve()
    return path.as_posix().lower()


def _steps_to_caller(frame: types.FrameType | None, record: logging.LogRecord) -> int:
    """How far above ``frame`` the place is that ``logging`` found for this record; 0 if it is not there.

    An error tracker can stand in between, and a call with a ``stacklevel`` names another place itself.
    """
    if record.pathname == __file__:  # another library has replaced Logger._log as well, without counting itself
        return 0
    place, steps = (record.pathname, record.lineno, record.funcName), 0
    while frame is not None:
        if (frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name) == place:
            return steps
        frame, steps = frame.f_back, steps + 1
    return 0


def _sender(record: dict[str, Any]) -> int:
    """The process that has to send this. loguru's own id does not tell: a process can log what it gets from another."""
    # A sink of the program can have put it into the buffer as it was.
    return cast("int", record["sent_by"] if "sent_by" in record else record["process"].id)


def _emptied(buffer: list[loguru.Message]) -> list[loguru.Message]:
    """A new buffer of the same kind: a program can have put in its own, such as a deque with a maximum length."""
    new = copy.copy(buffer)
    new.clear()
    return new


def _own_record(message: loguru.Message) -> loguru.Record | None:
    """The record of what this process has to send: not of what a fork inherited, nor of text that a program added."""
    record = getattr(message, "record", None)
    return record if record and _sender(record) == os.getpid() else None


def _is_sent_by_parent(message: loguru.Message) -> bool:
    """Whether a forked process inherited this, and its parent still runs: that has it waiting as well."""
    record = getattr(message, "record", None)
    return record is not None and _sender(record) == os.getppid()


def _has_ended_script(error: BaseException) -> bool:
    """Whether this came all the way up through the main script. Test runners and debuggers leave others behind."""
    frames = (frame for frame, _ in traceback.walk_tb(error.__traceback__))
    top = next((frame for frame in frames if frame.f_globals.get("__name__") != "runpy"), None)  # python -m
    return top is not None and top.f_globals.get("__name__") == "__main__" and top.f_code.co_name == "<module>"


def _tells_about(record: loguru.Record, crash: BaseException) -> bool:
    """Whether a hook of the program has logged what ended it, with the exception or just its text."""
    error = record["exception"]
    if error is not None and error.value is crash:
        return True
    is_in_hook = threading.current_thread() is threading.main_thread()  # where Python calls it
    return is_in_hook and (_text(crash) or type(crash).__name__) in record["message"]


def _is_about_a_delivery(record: loguru.Record) -> bool:
    """Whether this is about the alert that is being delivered.

    That must not become the next alert: its delivery is logged as well, and so on without end. An error that something
    else logs meanwhile may well be about something else, such as a signal that arrives.
    """
    is_ours = record["name"] == __name__ or record["extra"].get("_stdlib_logger") == "apprise"
    return _delivering.get() and (is_ours or record["level"].no < logging.ERROR)


def _is_console_handler(handler: logging.Handler) -> bool:
    """A StreamHandler writing to the process console: exactly what loguru's own stderr sink replaces.

    File handlers (StreamHandler subclasses over a file) and capture handlers over in-memory streams,
    such as pytest's, are the host's business and stay.
    """
    stream = getattr(handler, "stream", None)
    return (
        isinstance(handler, StreamHandler)
        and stream is not None
        and stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__)
    )


def _strip_console_handlers(start: logging.Logger) -> None:
    """Remove console handlers from ``start`` and every ancestor up to the root logger."""
    current: logging.Logger | None = start
    while current is not None:
        for handler in current.handlers.copy():
            if _is_console_handler(handler):
                current.removeHandler(handler)
        current = current.parent


def _ensure_intercepted(target: logging.Logger) -> None:
    """Attach an InterceptHandler to ``target`` unless it already has one."""
    if not any(isinstance(h, InterceptHandler) for h in target.handlers):
        target.addHandler(InterceptHandler())


# Intercept standard logging calls and forward them to loguru
class InterceptHandler(logging.Handler):
    LOGGING_FILENAMES: ClassVar[set[str]] = {
        Path(logging.__file__).parent.resolve().absolute().as_posix().lower(),
        # Path(apprise.__file__).parent.resolve().absolute().as_posix().lower(),
        # Path(loguru.__file__).parent.resolve().absolute().as_posix().lower(),
    }
    CURRENT_FILENAME: ClassVar[str] = Path(__file__).resolve().absolute().as_posix().lower()

    def _should_ignore_this_frame(self, frame: types.FrameType) -> bool:
        filename = _comparable(frame.f_code.co_filename)
        if filename == self.CURRENT_FILENAME:
            return True
        if "jetbrains/intellij" in filename:
            return True
        if filename.endswith("<string>"):
            return True

        return any(skip_path in filename for skip_path in self.LOGGING_FILENAMES)

    def emit(self, record: logging.LogRecord) -> None:
        # Skip if this is a propagated record we've already handled
        if hasattr(record, "_has_been_handled_by_interceptor") or comes_from_loguru(record):
            return

        # Mark record as handled to prevent duplicate processing
        record._has_been_handled_by_interceptor = True

        # logging promises never to raise out of a logging call: every stdlib handler routes a failure
        # in its own emit() to handleError(). Keep that promise here too, otherwise a failing loguru sink
        # unwinds through the host's logging.error(...) call instead of printing a logging error.
        try:
            self._forward(record)
        except Exception:
            self.handleError(record)

    def _forward(self, record: logging.LogRecord) -> None:
        # Get corresponding Loguru level if it exists
        level: int | str
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # Find the frame that made the logging call. Start from this very frame and count every
        # frame skipped: loguru's depth=N means "N frames above the caller of log()", and that
        # caller is this method. logging.currentframe() is unsuitable as a start: it returns the
        # frame 3 levels up on Python <= 3.10 but 1 level up on 3.11+, so a fixed offset is wrong
        # on one of them and overshoots shallow stacks ("call stack is not deep enough").
        frame, depth = inspect.currentframe(), 0
        while frame is not None and self._should_ignore_this_frame(frame):
            frame = frame.f_back
            depth += 1
        if frame is None:
            depth = 0  # walked off the top (e.g. python -c): attribute to this handler rather than raise
        depth += _steps_to_caller(frame, record)

        # Carry the originating stdlib logger name: sinks (the pytest plugin, user sinks) can then tell a
        # forwarded record from a native loguru call and keep the name the host's filters key on.
        logger_opt = logger.bind(_stdlib_logger=record.name).opt(depth=depth, exception=record.exc_info)
        try:
            message = record.getMessage()
        except Exception:  # the arguments do not fit the text
            self.handleError(record)
            message = f"{_text(record.msg)} {_text(record.args)}"
        logger_opt.log(level, message)


# Custom Appriser class to manage notifications
class Appriser:
    """A wrapper around Apprise to accumulate logs and send notifications."""

    _logged_crash: ClassVar[BaseException | None] = None  # by our own hook, or by one of the program
    _original_excepthook: Callable[[type[BaseException], BaseException, types.TracebackType | None], None] | None = None
    _original_threading_excepthook: Callable[[threading.ExceptHookArgs], object] | None = None

    def __init__(
        self,
        *,
        apprise_trigger_level: int | str | loguru.Level = "ERROR",
        recursion_depth: int = apprise.cli.DEFAULT_RECURSION_DEPTH,
        first_error_delay: float = 60,
        flush_interval: float = 3600,
        notify_type: str | NotifyType = NotifyType.WARNING,
        body_format: str | NotifyFormat | None = NotifyFormat.TEXT,
    ) -> None:
        self._installed: bool = False
        self._pid: int = os.getpid()
        self._flush_thread: threading.Thread | None = None
        self._stop_event: threading.Event = threading.Event()
        self._flushing: threading.Lock = threading.Lock()  # held while an alert is sent that the exit has to wait for
        self._flushing_thread: int = 0  # the one that holds it
        self._has_crash: bool = False  # another thread has crashed meanwhile
        self._last_flush: float = 0  # or the start of the flush thread
        self._loading: threading.RLock = threading.RLock()  # held while apprise reads its config files
        self._interruption: BaseException | None = None  # what stopped this process right after it was forked
        self._pool_worker: PoolWorker | None = None  # if this process is one

        # Internal variables
        self._notification_level: int = loguru.logger.level("ERROR").no  # The default
        self.notification_level = apprise_trigger_level  # Let the property handle the conversion

        self._first_error_delay: int | float = 60  # The default
        self.first_error_delay = first_error_delay  # Let the property handle the conversion

        self._flush_interval: int | float = 3600  # The default
        self.flush_interval = flush_interval  # Let the property handle the conversion

        # Notification rendering defaults, used by every send_notification (including the
        # automatic flush/cleanup/exception paths). Reassign these to change how the
        # accumulated logs are delivered, e.g. ``appriser.body_format = NotifyFormat.TEXT``
        # for plain-text channels (see send_notification for what body_format=None means).
        self.notify_type: str | NotifyType = notify_type
        self.body_format: str | NotifyFormat | None = body_format

        self.recursion_depth: int = recursion_depth
        self.apprise_obj: apprise.Apprise = apprise.Apprise(asset=_asset())
        self.buffer: list[loguru.Message] = []
        self._ignored_scripts: set[str] = set()
        self._main_file: str = _main_file()

    def install(self) -> None:
        """Arm every process-global side effect of this Appriser.

        Constructing an :class:`Appriser` only sets up instance-local state.
        This method installs the logging interception, the sys/threading
        exception hooks, the loguru removal prevention, the atexit cleanup, and
        starts the periodic flush thread. It is idempotent: calling it more than
        once is a no-op.
        """
        if self._installed:
            return
        self._installed = True

        self._load_default_config_paths()
        self._load_logprise_config()
        if _is_worker_of_a_test():
            self.apprise_obj.clear()  # the plugin for pytest can only do that in its own process
            self._ignored_scripts.clear()
        elif "logprise.pytest_plugin" not in sys.modules:
            os.environ.pop(_TEST_RUN, None)  # a test has started this program, but the workers of that are its own
        self._setup_interception_handler()
        self._setup_sys_exception_hook()
        self._setup_threading_exception_hook()
        self._setup_process_exception_hook()
        self._setup_recipient_tracking()
        self._start_periodic_flush()
        self._setup_forked_processes()
        self._setup_at_exit_cleanup()
        self._setup_removal_prevention()

    def _setup_removal_prevention(self) -> None:
        patch_logger_remove()
        protect(self.accumulate_log)

    def _setup_at_exit_cleanup(self) -> None:
        # A service with a time limit, which one made by the host has, is called from a thread pool. The
        # pool takes no work once its own shutdown hook has run, which is before any atexit callback: a
        # flush from atexit fails, and apprise reports that only at WARNING. threading's shutdown hooks
        # run last-registered first, so this flush comes before the pool's. The atexit cleanup still
        # restores the hooks and flushes what was logged after this point.
        threading._register_atexit(self._flush_at_exit)  # type: ignore[attr-defined]  # private; concurrent.futures uses it too
        atexit.register(self.cleanup)

    def _load_default_config_paths(self) -> None:
        """Use the config files of apprise's command line, in the same way."""
        # os.path.isfile answers False for a path this user may not look at, where Path.is_file can raise
        paths = [path for path in map(path_decode, apprise.cli.DEFAULT_CONFIG_PATHS) if os.path.isfile(path)]
        self.apprise_obj.add(apprise.AppriseConfig(paths, asset=_asset(), recursion=self.recursion_depth))

    def _load_logprise_config(self) -> None:
        """Read the services and the ignored scripts. A broken file is reported and skipped."""
        sections: dict[str, list[str]] = {"apprise": [], "ignore": []}
        known = set(sections)
        # Without a config there is nothing to report. That includes a home this user may not enter: a service
        # that was started by root often keeps root's.
        for path in filter(os.path.exists, map(os.path.expanduser, _CONFIG_PATHS)):
            if os.name == "nt" and not os.path.splitdrive(path)[0]:
                continue  # /etc on the current drive: any user may create that, and would get the alerts of the others
            try:
                sections |= _read_config(path)
            except (OSError, UnicodeDecodeError) as e:
                logger.warning(f"Skipping the logprise config {path}: {e}")
        if unknown := sections.keys() - known:
            logger.warning(f"Unknown sections in the logprise config: {', '.join(sorted(unknown))}")

        # A line that cannot be used is not quoted: it may be a service URL, password included, and what is
        # logged can go out to the other services.
        for number, script in enumerate(sections["ignore"], start=1):
            if names := _script_names(script):
                self._ignored_scripts |= names
            else:
                logger.warning(
                    f"Skipping script {number} under [ignore] in the logprise config: not <stdin>, -c or a full path"
                )
        for number, service in enumerate(sections["apprise"], start=1):
            if _SERVICE.match(service):
                # Not add_config(): that logs the line, password included, at DEBUG.
                config = ConfigMemory(content=service, format=ConfigFormat.TEXT, asset=self.apprise_obj.asset)  # type: ignore[no-untyped-call]
                self.apprise_obj.add(config)
            else:
                # Not left to apprise either: it would quote the line in an error.
                logger.warning(f"Skipping service {number} under [apprise] in the logprise config: not a service URL")

    def _setup_interception_handler(self) -> None:
        # The root logger keeps everything the host gave it: its level (the apprise trigger level is a
        # notification threshold, not a log level; passing it as basicConfig(level=...) once dropped every
        # record below ERROR, #170) and its non-console handlers. basicConfig(force=True) would close and
        # remove a host FileHandler; only console handlers go, since loguru's own stderr sink replaces them.
        root = logging.getLogger()
        _strip_console_handlers(root)
        _ensure_intercepted(root)

        # Typed loosely on purpose: another library may have replaced it.
        original_method: Callable[..., None] = logging.Logger._log

        # Check if already intercepted by our method
        if hasattr(original_method, _INTERCEPT_MARK):
            return

        @functools.wraps(original_method)
        def new_log_method(
            self: logging.Logger,
            level: int,
            msg: object,
            args: object,
            *by_position: object,
            **others: object,
        ) -> None:
            # Every call: logging.config.dictConfig/fileConfig replace a logger's handlers wholesale, so a
            # handler attached only once would be gone for good. Re-attaching is cheap and keeps the
            # logger intercepted however often the host reconfigures logging.
            _ensure_intercepted(self)

            # Once per logger: console handlers on it and its ancestors would print every record a second
            # time next to loguru's output, so they go. Everything else (file handlers, capture handlers,
            # propagation) is the host's and stays, and doing this once means later host changes stick.
            if not getattr(self, _INTERCEPTED_FLAG, False):
                setattr(self, _INTERCEPTED_FLAG, True)
                _strip_console_handlers(self)

            others |= zip(("exc_info", "extra", "stack_info", "stacklevel"), by_position, strict=False)
            # One level more, or the host's own handlers take this function for the caller.
            others["stacklevel"] = cast("int", others.get("stacklevel", 1)) + 1
            return original_method(self, level, msg, args, **others)

        # Mark our wrapper with a custom attribute
        setattr(new_log_method, _INTERCEPT_MARK, True)
        logging.Logger._log = new_log_method  # type: ignore[method-assign]

    def _setup_sys_exception_hook(self) -> None:
        """Set up a hook to capture uncaught exceptions."""
        self._original_excepthook = hook = sys.excepthook

        # We want the original one, not go through multiple Appriser objects!
        while (
            isinstance(hook, partial)
            and hook.func.__name__ == self._handle_uncaught_sys_exception.__name__
            and isinstance(hook.keywords, dict)
            and "original_excepthook" in hook.keywords
        ):
            hook = hook.keywords["original_excepthook"]

        sys.excepthook = partial(self._handle_uncaught_sys_exception, original_excepthook=hook)

    def _setup_threading_exception_hook(self) -> None:
        """Set up a hook to capture uncaught exceptions."""
        self._original_threading_excepthook = hook = threading.excepthook

        # We want the original one, not go through multiple Appriser objects!
        while (
            isinstance(hook, partial)
            and hook.func.__name__ == self._handle_uncaught_threading_exception.__name__
            and isinstance(hook.keywords, dict)
            and "original_excepthook" in hook.keywords
        ):
            hook = hook.keywords["original_excepthook"]

        threading.excepthook = partial(self._handle_uncaught_threading_exception, original_excepthook=hook)

    def _setup_process_exception_hook(self) -> None:
        """Set up a hook to capture what ends a ``multiprocessing`` worker, which never gets to sys.excepthook."""
        original_method: Callable[..., int] = multiprocessing.process.BaseProcess._bootstrap  # type: ignore[attr-defined]

        # Check if already intercepted by our method
        if hasattr(original_method, _INTERCEPT_MARK):
            return

        @functools.wraps(original_method)
        def new_bootstrap(self: multiprocessing.process.BaseProcess, *args: object, **kwargs: object) -> int:
            if appriser._interruption is not None:  # not raised here: this still has to clear what it inherited
                self.run = appriser._raise_interruption  # type: ignore[method-assign]
            # This runs in the worker. A Pool passes on the errors of its tasks, and replaces a worker that dies: one
            # with a broken initializer would alert without end.
            target = getattr(self, "_target", None)
            if getattr(target, "__module__", None) != "multiprocessing.pool":
                self.run = partial(Appriser._run_worker, self.run)  # type: ignore[method-assign]
            elif getattr(target, "__name__", None) == "worker" and os.name != "nt":  # Windows stops it without a signal
                appriser._pool_worker = PoolWorker(
                    self,
                    has_errors=appriser._has_something_to_send,
                    send=appriser._send_in_turn,
                    timeout=_EXIT_TIMEOUT,
                )
            try:
                return original_method(self, *args, **kwargs)
            except BaseException:  # a signal handler of the program has cut off the end, where the errors are sent
                appriser._flush_at_exit()
                raise

        setattr(new_bootstrap, _INTERCEPT_MARK, True)
        multiprocessing.process.BaseProcess._bootstrap = new_bootstrap  # type: ignore[attr-defined]

    @staticmethod
    def _run_worker(run: Callable[[], object]) -> None:
        """Log the exception that ends a worker process. The flush at exit sends it."""
        try:
            run()
        except Exception as e:
            name = multiprocessing.process.current_process().name
            logger.opt(exception=True).error(f"Uncaught exception in process {name}: {type(e).__name__}: {_text(e)}")
            raise

    def _raise_interruption(self) -> None:
        raise cast("BaseException", self._interruption)

    def _has_something_to_send(self) -> bool:
        return bool(self.buffer) or self._flushing.locked()

    def _setup_recipient_tracking(self) -> None:
        """Note who takes which part of an alert. apprise only says whether everybody has all of it."""
        original_send: Callable[..., bool] | None = getattr(apprise.NotifyBase, "_timed_send", None)
        original_mark: Callable[..., None] = apprise.NotifyBase.mark_delivered

        # Check if already intercepted by our method, or if a new apprise has no such private method
        if original_send is None or hasattr(original_send, _INTERCEPT_MARK):
            return

        @functools.wraps(original_send)
        def new_send(self: NotifyBase, **kwargs: object) -> bool:
            parts = _parts.get()
            if parts is not None:  # else the program itself uses apprise
                _recipients.set(parts.setdefault(cast("int", kwargs.get("index", 0)), set()))
            return original_send(self, **kwargs)

        @functools.wraps(original_mark)
        def new_mark_delivered(self: NotifyBase, key: object, per_message: bool = False) -> None:
            recipients = _recipients.get()
            if recipients is not None and not per_message:  # per message: something on the side, such as an icon
                recipients.add(repr(key))
            original_mark(self, key, per_message)

        setattr(new_send, _INTERCEPT_MARK, True)
        apprise.NotifyBase._timed_send = new_send  # type: ignore[method-assign]
        apprise.NotifyBase.mark_delivered = new_mark_delivered  # type: ignore[method-assign]

    def _setup_forked_processes(self) -> None:
        multiprocessing.util.register_after_fork(self, Appriser._drop_inherited_logs)
        with contextlib.suppress(AttributeError):  # Windows cannot fork
            # Not while another thread reads the config files: the new process would never see all services.
            os.register_at_fork(
                before=self._loading.acquire,
                after_in_parent=self._loading.release,
                after_in_child=self._loading.release,
            )
            os.register_at_fork(after_in_child=self._restart_periodic_flush)

    def _drop_inherited_logs(self) -> None:
        """Called in a forked worker, whose parent sends these logs itself."""
        if os.getpid() != self._pid:  # else it is the worker that logged them, while it was starting
            self.clear()

    def _restart_periodic_flush(self) -> None:
        """Called in every forked process: threads do not survive a fork."""
        self._flushing = threading.Lock()  # a thread of the parent may have been holding it
        self._flushing_thread = 0
        self._interruption = None
        if self._stop_event.is_set():
            return
        try:
            self._start_periodic_flush()
        except RuntimeError:  # no more threads: the end of this process sends its errors as well
            raise
        except BaseException as e:  # from a signal handler; Python ignores it here, and this process would go on
            self._interruption = e
            raise

    _STDLIB_BACKPORTS: ClassVar[frozenset[str]] = frozenset(
        {
            "exceptiongroup",  # stdlib in 3.11+
            "importlib_metadata",  # stdlib in 3.8+
            "importlib_resources",  # stdlib in 3.9+
            "typing_extensions",  # backport of typing features
            "tomli",  # tomllib in 3.11+
        }
    )

    @staticmethod
    def _is_method_in_stdlib(method: Callable[..., object]) -> bool:
        # A functools.partial has no module of its own: attribute lookup falls through to its type and
        # answers "functools", which would make any host hook bound with partial look like the stdlib one.
        while isinstance(method, partial):
            method = method.func
        module = inspect.getmodule(method)
        if not module:
            return False

        top_level = (getattr(method, "__module__", None) or "").split(".", maxsplit=1)[0]

        if top_level in sys.stdlib_module_names or top_level in Appriser._STDLIB_BACKPORTS:
            return True

        if not hasattr(module, "__file__") or not module.__file__:
            return True

        module_path = Path(module.__file__).resolve().absolute()

        if "site-packages" in module_path.parts or "dist-packages" in module_path.parts:
            return False

        all_paths = sysconfig.get_paths()
        for check_this in ["stdlib", "platstdlib"]:
            path = Path(all_paths[check_this]).resolve().absolute()
            if module_path.is_relative_to(path):
                return True

        return False

    @staticmethod
    def _log_crash(
        text: str, exception: tuple[type[BaseException], BaseException | None, types.TracebackType | None]
    ) -> bool:
        """Log what has ended the program or a thread. Returns whether the console shows it."""
        records: list[loguru.Record] = []
        logger.patch(records.append).opt(exception=exception).error(text)
        return any(map(is_shown, records))

    def _handle_uncaught_sys_exception(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_traceback: types.TracebackType | None,
        original_excepthook: Callable[[type[BaseException], BaseException, types.TracebackType | None], None],
    ) -> None:
        """Handle uncaught exceptions by logging and sending notifications."""
        is_shown_already = self._log_crash(
            f"Uncaught exception: {exc_type.__name__}: {_text(exc_value)}", (exc_type, exc_value, exc_traceback)
        )

        self.send_notification()

        if not is_shown_already or not self._is_method_in_stdlib(original_excepthook):
            original_excepthook(exc_type, exc_value, exc_traceback)

    def _handle_uncaught_threading_exception(
        self,
        args: threading.ExceptHookArgs,
        /,
        original_excepthook: Callable[[threading.ExceptHookArgs], object],
    ) -> None:
        """Handle uncaught exceptions by logging and sending notifications."""
        is_of_python = self._is_method_in_stdlib(original_excepthook)
        # threading.excepthook silently ignores SystemExit: ending a thread with sys.exit() is not an error.
        if args.exc_type is not SystemExit:
            is_shown_already = self._log_crash(
                f"Uncaught exception in thread {args.thread.name if args.thread else get_ident()}:"
                f" {args.exc_type.__name__}: {_text(args.exc_value)}",
                (args.exc_type, args.exc_value, args.exc_traceback),
            )

            # First: the program can end once the alert is out, and Python can abort if a thread still prints then.
            if is_of_python and not is_shown_already:
                original_excepthook(args)

            self._has_crash = True
            if not self._flushing.locked():  # else that thread sends it too. Its service may be waiting for this one.
                self._send_in_turn()

        if not is_of_python:
            original_excepthook(args)

    @property
    def first_error_delay(self) -> int | float:
        return self._first_error_delay

    @first_error_delay.setter
    def first_error_delay(self, value: float) -> None:
        """Set how long the first error waits for others to join it."""
        if not isinstance(value, int | float) or value <= 0:
            raise ValueError(f"First error delay must be a positive number, got {value}")

        if self._first_error_delay != value:
            self._first_error_delay = value
            self._apply_timing()

    @property
    def flush_interval(self) -> int | float:
        return self._flush_interval

    @flush_interval.setter
    def flush_interval(self, value: float) -> None:
        """Set the flush interval."""
        if not isinstance(value, int | float) or value <= 0:
            raise ValueError(f"Flush interval must be a positive number, got {value}")

        if self._flush_interval != value:
            self._flush_interval = value
            self._apply_timing()

    def _apply_timing(self) -> None:
        """Have the flush thread use the new times."""
        if self._installed:
            self.stop_periodic_flush()
            self._start_periodic_flush(self._last_flush)

    def _has_error(self) -> bool:
        """Whether an error is waiting that can go out early."""
        records = filter(None, map(_own_record, list(self.buffer)))
        # Without a service, an early flush would only throw the error away: one may still be added.
        return any(record["level"].no >= logging.ERROR for record in records) and bool(self._listed_services)

    def _deadline(self) -> float:
        """When the waiting messages go out at the latest."""
        self._last_flush = min(self._last_flush, time.time())  # the clock may have been set back
        has_error, deadline = self._has_error(), math.inf
        for message in list(self.buffer):  # a deque must not grow meanwhile
            since, delay = self._last_flush, self._flush_interval
            if record := _own_record(message):
                logged = min(record["time"].timestamp(), time.time())  # the clock may have been set back
                if has_error and record["level"].no >= logging.ERROR:
                    since, delay = logged, min(self._first_error_delay, self._flush_interval)
                else:
                    since = max(logged, since)
            deadline = min(deadline, since + delay)
        return deadline

    def _periodic_flush(self, stop_event: threading.Event | None = None, last_flush: float = 0) -> None:
        """Flush the log buffer until ``stop_event`` (this thread's own) is set.

        The first error goes out after ``first_error_delay``. After an alert about an error, the next one waits for
        ``flush_interval``, as all other messages do.
        """
        stop_event = stop_event or self._stop_event
        self._last_flush = last_flush or time.time()
        # An error does not wake this thread, so it looks often enough to be in time for one.
        look_again = min(self._first_error_delay, self._flush_interval)
        while True:
            time_left = self._deadline() - time.time()
            if stop_event.wait(min(time_left, look_again)):
                break
            if self.buffer and time_left <= look_again:
                has_error = self._has_error()
                self._send_in_turn()
                self._last_flush = time.time()
                if has_error and stop_event.wait(self._flush_interval):
                    break

    def _start_periodic_flush(self, last_flush: float = 0) -> None:
        """Start the periodic flush thread. One that replaces another needs the time of the last flush."""
        # Every thread gets its own stop event. Reusing one and clearing it here revived a previous
        # thread that had been told to stop but was still inside a slow send when the join timed out,
        # leaving two threads flushing the same buffer.
        self._stop_event = threading.Event()
        self._flush_thread = threading.Thread(
            target=self._periodic_flush, args=(self._stop_event, last_flush), daemon=True, name="logprise-flush"
        )
        self._flush_thread.start()

    def add(
        self,
        servers: _ServerSpec | list[_ServerSpec],
        asset: AppriseAsset | None = None,
        tag: list[str] | None = None,
    ) -> bool:
        """
        Adds one or more server URLs into our list.

        This is a direct wrapper around the `apprise.Apprise.add()` method.
        For detailed documentation, see:
        https://github.com/caronc/apprise/wiki/Development_API#add-add-a-new-notification-service-by-urls

        Returns:
            True if the server(s) were added successfully, False otherwise.
        """

        return self.apprise_obj.add(services=servers, asset=asset, tag=tag)

    @property
    def _listed_services(self) -> list[NotifyBase]:
        """Every service, as often as the config files and the code list it."""
        # apprise reads its config files when they are first needed. Another thread sees no services until it is done.
        with self._loading:
            try:
                return list(self.apprise_obj)
            except BaseException:  # such as a stop signal: apprise would take what it has read by now for all there is
                for entry in self.apprise_obj.services:
                    for config in getattr(entry, "configs", [entry]):
                        if isinstance(config, apprise.ConfigBase):
                            config.clear_cache()
                raise

    @property
    def _services(self) -> list[NotifyBase]:
        """Every service once, however often the config files and the code list it."""
        with self._loading:
            services = list(self.apprise_obj.find())  # that also makes the ones from a template in apprise's own config
        unique: dict[object, NotifyBase] = {}
        for service in services:
            # Not url_id(): that is the same for two recipients on one account. A custom service may leave its
            # recipients out of url() as well, so only apprise's own services can be duplicates.
            is_apprises_own = type(service).__module__.startswith("apprise.plugins.")
            unique.setdefault(service.url() if is_apprises_own else id(service), service)  # type: ignore[no-untyped-call]
        return list(unique.values())

    def __reduce__(self) -> str:
        """For loguru's logger, which can be copied and sent to other processes, and holds on to this object."""
        return "appriser"

    def clear(self) -> None:
        """Discard any buffered logs that have not been sent yet."""
        self.buffer.clear()

    def stop_periodic_flush(self) -> None:
        """Stop the periodic flush thread."""
        if self._flush_thread and self._flush_thread.is_alive():
            self._stop_event.set()
            self._flush_thread.join(timeout=1.0)  # Wait for thread to terminate

    def cleanup(self) -> None:
        """Clean up resources and send any pending notifications."""
        if not self._installed:
            return  # nothing was armed, so there is nothing to flush and no hooks of ours to restore

        self.stop_periodic_flush()

        # Always flush: a batch the exception hooks already delivered leaves an empty buffer (a no-op
        # here), and one they could not deliver gets its retry.
        self._flush_at_exit()

        sys.excepthook = self._original_excepthook or sys.__excepthook__
        threading.excepthook = self._original_threading_excepthook or threading.__excepthook__

    @staticmethod
    def _log_missed_crash() -> None:
        """Log what ended the script when something else has taken over ``sys.excepthook``, as rich and Typer do.

        They have shown it already, and may have left out the values of variables on purpose.
        """
        crash = getattr(sys, "last_value", None)  # Python sets this before it calls any hook
        if crash is None or isinstance(crash, KeyboardInterrupt) or crash is Appriser._logged_crash:
            return
        if _has_ended_script(crash):
            without_console().opt(exception=crash).error(f"Uncaught exception: {type(crash).__name__}: {_text(crash)}")

    def _flush_at_exit(self) -> None:
        self._log_missed_crash()
        if self._pool_worker:
            self._pool_worker.end()
        else:
            self._send_in_turn()

    def _send_in_turn(self) -> None:
        """Send what is waiting, after the alert that another thread may be sending. The exit waits for both."""
        if self._flushing_thread == get_ident():  # a signal handler has interrupted this very thread
            self.send_notification()
            return
        is_locked = self._flushing.acquire(timeout=_EXIT_TIMEOUT)
        if is_locked:
            self._flushing_thread = get_ident()
        self._has_crash = False
        try:
            self.send_notification()
            if self._has_crash:  # once: the service itself can be what makes a thread crash every time
                self.send_notification()
        finally:
            if is_locked:
                self._flushing_thread = 0
                self._flushing.release()

    @property
    def notification_level(self) -> int:
        return self._notification_level

    @notification_level.setter
    def notification_level(self, value: int | str | loguru.Level) -> None:
        """Set the minimum log level for triggering notifications."""
        if isinstance(value, int):
            self._notification_level = value
        elif isinstance(value, str):
            self._notification_level = logger.level(value).no
        elif isinstance(value, loguru._logger.Level):
            self._notification_level = value.no
        else:
            raise TypeError(f"'{value}' is {type(value)}, expecting int/str/Level")

    def accumulate_log(self, message: loguru.Message) -> None:
        """Accumulate logs that meet or exceed the notification level, unless this script is ignored."""
        level, crash = message.record["level"].no, getattr(sys, "last_value", None)
        # Only if this alerts somebody, or is an error at least, as our own message about a crash is.
        if crash is not None and level >= min(self.notification_level, logging.ERROR):
            if _tells_about(message.record, crash):
                Appriser._logged_crash = crash
        if level < self.notification_level or _is_about_a_delivery(message.record):
            return
        # A worker process gets to know the script after it has imported this module, and Python forgets the script
        # as soon as it has ended.
        self._main_file = _main_file() or self._main_file
        script = Path(os.path.normpath(self._main_file or (sys.argv or [""])[0]))
        if not any(script.is_relative_to(ignored) for ignored in self._ignored_scripts):
            # The text has the traceback already. Until this goes out, the exception would keep every variable alive.
            message.record = {**message.record, "exception": None, "sent_by": os.getpid()}  # type: ignore[typeddict-unknown-key]
            self.buffer.append(message)

    def send_notification(
        self,
        title: str = "Script Notifications",
        notify_type: str | NotifyType | _UnsetType = _UNSET,
        body_format: str | NotifyFormat | _UnsetType | None = _UNSET,
    ) -> None:
        """
        Send a single notification with all accumulated logs.

        ``notify_type`` and ``body_format`` fall back to the instance attributes (set in
        ``__init__`` or reassigned directly) when omitted, so the automatic flush,
        cleanup, and exception paths honour them too. ``None`` is a meaningful value for
        ``body_format`` (it selects the preformatted-HTML default below), so the sentinel
        ``_UNSET`` — not ``None`` — marks "argument not supplied".

        With ``body_format=None`` the logs are delivered as a preformatted HTML ``<pre>``
        block so whitespace survives verbatim. Pass an explicit format
        (e.g. ``NotifyFormat.TEXT`` / ``MARKDOWN`` / ``HTML``) to override.
        """
        if isinstance(notify_type, _UnsetType):
            notify_type = self.notify_type
        if isinstance(body_format, _UnsetType):
            body_format = self.body_format

        # Detach the batch before delivering. Records that arrive while a send is in flight (the flush
        # thread runs concurrently with the host, and a target's own error logging is intercepted
        # straight back here) then land in the fresh buffer instead of being wiped after the send.
        batch, self.buffer = self.buffer, _emptied(self.buffer)
        try:
            batch = batch if isinstance(batch, list) else list(batch)
            self._deliver_batch(batch, title, notify_type, body_format)
        finally:  # also after a stop signal or Ctrl+C, which has to end the program
            self._put_back(batch)

    def _put_back(self, batch: list[loguru.Message]) -> None:
        """Add these messages again, ahead of whatever accumulated meanwhile."""
        if isinstance(self.buffer, list):
            self.buffer[:0] = batch
            return
        with contextlib.suppress(IndexError):  # a deque that is full: the oldest messages do not fit any more
            for message in reversed(batch):
                self.buffer.insert(0, message)

    def _deliver_batch(
        self,
        batch: list[loguru.Message],
        title: str,
        notify_type: str | NotifyType,
        body_format: str | NotifyFormat | None,
    ) -> None:
        """Send these messages to every service. Those that nobody has taken in the end are still in the list."""
        batch[:] = [message for message in batch if not _is_sent_by_parent(message)]
        if not batch:
            logger.trace("No logs to send")
            return

        if not self._listed_services:
            # No services configured: skip notifying so apprise doesn't log
            # "There are no service(s) to notify" for every flush. Drop the
            # detached batch too -- services should have been configured by now,
            # and there is nowhere to deliver them, so keeping them only leaks memory.
            logger.trace("No notification services configured; discarding buffered logs")
            batch.clear()
            return

        # Format the buffered logs into a single message. Some services fail on text that is not valid Unicode.
        message = "".join(batch).replace("\r", "").encode("utf-8", "backslashreplace").decode("utf-8")

        # Deliver to each target separately. Apprise.notify() collapses every target into a single
        # bool, so one unreachable target would keep the buffer forever and re-send the whole backlog
        # to the healthy targets on every flush (#167). The batch is done as soon as any target took
        # it; a batch nobody could deliver goes back for the next attempt.
        token = _delivering.set(True)
        try:
            for service in self._services:
                try:
                    if self._deliver(service, message, title, notify_type, body_format):
                        batch.clear()
                except Exception as e:
                    logger.warning(f"Failed to send notification: {e}")
            if batch:
                logger.warning(
                    f"No notification target took the {len(batch)} buffered log record(s);"
                    " keeping them for the next flush"
                )
        finally:
            _delivering.reset(token)

    @staticmethod
    def _deliver(
        service: NotifyBase,
        message: str,
        title: str,
        notify_type: str | NotifyType,
        body_format: str | NotifyFormat | None,
    ) -> bool:
        """Send one message to one service, in parts if the service refuses it for its length."""

        def notify(text: str) -> bool:
            # Default path: deliver the logs as a preformatted HTML block. apprise's TEXT->HTML
            # conversion escapes every space to &nbsp; (apprise.URLBase.escape_html), which mangles
            # copy-pasted shell commands and indented tracebacks in the HTML alternative most mail
            # clients display. A <pre> block preserves whitespace verbatim and stops Markdown from
            # interpreting traceback tokens (e.g. __init__, *args). An explicit body_format opts out.
            body, resolved_format = text, body_format
            if resolved_format is None:
                body, resolved_format = f"<pre>{html.escape(text)}</pre>", NotifyFormat.HTML
            parts: dict[int, set[str]] = {}
            context = copy_context()
            context.run(_parts.set, parts)
            with _without_time_limit(service):
                result = context.run(
                    apprise.Apprise(services=service).notify,
                    title=title,
                    notify_type=notify_type,
                    body=body,
                    body_format=resolved_format,
                )
            if service.optional:  # to apprise it is a success then, whatever happened
                success = any(attempt for outcome in result.results for attempt in outcome.attempts)
            else:
                success = bool(result)
            # One of several recipients is enough, if it has every part. Otherwise it gets this alert again and again
            # when another is gone. A single one does not count here: some services also note the steps they take.
            is_group = len(service) > service.retry + 1  # apprise counts every recipient once for each attempt
            return success or (is_group and bool(parts) and bool(set.intersection(*parts.values())))

        if notify(message):
            return True

        # Whole first: some services take far more than the limit apprise has for them.
        limit = service.body_maxlen
        too_long = 0 < limit < len(f"{title}\r\n{message}")
        if not too_long or service.overflow_mode != OverflowMode.UPSTREAM:
            return False

        # Not in as many parts as it takes: every SMS costs money, and some services pause between two messages.
        half = _MAX_PARTS * limit // 2
        if len(message) > 2 * half:
            message = f"{message[:half]}\n[...]\n{message[-half:]}"
        service.overflow_mode = OverflowMode.SPLIT
        try:
            return notify(message)
        finally:
            service.overflow_mode = OverflowMode.UPSTREAM


appriser = Appriser()
appriser.install()
