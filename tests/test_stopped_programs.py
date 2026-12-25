"""A stop signal or Ctrl+C ends the program, also while an alert is being sent, and what is waiting is not lost."""

import os
import signal
import subprocess
import sys

import pytest
from conftest import NoOpNotifier
from pytest_mock import MockerFixture

from logprise import Appriser, logger


SCRIPT = """\
import os
import signal
import sys
import time

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import appriser, logger


@notify(on="printer")
def printer(body, *args, **kwargs):
    print("NOTIFIED", body, flush=True)


appriser.add("printer://")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

logger.error("boom")
os.kill(os.getpid(), signal.SIGTERM)
time.sleep(20)
"""


@pytest.mark.skipif(os.name == "nt", reason="Windows has no signal to catch")
def test_a_stop_signal_that_is_turned_into_an_exit_sends_what_is_waiting() -> None:
    """As the README describes."""
    result = subprocess.run([sys.executable, "-c", SCRIPT], capture_output=True, text=True, check=False)

    assert result.returncode == 128 + signal.SIGTERM
    assert "boom" in result.stdout


@pytest.mark.parametrize("stop", [SystemExit, KeyboardInterrupt])
def test_a_stop_while_an_alert_is_sent_ends_the_program(
    apprise_noop: tuple[Appriser, NoOpNotifier], mocker: MockerFixture, stop: type[BaseException]
) -> None:
    appriser, noop = apprise_noop
    mocker.patch.object(noop, "send", autospec=True, side_effect=stop)
    logger.error("boom")

    with pytest.raises(stop):
        appriser.send_notification()

    assert len(appriser.buffer) == 1  # for the flush at exit


def test_an_alert_that_arrived_before_the_stop_is_not_sent_again(
    apprise_noop: tuple[Appriser, NoOpNotifier], mocker: MockerFixture
) -> None:
    appriser, noop = apprise_noop
    second = NoOpNotifier()
    mocker.patch.object(second, "send", autospec=True, side_effect=SystemExit)
    appriser.add(second)
    logger.error("boom")

    with pytest.raises(SystemExit):
        appriser.send_notification()

    assert len(noop.calls) == 1
    assert not appriser.buffer
