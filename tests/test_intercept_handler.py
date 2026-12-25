import logging
from collections.abc import Callable

import pytest
import pytest_mock
from conftest import make_appriser
from loguru import logger

from logprise import InterceptHandler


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
