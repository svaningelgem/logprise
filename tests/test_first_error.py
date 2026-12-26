"""The first error is sent after a minute, and later ones once an hour."""

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from datetime import datetime, timezone
from typing import Any

import pytest
from conftest import NoOpNotifier, make_appriser
from pytest_mock import MockerFixture

from logprise import Appriser, logger


class Clock(threading.Event):
    """A stop event on which waiting takes no time, though things happen meanwhile. It stops the flush after a day."""

    def __init__(self) -> None:
        super().__init__()
        self.minute = 0.0
        self.set_back = 0.0
        self.plan: dict[float, Callable[[], object]] = {}

    def time(self) -> float:
        return (self.minute - self.set_back) * 60

    def wait(self, timeout: float | None = None) -> bool:
        until = self.minute + max(timeout or 0, 0) / 60
        while self.plan and min(self.plan) <= until:
            self.minute = min(self.plan)
            self.plan.pop(self.minute)()
        self.minute = until
        return self.minute >= 24 * 60

    def log(self, text: str, level: str = "ERROR") -> None:
        now = datetime.fromtimestamp(self.time(), tz=timezone.utc)
        logger.patch(lambda record: record.update(time=now)).log(level, text)


class Inbox(NoOpNotifier):
    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.alerts: dict[float, list[str]] = {}

    def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
        self.alerts[self.clock.minute] = re.findall(r" - (.*)", body)
        return True


@pytest.fixture
def clock(mocker: MockerFixture) -> Clock:
    clock = Clock()
    mocker.patch("logprise.time", autospec=True).time.side_effect = clock.time
    return clock


@pytest.fixture
def inbox(clock: Clock) -> Inbox:
    return Inbox(clock)


def run(appriser: Appriser, clock: Clock, plan: dict[float, str | Callable[[], object]]) -> None:
    """Let a day go by, with these errors, or anything else, at these minutes."""
    clock.plan = {
        minute: event if callable(event) else lambda text=event: clock.log(text) for minute, event in plan.items()
    }
    appriser._periodic_flush(clock)


@pytest.mark.parametrize(
    ("errors", "alerts"),
    [
        pytest.param({10.5: "a", 11: "b"}, {11.5: ["a", "b"]}, id="the first one waits for others"),
        pytest.param(
            {10.5: "a", 12: "b", 70: "c"}, {11.5: ["a"], 71.5: ["b", "c"]}, id="later ones wait for the hour to pass"
        ),
        pytest.param(
            {10.5: "a", 200: "b", 201.5: "c"},
            {11.5: ["a"], 201: ["b"], 261: ["c"]},
            id="after an hour without any, it starts again",
        ),
        pytest.param({10.5: "a", 71: "b"}, {11.5: ["a"], 72: ["b"]}, id="at the end of the hour, one still waits"),
    ],
)
def test_when_errors_are_sent(
    clock: Clock, inbox: Inbox, errors: dict[float, str], alerts: dict[float, list[str]]
) -> None:
    appriser = make_appriser()
    appriser.add(inbox)

    run(appriser, clock, errors)

    assert inbox.alerts == alerts


@pytest.mark.parametrize(
    ("settings", "alerts"),
    [
        pytest.param({"first_error_delay": 300}, {15.5: ["a"], 75.5: ["b"]}, id="longer delay"),
        pytest.param({"flush_interval": 600}, {11.5: ["a"], 21.5: ["b"]}, id="shorter interval"),
        pytest.param({"flush_interval": 30}, {11: ["a"], 16.5: ["b"]}, id="interval shorter than the delay"),
        pytest.param({"first_error_delay": 3600}, {70.5: ["a", "b"]}, id="no early alert"),
    ],
)
def test_both_times_can_be_changed(
    clock: Clock, inbox: Inbox, settings: dict[str, float], alerts: dict[float, list[str]]
) -> None:
    appriser = make_appriser(**settings)
    appriser.add(inbox)

    run(appriser, clock, {10.5: "a", 16: "b"})

    assert inbox.alerts == alerts


def test_only_an_error_is_sent_early(clock: Clock, inbox: Inbox) -> None:
    """A daily report at INFO stays one message, unless something goes wrong."""
    appriser = make_appriser(apprise_trigger_level="INFO")
    appriser.add(inbox)

    run(
        appriser,
        clock,
        {
            10.5: lambda: clock.log("started", "INFO"),
            30: lambda: clock.log("halfway", "INFO"),
            300: lambda: clock.log("started", "INFO"),
            320: "broken",
        },
    )

    assert inbox.alerts == {70.5: ["started", "halfway"], 321: ["started", "broken"]}


def test_an_alert_without_an_error_does_not_hold_up_the_first_error(clock: Clock, inbox: Inbox) -> None:
    appriser = make_appriser(apprise_trigger_level="INFO")
    appriser.add(inbox)

    run(
        appriser,
        clock,
        {
            10.5: lambda: clock.log("backup completed", "INFO"),
            75: "broken",
            80: "still broken",
            90: lambda: clock.log("backup completed", "INFO"),
        },
    )

    assert inbox.alerts == {70.5: ["backup completed"], 76: ["broken"], 136: ["still broken", "backup completed"]}


def test_a_service_that_is_down_is_tried_once_an_hour(clock: Clock, inbox: Inbox) -> None:
    """Whatever is waiting for it."""
    attempts: list[float] = []

    class Down(Inbox):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            attempts.append(self.clock.minute)
            return False

    appriser = make_appriser(apprise_trigger_level="INFO")
    appriser.add(Down(clock))

    run(appriser, clock, {10.5: lambda: clock.log("backup completed", "INFO"), 160.5: "broken"})

    assert attempts[:5] == [70.5, 130.5, 161.5, 221.5, 281.5]


def test_a_clock_that_is_set_back_does_not_delay_anything_else_either(clock: Clock, inbox: Inbox) -> None:
    appriser = make_appriser(apprise_trigger_level="INFO")
    appriser.add(inbox)

    run(
        appriser,
        clock,
        {
            10.5: lambda: clock.log("started", "INFO"),
            80: lambda: setattr(clock, "set_back", 60),
            85: lambda: clock.log("halfway", "INFO"),
        },
    )

    assert inbox.alerts == {70.5: ["started"], 145: ["halfway"]}


def test_an_error_that_a_program_chooses_itself_is_sent_early_as_well(clock: Clock, inbox: Inbox) -> None:
    """With a sink of its own that puts it into the buffer."""
    appriser = make_appriser(apprise_trigger_level=1000)
    appriser.add(inbox)
    logger.add(appriser.buffer.append, level="ERROR")

    run(appriser, clock, {10.5: "a"})

    assert inbox.alerts == {11.5: ["a"]}


def test_an_error_of_another_process_is_sent_early_as_well(clock: Clock, inbox: Inbox) -> None:
    """In loguru's documentation, one process gets the records of all others and logs them as they are."""
    appriser = make_appriser()
    appriser.add(inbox)

    def log_for_another_process() -> None:
        now = datetime.fromtimestamp(clock.time(), tz=timezone.utc)
        process = logger.patch(lambda record: setattr(record["process"], "id", 0))
        process.patch(lambda record: record.update(time=now)).error("a")

    run(appriser, clock, {10.5: log_for_another_process})

    assert inbox.alerts == {11.5: ["a"]}


def test_a_program_can_change_the_times_as_often_as_it_likes(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    """Another thread takes over each time, and must not begin to wait all over again."""
    appriser, noop = apprise_noop
    appriser.notification_level = "INFO"
    appriser.flush_interval = 0.5
    logger.info("still running")

    give_up = time.monotonic() + 5
    while not noop.calls and time.monotonic() < give_up:
        time.sleep(0.1)
        appriser.flush_interval = 1.01 - appriser.flush_interval

    assert len(noop.calls) == 1


def test_what_a_program_adds_to_the_buffer_itself_is_sent_too(clock: Clock, inbox: Inbox) -> None:
    appriser = make_appriser()
    appriser.add(inbox)

    run(appriser, clock, {10.5: lambda: appriser.buffer.append(" - by hand\n"), 200: "a"})

    assert inbox.alerts == {60: ["by hand"], 201: ["a"]}


@pytest.mark.parametrize(
    ("added", "alerts"),
    [pytest.param(15.25, {16: ["a"]}, id="within the hour"), pytest.param(75, {}, id="too late")],
)
def test_an_error_waits_an_hour_for_the_first_service(
    clock: Clock, inbox: Inbox, added: float, alerts: dict[float, list[str]]
) -> None:
    """A flush without a service throws it away."""
    appriser = make_appriser()

    run(appriser, clock, {10.5: "a", added: lambda: appriser.add(inbox)})

    assert inbox.alerts == alerts


def test_errors_that_were_cleared_do_not_count(clock: Clock, inbox: Inbox) -> None:
    appriser = make_appriser()
    appriser.add(inbox)

    run(appriser, clock, {10.5: "a", 11.25: appriser.clear, 20.5: "b"})

    assert inbox.alerts == {21.5: ["b"]}


def test_a_clock_that_is_set_back_does_not_delay_an_error(clock: Clock, inbox: Inbox) -> None:
    appriser = make_appriser()
    appriser.add(inbox)

    run(appriser, clock, {10.5: "a", 10.75: lambda: setattr(clock, "set_back", 300)})

    assert inbox.alerts == {12: ["a"]}


def test_a_forked_process_leaves_what_it_inherited_to_its_parent(
    clock: Clock, inbox: Inbox, mocker: MockerFixture
) -> None:
    """But not forever, as the parent may have ended: that is how a program goes to the background."""
    appriser = make_appriser()
    appriser.add(inbox)
    clock.log("inherited")
    clock.minute = 50
    mocker.patch("os.getpid", autospec=True, return_value=0)

    run(appriser, clock, {})

    assert inbox.alerts == {110: ["inherited"]}


def test_a_new_delay_is_used_at_once(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    appriser, noop = apprise_noop
    appriser.first_error_delay = 0.05
    logger.error("boom")

    give_up = time.monotonic() + 10
    while not noop.calls and time.monotonic() < give_up:
        time.sleep(0.01)

    assert len(noop.calls) == 1


def test_the_same_delay_changes_nothing() -> None:
    appriser = make_appriser(first_error_delay=300)
    thread = appriser._flush_thread

    appriser.first_error_delay = 300

    assert appriser.first_error_delay == 300
    assert appriser._flush_thread is thread


@pytest.mark.parametrize("delay", [0, -1, "invalid", None])
def test_an_invalid_delay_is_refused(delay: Any) -> None:
    with pytest.raises(ValueError, match="First error delay must be a positive number"):
        make_appriser(first_error_delay=delay)


SCRIPT = """\
import multiprocessing
import os
import threading
import time

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import appriser, logger

sending = threading.Event()


@notify(on="slow")
def slow(body, *args, **kwargs):
    sending.set()
    time.sleep(1.5)
    print("NOTIFIED", body, flush=True)


def work():
    logger.error("boom")
    sending.wait()


appriser.add("slow://")
appriser.first_error_delay = 0.1
"""


def test_a_program_that_is_killed_has_sent_its_first_error() -> None:
    code = f"{SCRIPT}\nwork()\ntime.sleep(20)\nos._exit(1)"  # without the flush at exit
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as program:
        alert = program.stdout.readline()
        program.kill()

    assert "boom" in alert


@pytest.mark.parametrize(
    "code",
    [
        pytest.param("work()", id="program"),
        pytest.param("threading.Thread(target=work).start()", id="thread that outlives the main script"),
        pytest.param(
            "worker = multiprocessing.get_context('fork').Process(target=work); worker.start(); worker.join()",
            id="forked worker",
            marks=pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork"),
        ),
    ],
)
def test_the_exit_waits_for_an_alert_that_is_being_sent(code: str) -> None:
    """With a minute between an error and its alert, a program often ends at that very moment."""
    result = subprocess.run([sys.executable, "-c", f"{SCRIPT}\n{code}"], capture_output=True, text=True, check=True)

    assert "boom" in result.stdout


def test_the_exit_does_not_wait_forever(apprise_noop: tuple[Appriser, NoOpNotifier], mocker: MockerFixture) -> None:
    """A service can hang."""
    appriser, noop = apprise_noop
    mocker.patch("logprise._EXIT_TIMEOUT", 0.05)
    logger.error("boom")

    with appriser._flushing:
        appriser.cleanup()

    assert len(noop.calls) == 1


def test_the_exit_waits_for_the_alert_about_a_crashed_thread() -> None:
    """The program can end while that is on its way, and a daemon thread ends with it."""
    code = """
def crash():
    raise RuntimeError("no luck")


threading.Thread(target=crash, daemon=True).start()
sending.wait()
"""
    result = subprocess.run([sys.executable, "-c", f"{SCRIPT}\n{code}"], capture_output=True, text=True, check=True)

    assert "RuntimeError: no luck" in result.stdout


@pytest.fixture
def busy_thread(apprise_noop: tuple[Appriser, NoOpNotifier]) -> Generator[threading.Timer, None, None]:
    """Another thread that is sending an alert. It is done after a second."""
    appriser, _ = apprise_noop
    appriser.cleanup()  # the exit can do this more than once
    is_sending, done = threading.Event(), threading.Event()

    def send() -> None:
        with appriser._flushing:
            is_sending.set()
            done.wait()

    threading.Thread(target=send).start()
    is_sending.wait()
    timer = threading.Timer(1, done.set)
    timer.start()
    yield timer
    timer.join()


def test_the_exit_waits_for_another_thread(
    apprise_noop: tuple[Appriser, NoOpNotifier], busy_thread: threading.Timer
) -> None:
    appriser, noop = apprise_noop
    logger.error("boom")

    appriser.cleanup()

    assert not busy_thread.is_alive()
    assert len(noop.calls) == 1


def test_the_exit_does_not_wait_forever_for_another_thread(
    apprise_noop: tuple[Appriser, NoOpNotifier], busy_thread: threading.Timer, mocker: MockerFixture
) -> None:
    appriser, noop = apprise_noop
    mocker.patch("logprise._EXIT_TIMEOUT", 0.05)
    logger.error("boom")

    appriser.cleanup()

    assert busy_thread.is_alive()
    assert len(noop.calls) == 1
