"""A stop signal or Ctrl+C ends the program, also while an alert is being sent, and what is waiting is not lost."""

import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable

import apprise
import pytest
from apprise.config.memory import ConfigMemory
from apprise.plugins.custom_json import NotifyJSON
from conftest import NoOpNotifier, make_appriser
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


def in_a_file_of_apprise(config: ConfigMemory) -> apprise.AppriseConfig:
    files = apprise.AppriseConfig()
    files.add(config)
    return files


@pytest.mark.parametrize("wrap", [lambda config: config, in_a_file_of_apprise], ids=["logprise", "apprise"])
def test_a_stop_while_the_config_is_read_loses_nothing(
    mocker: MockerFixture, wrap: Callable[[ConfigMemory], ConfigMemory | apprise.AppriseConfig]
) -> None:
    """The first alert needs that, and it is often the one at exit. ``timeout`` sends its signal twice in a row."""

    def signal_arrives(*args: object, **kwargs: object) -> None:
        read.side_effect = None
        logger.error("stopped")
        raise SystemExit

    read = mocker.patch.object(ConfigMemory, "read", autospec=True, return_value="json://localhost")
    read.side_effect = signal_arrives
    send = mocker.patch.object(NotifyJSON, "send", autospec=True, return_value=True)
    appriser = make_appriser(add_noop=True)
    appriser.add(wrap(ConfigMemory(content="", format="text")))
    logger.error("boom")

    with pytest.raises(SystemExit):
        appriser.cleanup()
    appriser.cleanup()

    assert re.findall(r" - (.*)", send.call_args.kwargs["body"]) == ["boom", "stopped"]


def test_a_stop_while_the_alert_is_put_together_loses_nothing(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    """That takes a moment when much is waiting."""
    appriser, noop = apprise_noop
    signals = [SystemExit]

    class LastMessage(str):
        @property
        def record(self) -> None:
            if signals:
                raise signals.pop()

    logger.error("boom")
    appriser.buffer.append(LastMessage("that is looked at"))

    with pytest.raises(SystemExit):
        appriser.send_notification()
    appriser.send_notification()

    assert "boom" in noop.calls[0]["body"]
    assert "that is looked at" in noop.calls[0]["body"]


def test_a_signal_handler_can_clean_up_while_the_exit_is_sending(
    apprise_noop: tuple[Appriser, NoOpNotifier], mocker: MockerFixture
) -> None:
    """It runs in the same thread, so it would wait for something that cannot go on."""
    appriser, noop = apprise_noop
    mocker.patch("logprise._EXIT_TIMEOUT", 5)
    waited: list[float] = []

    def signal_arrives(*args: object, **kwargs: object) -> bool:
        send.side_effect = None
        logger.error("stopped")
        start = time.monotonic()
        appriser.cleanup()
        waited.append(time.monotonic() - start)
        return True

    send = mocker.patch.object(noop, "send", autospec=True, side_effect=signal_arrives, return_value=True)
    logger.error("boom")

    appriser.cleanup()

    assert waited[0] < 2
    assert ["boom" in call.kwargs["body"] for call in send.call_args_list] == [True, False]
    assert not appriser.buffer
