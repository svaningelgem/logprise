import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_mock
from conftest import make_appriser
from loguru import logger

from logprise import InterceptHandler


if TYPE_CHECKING:
    import loguru


def test_duplicate_emitted_record(mocker: pytest_mock.MockerFixture):
    handler = InterceptHandler()

    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="test.py",
        lineno=1,
        msg="Test message",
        args=(),
        exc_info=None,
    )

    get_message = mocker.patch.object(record, "getMessage")

    assert not hasattr(record, "_has_been_handled_by_interceptor")

    assert get_message.call_count == 0

    handler.emit(record)

    assert get_message.call_count == 1

    assert hasattr(record, "_has_been_handled_by_interceptor")
    assert record._has_been_handled_by_interceptor is True

    handler.emit(record)

    assert get_message.call_count == 1  # STILL 1!


def test_intercepted_record_points_at_the_stdlib_call_site():
    """loguru's depth must land on the frame that called logging, not two frames above it."""
    make_appriser()
    records: list[dict] = []
    logger.add(lambda message: records.append(message.record), level=0)

    def call_site() -> None:
        logging.getLogger("test.depth").error("where was I called from?")

    call_site()

    assert records[-1]["function"] == "call_site"
    assert records[-1]["name"] == __name__
    assert records[-1]["extra"]["_stdlib_logger"] == "test.depth"


def test_intercept_falls_back_to_the_handler_when_every_frame_is_ignored(mocker: pytest_mock.MockerFixture):
    """If the walk runs off the top of the stack (python -c skips its <string> module frame), the record is
    attributed to the handler instead of making loguru raise "call stack is not deep enough" into the host."""
    make_appriser()
    records: list[dict] = []
    logger.add(lambda message: records.append(message.record), level=0)
    mocker.patch.object(InterceptHandler, "_should_ignore_this_frame", return_value=True)

    logging.getLogger("test.depth").error("no attributable frame")

    assert records[-1]["function"] == "_forward"


def test_bad_format_args_do_not_raise_out_of_the_logging_call(mocker: pytest_mock.MockerFixture):
    """logging never raises from a logging call: a bad %-format goes to handleError, as with every stdlib
    handler, instead of unwinding through the host's logging.error(...)."""
    make_appriser()
    handle_error = mocker.patch.object(InterceptHandler, "handleError")
    log = logging.getLogger("test.badformat")
    log.propagate = False  # pytest's own capture handler on root re-raises logging errors by design

    log.error("value: %s %s", 1)  # noqa: PLE1206  (must not raise)

    handle_error.assert_called_once()


def test_a_failing_sink_does_not_raise_out_of_the_logging_call(mocker: pytest_mock.MockerFixture):
    make_appriser()
    handle_error = mocker.patch.object(InterceptHandler, "handleError")
    logger.add(lambda message: 1 / 0, catch=False)

    logging.getLogger("test.badsink").error("must not raise")

    handle_error.assert_called_once()


def test_an_error_with_bad_format_args_is_still_logged(mocker: pytest_mock.MockerFixture):
    make_appriser()
    mocker.patch.object(InterceptHandler, "handleError")
    records: list[dict] = []
    logger.add(lambda message: records.append(message.record), level=0)
    log = logging.getLogger("test.badformat.text")
    log.propagate = False  # as above

    log.error("order %s failed: %s", 4711)  # noqa: PLE1206

    assert [record["level"].name for record in records] == ["ERROR"]
    assert "order %s failed: %s" in records[0]["message"]
    assert "4711" in records[0]["message"]


def helper(log: logging.Logger) -> None:
    log.error("x", stacklevel=2)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda log: log.error("x"), id="error"),
        pytest.param(lambda log: log.log(logging.ERROR, "x"), id="log"),
        pytest.param(lambda log: log.exception("x"), id="exception"),
        pytest.param(lambda log: logging.LoggerAdapter(log, {}).error("x"), id="adapter"),
        pytest.param(helper, id="helper that names its caller"),
    ],
)
def test_the_handlers_of_a_program_see_who_logged(
    mocker: pytest_mock.MockerFixture, call: Callable[[logging.Logger], None]
):
    """The same place as without logprise."""
    seen: list[tuple[str, str, int]] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append((record.pathname, record.funcName, record.lineno))

    make_appriser()
    log = logging.Logger("test.caller")
    log.addHandler(Handler())

    for method in (logging.Logger._log, logging.Logger._log.__wrapped__):
        mocker.patch.object(logging.Logger, "_log", method)
        call(log)

    assert seen[0] == seen[1]
    assert seen[0][0] == __file__


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param((), id="nothing"),
        pytest.param((None, {"order": 1}, False), id="everything but stacklevel"),
        pytest.param((None, {"order": 1}, False, 2), id="stacklevel"),
    ],
)
def test_a_logger_of_a_program_can_pass_everything_by_position(
    mocker: pytest_mock.MockerFixture, extra: tuple[object, ...]
):
    """That is how an editor writes a method that overrides another one."""
    seen: list[tuple[str, str, int, int | None]] = []

    class Logger(logging.Logger):
        def _log(self, level: int, msg: object, args: tuple[object, ...], *others: object, **named: object) -> None:
            super()._log(level, msg, args, *extra)

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append((record.getMessage(), record.funcName, record.lineno, getattr(record, "order", None)))

    make_appriser()
    log = Logger("test.position")
    log.addHandler(Handler())

    for method in (logging.Logger._log, logging.Logger._log.__wrapped__):
        mocker.patch.object(logging.Logger, "_log", method)
        log.error("x")

    assert len(seen) == 2
    assert seen[0] == seen[1]


def test_what_a_library_has_put_in_the_place_of_that_method_gets_what_was_given(mocker: pytest_mock.MockerFixture):
    """Such as a function that adds something to every record. It may set a default for what is not there."""
    given: list[dict[str, object]] = []
    original = logging.Logger._log.__wrapped__

    def add_something(self: logging.Logger, level: int, msg: object, args: tuple[object], **others: object) -> None:
        given.append(others)
        original(self, level, msg, args, **others)

    mocker.patch.object(logging.Logger, "_log", add_something)
    appriser = make_appriser()

    logging.getLogger("test.given").error("x")
    logging.getLogger("test.given").error("x", extra={"order": 1}, stacklevel=2)

    assert given == [{"stacklevel": 2}, {"extra": {"order": 1}, "stacklevel": 3}]
    # Logging takes one function too many for its own. That must not be ours.
    assert appriser.buffer[0].record["name"] == __name__


def test_a_second_record_from_the_same_place_does_not_look_at_the_disk_again(mocker: pytest_mock.MockerFixture):
    """Every frame between the caller and loguru is looked at, so that was most of the work."""
    make_appriser()
    log = logging.getLogger("test.speed")
    records: list[dict] = []
    logger.add(lambda message: records.append(message.record))

    for resolve in (Path.resolve, mocker.Mock(side_effect=AssertionError)):
        mocker.patch.object(Path, "resolve", resolve)
        log.error("x")

    assert [record["function"] for record in records] == [
        "test_a_second_record_from_the_same_place_does_not_look_at_the_disk_again"
    ] * 2


def test_a_program_can_lose_the_folder_that_it_runs_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """When a new version takes its place, for example. Code from a pipe has no path that is complete without it."""
    appriser = make_appriser()
    folder = tmp_path / "gone"
    folder.mkdir()
    monkeypatch.chdir(folder)
    folder.rmdir()

    exec(compile("logging.error('from a pipe')", "<stdin of a lost program>", "exec"), {"logging": logging})

    assert [message.record["message"] for message in appriser.buffer] == ["from a pipe"]


def test_a_record_names_the_caller_that_logging_found():
    """An error tracker such as Sentry puts a function of its own between logging and its handlers."""
    make_appriser()
    records: list[dict] = []
    logger.add(lambda message: records.append(message.record))
    log = logging.getLogger("test.tracker")
    handlers = log.callHandlers

    def track(record: logging.LogRecord) -> None:
        handlers(record)

    def call_site(log: logging.Logger) -> None:
        log.error("where was I called from?")

    log.callHandlers = track
    try:
        call_site(log)
        helper(log)
    finally:
        del log.callHandlers

    assert records[0]["name"] == __name__
    assert [record["function"] for record in records] == [
        "call_site",
        "test_a_record_names_the_caller_that_logging_found",  # and not the helper
    ]


def test_a_message_that_loguru_passes_on_to_logging_is_not_repeated(mocker: pytest_mock.MockerFixture):
    """With the PropagateHandler from loguru's README."""

    class PropagateHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logging.getLogger(record.name).handle(record)

    appriser = make_appriser()
    handle_error = mocker.patch.object(InterceptHandler, "handleError")
    messages: list[str] = []
    logger.add(PropagateHandler(), format="{message}", catch=False)
    logger.add(lambda message: messages.append(message.record["message"]))

    logger.error("from loguru")
    logging.getLogger("test.propagate").error("from logging")

    assert messages == ["from loguru", "from logging"]
    assert [message.record["message"] for message in appriser.buffer] == ["from loguru", "from logging"]
    handle_error.assert_not_called()


def test_an_error_that_a_sink_logs_is_not_lost():
    """It comes from inside loguru as well."""
    appriser = make_appriser()

    def upload(message: "loguru.Message") -> None:
        logging.getLogger("test.upload").error("cannot upload the log")

    logger.add(upload, filter=lambda record: record["level"].name == "INFO", catch=False)
    logger.info("from the program")

    assert [message.record["message"] for message in appriser.buffer] == ["cannot upload the log"]


def test_a_record_with_an_extra_like_that_of_loguru_is_not_lost():
    appriser = make_appriser()

    logging.getLogger("test.extra").error("from a program", extra={"extra": {"order": 1}})

    assert [message.record["message"] for message in appriser.buffer] == ["from a program"]


def test_the_handlers_of_a_program_get_everything_that_it_logs():
    seen: list[logging.LogRecord] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    make_appriser()
    log = logging.Logger("test.everything")
    log.addHandler(Handler())

    try:
        raise ValueError
    except ValueError:
        log.exception("order %s", 1, extra={"customer": "Ann"}, stack_info=True)

    (record,) = seen
    assert record.getMessage() == "order 1"
    assert record.customer == "Ann"
    assert record.exc_info[0] is ValueError
    assert "test_the_handlers_of_a_program_get_everything_that_it_logs" in record.stack_info
