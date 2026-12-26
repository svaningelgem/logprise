"""Pytest plugin: make loguru output visible to pytest's log capture.

logprise routes every record through loguru, and loguru bypasses ``logging``
entirely, so neither pytest's ``caplog`` fixture nor the "Captured log call"
section of a failure report would see anything on their own. This plugin adds
one session-wide loguru sink that hands each message to pytest's capture
handlers, which are on the root logger in every test phase. A handler that gets
the message by itself is skipped. That is the case for most standard-library
records that logprise intercepted: pytest already captured the original, with
the right name, path and filters applied.

The plugin is loaded automatically by pytest when logprise is installed,
thanks to the pytest11 entry point defined in pyproject.toml.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import apprise
import pytest

from logprise import _TEST_RUN, appriser, logger
from logprise._sinks import protect, protected, unprotect


if TYPE_CHECKING:
    from collections.abc import Generator
    from logging import _SysExcInfoType

    import loguru


# Programs that run tests and do nothing else: pytest itself, which is pytest-3 on Debian and pytest-script.py in
# conda on Windows, and what PyCharm and VS Code start.
_TEST_RUNNERS: Final = re.compile(
    r"(pytest|py\.test)(-[\d.]+)?(\.exe|-script\.py)?|(_jb_pytest_runner|run_pytest_script)\.py", re.IGNORECASE
)


def _to_log_record(record: loguru.Record) -> logging.LogRecord:
    """Build a standard LogRecord from a loguru record dict.

    A record that came in through logprise's interception keeps the name of the
    ``logging`` logger it was logged on; a native loguru call gets the module
    name loguru recorded.
    """
    log_record = logging.LogRecord(
        name=record["extra"].get("_stdlib_logger") or record["name"] or "logprise",
        level=record["level"].no,
        pathname=record["file"].path,
        lineno=record["line"],
        msg=record["message"],
        args=(),
        exc_info=cast("_SysExcInfoType | None", record["exception"]),
        func=record["function"],
    )
    log_record.levelname = record["level"].name
    return log_record


def _last_logger(logger_name: str) -> logging.Logger:
    """The last logger that a ``logging`` record from this one propagates to."""
    current = logging.getLogger(None if logger_name == "root" else logger_name)
    while current.propagate and current.parent:
        current = current.parent
    return current


def _reaches_root(logger_name: str) -> bool:
    """Whether a ``logging`` record from this logger propagates up to the root logger's handlers."""
    return _last_logger(logger_name) is logging.getLogger()


def _is_pytests_own(handler: logging.Handler) -> bool:
    """Not one of the project: that may send everything to loguru, like the one in loguru's README."""
    return any(cls.__module__ == "_pytest.logging" for cls in type(handler).__mro__)


def _pytest_has_it(logger_name: str) -> bool:
    """Whether pytest gets a ``logging`` record from this logger by itself."""
    # It may also put its handlers on the loggers that do not propagate.
    return _reaches_root(logger_name) or any(map(_is_pytests_own, _last_logger(logger_name).handlers))


def _is_in_loguru(handler: logging.Handler) -> bool:
    """Whether the project has added this handler to loguru, as the caplog fixture in loguru's documentation does."""
    with contextlib.suppress(AttributeError):  # private to loguru
        sinks = [added._sink for added in logger._core.handlers.values()]  # type: ignore[attr-defined]
        return any(getattr(sink, "_handler", None) is handler for sink in sinks)
    return False


def _is_no_repeat(record: logging.LogRecord) -> bool:
    """Reject a ``logging`` record that pytest has, when that same fixture brings it back from loguru."""
    extra = getattr(record, "extra", None)
    stdlib_logger = extra.get("_stdlib_logger") if isinstance(extra, dict) else None
    return stdlib_logger is None or not _pytest_has_it(stdlib_logger)


def _hand_to_pytest(message: loguru.Message) -> None:
    """Session-wide loguru sink feeding pytest's capture handlers on the root logger."""
    record = message.record
    stdlib_logger = record["extra"].get("_stdlib_logger")
    if stdlib_logger is not None and _pytest_has_it(stdlib_logger):
        return

    root = logging.getLogger()
    if not root.isEnabledFor(record["level"].no):
        return
    log_record = _to_log_record(record)
    for handler in root.handlers:
        if _is_pytests_own(handler) and handler.level <= log_record.levelno and not _is_in_loguru(handler):
            handler.handle(log_record)


def _ends_with_the_run(config: pytest.Config) -> bool:
    """Whether this process only runs tests, unlike a program that calls ``pytest.main()`` and carries on."""
    if hasattr(config, "workerinput"):  # a worker of pytest-xdist
        return True
    program = Path(getattr(sys.modules["__main__"], "__file__", None) or "")
    if program.name == "__main__.py":  # python -m pytest, and pytest.exe
        program = program.parent
    return _TEST_RUNNERS.fullmatch(program.name) is not None


def pytest_addoption(pluginmanager: pytest.PytestPluginManager) -> None:
    """Set the configured services aside: they are real ones, so no test run may reach them.

    pytest calls this as soon as it has loaded the plugin, which is before any conftest. What the project logs when that
    imports it belongs to the run, and a service that it adds stays.
    """
    config: pytest.Config = pluginmanager.getplugin("pytestconfig")
    is_inside_a_test = _hand_to_pytest in protected  # which belongs to another run
    services, waiting = appriser.apprise_obj, appriser.buffer
    appriser.apprise_obj, appriser.buffer = apprise.Apprise(asset=services.asset), []
    if not is_inside_a_test:
        protect(_hand_to_pytest, level=0)
        os.environ[_TEST_RUN] = "1"

    def end_run() -> None:
        if not is_inside_a_test:
            unprotect(_hand_to_pytest)
            if _ends_with_the_run(config):
                # Whatever is logged from now on comes from threads and exit handlers that the tests left behind.
                appriser.apprise_obj.clear()
                return
            os.environ.pop(_TEST_RUN, None)  # a test may have cleared the environment
        appriser.apprise_obj, appriser.buffer = services, waiting

    config.add_cleanup(end_run)


def pytest_runtest_setup() -> None:
    for handler in filter(_is_pytests_own, logging.getLogger().handlers):
        handler.addFilter(_is_no_repeat)


@pytest.fixture(autouse=True)
def _clear_appriser_buffer() -> Generator[None, None, None]:
    """Hand every test an empty appriser buffer, and release it on teardown.

    Errors emitted during a test (``logger.error(...)`` etc.) accumulate in
    ``appriser.buffer``. A test that adds a service of its own must not find
    those of an earlier test in there.

    Mirroring the ``caplog`` fixture's "set up, yield, release in ``finally``"
    shape, autouse so every test (caplog or not) owns the buffer for its
    duration: cleared on the way in so the test starts clean (the first test
    would otherwise inherit whatever buffered during collection / plugin load),
    and cleared again on teardown.
    """
    appriser.buffer.clear()
    try:
        yield
    finally:
        appriser.buffer.clear()
