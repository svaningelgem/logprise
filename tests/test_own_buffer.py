"""A program can put a buffer of its own in ``appriser.buffer``, such as a deque that only keeps the last messages."""

import math
import re
import threading
import time
from collections import deque
from typing import Any

import pytest
from conftest import NoOpNotifier
from pytest_mock import MockerFixture

import logprise
from logprise import Appriser, logger


class ServiceThatIsDown(NoOpNotifier):
    """Something else goes wrong while it is tried."""

    def send(self, *args: Any, **kwargs: Any) -> bool:
        other = threading.Thread(target=logger.error, args=("meanwhile",))
        other.start()
        other.join()
        return False


def texts(lines: str) -> list[str]:
    return re.findall(r" - (.*)", lines)


@pytest.fixture
def appriser(apprise_noop: tuple[Appriser, NoOpNotifier]) -> Appriser:
    appriser, _noop = apprise_noop
    appriser.buffer = deque(maxlen=3)
    return appriser


def test_it_is_sent_and_stays_in_use(appriser: Appriser, apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    _appriser, noop = apprise_noop

    for number in range(4):
        logger.error(f"error {number}")
    appriser.send_notification()

    assert texts(noop.calls[0]["body"]) == ["error 1", "error 2", "error 3"]
    assert appriser.buffer == deque()
    assert appriser.buffer.maxlen == 3


@pytest.mark.parametrize(
    ("errors", "kept"),
    [
        pytest.param(["1"], ["1", "meanwhile"], id="there is room"),
        pytest.param(["1", "2", "3"], ["2", "3", "meanwhile"], id="it is full"),
    ],
)
def test_it_keeps_the_newest_while_a_service_is_down(appriser: Appriser, errors: list[str], kept: list[str]) -> None:
    appriser.apprise_obj.clear()
    appriser.add(ServiceThatIsDown())

    for error in errors:
        logger.error(error)
    appriser.send_notification()

    assert texts("".join(appriser.buffer)) == kept


def test_later_errors_are_sent_as_well(appriser: Appriser, apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    """An alert that fails must not end the thread that sends them."""
    _appriser, noop = apprise_noop
    appriser.first_error_delay = appriser.flush_interval = 0.05
    give_up = time.monotonic() + 10

    for number in (1, 2):
        logger.error(f"error {number}")
        while len(noop.calls) < number and time.monotonic() < give_up:
            time.sleep(0.01)

    assert [texts(call["body"]) for call in noop.calls] == [["error 1"], ["error 2"]]


def test_messages_can_come_in_while_logprise_looks_at_it(appriser: Appriser, mocker: MockerFixture) -> None:
    """A list can grow while something goes through it, but a deque raises an error then."""
    own_record = logprise._own_record

    def busy(message: str) -> Any:
        appriser.buffer.append(message)
        return own_record(message)

    logger.error("first")
    mocker.patch("logprise._own_record", autospec=True, side_effect=busy)

    assert appriser._deadline() < math.inf
