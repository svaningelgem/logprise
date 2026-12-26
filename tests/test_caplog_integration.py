"""TDD tests for caplog integration.

These tests verify that logprise logs show up in pytest's caplog fixture.
"""

from __future__ import annotations

import gc
import logging
import threading
import time
import unittest
import weakref

import pytest

from logprise import logger


def test_loguru_logger_captured_in_caplog(caplog):
    """Test that logs from loguru's logger show up in caplog."""
    with caplog.at_level(logging.INFO):
        logger.info("Test message from loguru")

    assert len(caplog.records) >= 1
    assert any("Test message from loguru" in record.message for record in caplog.records)


def test_standard_logging_captured_in_caplog(caplog):
    """Test that standard logging (intercepted by logprise) shows up in caplog."""
    with caplog.at_level(logging.WARNING):
        logging.warning("Test warning from standard logging")

    assert len(caplog.records) >= 1
    assert any("Test warning from standard logging" in record.message for record in caplog.records)


def test_loguru_different_levels_captured(caplog):
    """Test that different log levels are captured correctly."""
    with caplog.at_level(logging.DEBUG):
        logger.debug("Debug message")
        logger.info("Info message")
        logger.warning("Warning message")
        logger.error("Error message")

    messages = [record.message for record in caplog.records]
    assert any("Debug message" in msg for msg in messages)
    assert any("Info message" in msg for msg in messages)
    assert any("Warning message" in msg for msg in messages)
    assert any("Error message" in msg for msg in messages)


def test_caplog_level_filtering(caplog):
    """Test that caplog level filtering works with logprise."""
    with caplog.at_level(logging.WARNING):
        logger.info("Should not appear")
        logger.warning("Should appear")

    messages = [record.message for record in caplog.records]
    assert not any("Should not appear" in msg for msg in messages)
    assert any("Should appear" in msg for msg in messages)


def test_caplog_records_have_correct_level(caplog):
    """Test that captured records have the correct log level."""
    with caplog.at_level(logging.DEBUG):
        logger.warning("Warning test")
        logger.error("Error test")

    warning_records = [r for r in caplog.records if "Warning test" in r.message]
    error_records = [r for r in caplog.records if "Error test" in r.message]

    assert len(warning_records) >= 1
    assert len(error_records) >= 1
    assert warning_records[0].levelno == logging.WARNING
    assert error_records[0].levelno == logging.ERROR


def test_caplog_clear_works(caplog):
    """Test that caplog.clear() works properly."""
    with caplog.at_level(logging.INFO):
        logger.info("First message")
        assert len(caplog.records) >= 1

        caplog.clear()
        assert len(caplog.records) == 0

        logger.info("Second message")
        assert len(caplog.records) >= 1
        messages = [r.message for r in caplog.records]
        assert not any("First message" in msg for msg in messages)
        assert any("Second message" in msg for msg in messages)


def test_multiple_loggers_captured(caplog):
    """Test that logs from multiple loggers are captured."""
    named_logger = logging.getLogger("test.named.logger")

    with caplog.at_level(logging.INFO):
        logger.info("From loguru")
        named_logger.info("From named logger")

    messages = [record.message for record in caplog.records]
    assert any("From loguru" in msg for msg in messages)
    assert any("From named logger" in msg for msg in messages)


def test_records_point_at_the_real_file(caplog):
    """pathname/filename/lineno/funcName come from the call site, not a namedtuple repr."""
    with caplog.at_level(logging.INFO):
        logger.info("where am I")

    record = caplog.records[-1]
    assert record.pathname == __file__
    assert record.filename == "test_caplog_integration.py"
    assert record.funcName == "test_records_point_at_the_real_file"
    assert record.lineno > 0


def test_stdlib_records_keep_their_logger_name(caplog):
    """A record logged on 'myapp.db' is captured once, under that name."""
    with caplog.at_level(logging.INFO):
        logging.getLogger("myapp.db").info("x")

    assert caplog.record_tuples == [("myapp.db", logging.INFO, "x")]


def test_native_loguru_records_carry_the_module_name(caplog):
    with caplog.at_level(logging.INFO):
        logger.info("native")

    assert caplog.record_tuples == [(__name__, logging.INFO, "native")]


@pytest.mark.parametrize("clock", ["time", "time_ns"])  # Python up to 3.12, and newer
def test_a_test_can_replace_the_clock(caplog, mocker, clock):
    """It has as many times as its own code needs, and a new LogRecord would take one."""
    mocker.patch(f"time.{clock}", side_effect=[1, 2])

    first = getattr(time, clock)()
    logger.error("in between")
    second = getattr(time, clock)()

    assert (first, second) == (1, 2)
    assert caplog.messages == ["in between"]


def test_records_are_like_those_of_python(caplog):
    """In when they were made, for example, and by which thread."""

    def log():
        logger.error("from loguru")
        logging.getLogger("stdlib").error("from logging")

    thread = threading.Thread(target=log, name="worker")
    thread.start()
    thread.join()

    ours, pythons = (vars(record) for record in caplog.records)
    assert ours["threadName"] == "worker"
    for name in ("thread", "threadName", "process", "processName", "filename", "module", "args", "stack_info"):
        assert ours[name] == pythons[name]
    assert {name for name in pythons if not name.startswith("_")} == set(ours)
    assert pythons["created"] - 1 < ours["created"] <= pythons["created"]
    assert ours["msecs"] == int(ours["created"] % 1 * 1000)
    age = pythons["created"] - ours["created"]
    assert pythons["relativeCreated"] - ours["relativeCreated"] == pytest.approx(age * 1000, abs=1)


def test_non_propagating_logger_is_still_captured(caplog):
    """A logger the host cut off from root never reaches pytest's handler; the bridge covers it."""
    log = logging.getLogger("test.noprop")
    log.propagate = False
    try:
        with caplog.at_level(logging.WARNING):
            log.warning("cut off from root")
    finally:
        log.propagate = True

    assert caplog.record_tuples == [("test.noprop", logging.WARNING, "cut off from root")]


def test_root_logger_record_is_captured_once(caplog):
    """This and the next test each log one root record and must each see exactly one; order used to matter."""
    with caplog.at_level(logging.WARNING):
        logging.warning("one root record")

    assert caplog.record_tuples == [("root", logging.WARNING, "one root record")]


def test_root_logger_record_is_captured_once_again(caplog):
    with caplog.at_level(logging.WARNING):
        logging.warning("another root record")

    assert caplog.record_tuples == [("root", logging.WARNING, "another root record")]


def test_caplog_filtering_applies(caplog):
    with caplog.filtering(logging.Filter("zzz")), caplog.at_level(logging.INFO):
        logging.getLogger("aaa.bbb").info("should be filtered")
        logger.info("native, also filtered")

    assert caplog.records == []


def test_logger_remove_inside_a_test_keeps_capturing(caplog):
    """The README advertises logger.remove(); it must neither break teardown nor hide later records."""
    with caplog.at_level(logging.WARNING):
        logger.remove()
        logger.warning("after remove")

    assert any("after remove" in record.message for record in caplog.records)


cut_off = logging.getLogger("test.cut.off")
cut_off.propagate = False  # before a test starts, which is when pytest looks


@pytest.fixture
def recipe(caplog):
    """The ``caplog`` fixture from loguru's documentation, which a project may have already."""
    handler_id = logger.add(
        caplog.handler,
        format="{message}",
        level=0,
        filter=lambda record: record["level"].no >= caplog.handler.level,
        enqueue=False,
    )
    yield caplog
    logger.remove(handler_id)


def test_the_fixture_from_loguru_sees_a_record_once(recipe, monkeypatch):
    just_cut_off = logging.getLogger("test.just.cut.off")
    monkeypatch.setattr(just_cut_off, "propagate", False)

    with recipe.at_level(logging.INFO):
        logger.info("from loguru")
        for log in (logging.getLogger("myapp"), cut_off, just_cut_off):
            log.info(log.name)

    assert recipe.messages == ["from loguru", "myapp", "test.cut.off", "test.just.cut.off"]


def test_that_fixture_can_use_a_thread_of_its_own(caplog):
    """Loguru's documentation says to do that when a test starts other processes."""
    logger.add(caplog.handler, format="{message}", enqueue=True)

    logger.warning("from loguru")
    logging.getLogger("myapp").warning("from logging")
    logger.complete()

    assert sorted(caplog.messages) == ["from logging", "from loguru"]  # that thread can be the last


def test_caplog_works_without_that_fixture_as_well(caplog):
    """In a test after one that used it."""
    with caplog.at_level(logging.INFO):
        logger.info("from loguru")
        logging.getLogger("myapp").info("from logging")

    assert caplog.messages == ["from loguru", "from logging"]


def test_the_level_of_caplog_applies(caplog):
    """This sets it for everything, and the level of that one logger as well."""
    caplog.set_level(logging.ERROR, logger="myapp")

    logger.warning("from loguru")
    logging.getLogger("other").warning("from logging")
    logger.error("an error")

    assert caplog.messages == ["an error"]


def test_caplog_works_when_loguru_changes_inside(caplog, mocker):
    """The plugin looks at private parts of loguru to recognise that fixture."""
    mocker.patch("logprise.pytest_plugin.logger", spec=[])

    with caplog.at_level(logging.INFO):
        logger.info("from loguru")

    assert caplog.messages == ["from loguru"]


def test_a_logger_that_never_propagated_is_captured_once(caplog):
    """pytest puts its handler on such a logger itself."""
    with caplog.at_level(logging.INFO):
        cut_off.warning("cut off")
        cut_off.getChild("child").warning("below it")

    assert caplog.messages == ["cut off", "below it"]


def test_a_project_can_forward_logging_to_loguru_itself(caplog):
    """With the handler from loguru's README."""

    class InterceptHandler(logging.Handler):
        def emit(self, record):
            logger.log(record.levelno, record.getMessage())

    handler = InterceptHandler()
    logging.getLogger().addHandler(handler)
    try:
        logger.error("from loguru")
    finally:
        logging.getLogger().removeHandler(handler)

    assert caplog.messages == ["from loguru"]


def test_unittest_sees_the_records_as_well():
    """assertLogs puts a handler of its own on the root logger, instead of those of pytest."""
    case = unittest.TestCase()

    with case.assertLogs(level="ERROR") as logs:
        logger.warning("below the level")
        logger.error("from loguru")
        logging.getLogger("myapp").error("from logging")

    assert [record.getMessage() for record in logs.records] == ["from loguru", "from logging"]


def test_unittest_notices_a_record_that_should_not_be_there():
    with pytest.raises(AssertionError, match="Unexpected logs found"), unittest.TestCase().assertNoLogs(level="ERROR"):
        logger.error("from loguru")


def test_a_logger_that_unittest_looks_at_is_still_in_caplog(caplog):
    """assertLogs stops it from propagating meanwhile."""
    with unittest.TestCase().assertLogs("myapp"):
        logging.getLogger("myapp").error("from logging")

    assert caplog.messages == ["from logging"]


def test_a_run_inside_a_test_sees_a_record_once(tmp_path, caplog):
    """That is how plugins for pytest are tested. The run around it goes on afterwards."""
    (tmp_path / "test_run_inside_a_test.py").write_text(
        "from logprise import logger\n\n\n"
        "def test_it(caplog):\n"
        "    logger.warning('inside')\n"
        "    assert caplog.messages == ['inside']\n"
    )

    sinks = len(logger._core.handlers)

    assert pytest.main([str(tmp_path), "-q", "-p", "no:cacheprovider"]) == 0

    assert len(logger._core.handlers) == sinks
    caplog.clear()
    logger.remove()
    logger.warning("outside")
    assert caplog.messages == ["outside"]


@pytest.mark.parametrize(
    ("name", "messages"),
    [
        ("shop.orders", ["shop.orders"]),
        ("shop", ["shop.orders", "shop.payments"]),
        (None, ["shop.orders", "shop.payments", "stock"]),
    ],
)
def test_the_level_of_a_logger_applies_to_loguru_as_well(caplog, name, messages):
    """A loguru record belongs to the logger that is named after its module, as it would with logging."""
    with caplog.at_level(logging.DEBUG, logger=name):
        for module in ("shop.orders", "shop.payments", "stock"):
            logger.patch(lambda record, module=module: record.update(name=module)).debug(module)

    assert caplog.messages == messages


def test_the_level_of_a_logger_that_does_not_propagate_changes_nothing(caplog, monkeypatch):
    """pytest would not have its record, and the root logger does not want it."""
    log = logging.getLogger("test.just.cut.off.with.level")
    monkeypatch.setattr(log, "propagate", False)

    with caplog.at_level(logging.DEBUG, logger=log.name):
        log.debug("x")

    assert caplog.messages == []


@pytest.fixture
def propagate_handler():
    class PropagateHandler(logging.Handler):
        def emit(self, record):
            if logging.getLogger(record.name).isEnabledFor(record.levelno):
                logging.getLogger(record.name).handle(record)

    return PropagateHandler()


@pytest.fixture
def propagating(propagate_handler):
    """The ``propagate_logs`` fixture from loguru's documentation, which a project may have already."""
    logger.remove()
    logger.add(propagate_handler, format="{message}")


@pytest.mark.usefixtures("propagating")
def test_the_other_fixture_from_loguru_sees_a_record_once(caplog):
    with caplog.at_level(logging.INFO):
        logger.info("from loguru")
        logging.getLogger("myapp").info("from logging")
        cut_off.info("cut off")
        logger.info("from loguru")

    assert caplog.messages == ["from loguru", "from logging", "cut off", "from loguru"]
    assert len(caplog.handler.filters) == 1, "every message makes it slower"


@pytest.mark.usefixtures("propagating")
def test_unittest_sees_a_record_once_as_well():
    with unittest.TestCase().assertLogs(level="ERROR") as logs:
        logging.getLogger("myapp").error("from logging")
        logger.error("from loguru")

    assert [record.getMessage() for record in logs.records] == ["from logging", "from loguru"]


@pytest.mark.usefixtures("propagating")
def test_an_exception_is_captured_once_as_well(caplog):
    try:
        raise ValueError("no luck")
    except ValueError:
        logger.exception("failed")

    assert caplog.messages == ["failed"]


def test_a_fixture_can_have_more_in_its_text(caplog, propagate_handler):
    """The one from the documentation of loguru 0.5 does, and a test may look for that."""
    logger.add(propagate_handler, format="{message} {extra}")

    logger.bind(customer=7).error("Payment failed")

    assert caplog.messages == ["Payment failed", "Payment failed {'customer': 7}"]


def test_that_fixture_can_have_more_in_its_text_as_well(caplog):
    """Then the test wants to see just that."""
    handler_id = logger.add(caplog.handler, format="{message} {extra}")
    try:
        logger.bind(customer=7).error("Payment failed")
    finally:
        logger.remove(handler_id)

    assert caplog.messages == ["Payment failed {'customer': 7}"]


def test_messages_can_share_what_goes_along_with_them(caplog):
    """A program can give loguru the same dict each time. Two that are not the same can also have the same place."""

    class PropagateHandler(logging.Handler):  # from the README of loguru, which looks at no level
        def emit(self, record):
            logging.getLogger(record.name).handle(record)

    shared = {}
    sharing = logger.patch(lambda record: record.update(extra=shared))
    logger.add(PropagateHandler(), format="{message}")

    sharing.warning("twice")
    sharing.warning("twice")
    logging.getLogger("myapp").warning("twice", extra={"extra": shared})
    sharing.debug("twice")  # only comes from that handler

    assert caplog.messages == ["twice"] * 4


def test_the_handler_of_caplog_can_be_on_another_logger(caplog, propagate_handler, monkeypatch):
    """A project puts it there when it configures logging in the middle of a test. Nothing may get lost."""
    shared = {}  # as in the test before this one
    sharing = logger.patch(lambda record: record.update(extra=shared, name="shop"))
    logger.add(propagate_handler, format="{message}")

    sharing.warning("twice")
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(logging.getLogger("shop"), "handlers", [caplog.handler])
    sharing.warning("twice")

    assert caplog.messages == ["twice", "twice"]


def test_many_threads_can_log_meanwhile(caplog, propagate_handler):
    def log_in_a_thread(message):
        thread = threading.Thread(target=lambda: [logger.warning("other") for _ in range(30)])
        thread.start()
        thread.join()

    logger.add(log_in_a_thread, filter=lambda record: record["message"] == "first")
    logger.add(propagate_handler, format="{message}")

    logger.warning("first")

    assert caplog.messages == ["first", *["other"] * 30]


def test_a_message_can_come_while_another_is_on_its_way(caplog, propagate_handler):
    logger.add(lambda _: logger.warning("inner"), filter=lambda record: record["message"] == "outer")
    logger.add(propagate_handler, format="{message}")

    logger.warning("outer")

    assert caplog.messages == ["outer", "inner"]


def test_records_of_logging_can_share_their_extra(caplog):
    """That is no sign of loguru, even if it has the same name."""
    shared = {"extra": {"order": 7}}

    logging.getLogger("myapp").error("failed", extra=shared)
    logging.getLogger("myapp").error("failed", extra=shared)

    assert caplog.messages == ["failed", "failed"]


def test_an_object_that_goes_along_with_a_message_is_not_kept(caplog):
    """A test can look whether something is gone afterwards."""

    class Session:
        pass

    session = Session()
    still_there = weakref.ref(session)

    logger.bind(session=session).warning("closed")
    del session
    gc.collect()

    assert caplog.messages == ["closed"]
    assert still_there() is None


def test_a_module_that_uses_loguru_does_not_get_a_logger(caplog):
    """dictConfig and fileConfig would disable that, if a project configures logging after its first message."""
    logger.patch(lambda record: record.update(name="shop.without.logger")).warning("from loguru")

    assert caplog.messages == ["from loguru"]
    assert "shop.without.logger" not in logging.getLogger().manager.loggerDict


def test_a_logger_that_is_disabled_changes_nothing_for_loguru(caplog, monkeypatch):
    log = logging.getLogger("shop.disabled")
    monkeypatch.setattr(log, "disabled", True)

    logger.patch(lambda record: record.update(name=log.name)).warning("from loguru")

    assert caplog.messages == ["from loguru"]


def test_a_level_that_is_disabled_everywhere_is_not_captured(caplog):
    logging.disable(logging.ERROR)
    try:
        logger.error("an error")
        logger.critical("something worse")
    finally:
        logging.disable(logging.NOTSET)

    assert caplog.messages == ["something worse"]


def test_a_record_has_what_loguru_knows_about_it(caplog):
    """The name of a level that logging does not have, and the exception."""
    with caplog.at_level(1):
        logger.trace("detail")
        logger.remove()  # the plugin's sink comes back with the same level
        logger.trace("detail")
        logger.success("done")
        try:
            raise ValueError("no luck")
        except ValueError:
            logger.exception("failed")

    assert [record.levelname for record in caplog.records] == ["TRACE", "TRACE", "SUCCESS", "ERROR"]
    assert caplog.records[-1].exc_info[0] is ValueError


def test_only_what_the_root_logger_wants_is_captured(caplog):
    logger.info("not by default")
    logger.warning("this is")

    assert caplog.messages == ["this is"]
