"""What apprise and logprise log about a delivery must not become the next alert, or there is no end to them."""

import logging
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from conftest import NoOpNotifier, make_appriser
from pytest_mock import MockerFixture

from logprise import Appriser, logger


class Down(NoOpNotifier):
    """Logs what goes wrong, as apprise's own services do."""

    def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
        self.logger.error("Failed to send the notification")
        return False


@pytest.fixture
def root_level() -> Generator[None, None, None]:
    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.INFO)
    yield
    root.setLevel(level)


def flush(appriser: Appriser, times: int) -> None:
    for _ in range(times):
        appriser.send_notification()


def test_a_service_that_is_down_causes_no_alerts(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    appriser, healthy = apprise_noop
    appriser.add(Down())
    logger.error("boom")

    flush(appriser, times=3)

    assert len(healthy.calls) == 1


@pytest.mark.usefixtures("root_level")
def test_a_delivery_that_is_logged_causes_no_alerts(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    """apprise reports every delivery at INFO."""
    appriser, healthy = apprise_noop
    appriser.notification_level = "INFO"
    logger.info("backup completed")

    flush(appriser, times=3)

    assert len(healthy.calls) == 1


def test_an_alert_nobody_takes_does_not_grow(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    appriser, _ = apprise_noop
    appriser.notification_level = "WARNING"
    appriser.apprise_obj.clear()
    appriser.add(Down())
    logger.error("boom")

    flush(appriser, times=3)

    assert [message.record["message"] for message in appriser.buffer] == ["boom"]


def test_other_errors_during_a_delivery_still_count(
    apprise_noop: tuple[Appriser, NoOpNotifier], mocker: MockerFixture
) -> None:
    """Such as those of a program that uses apprise for something else."""
    appriser, healthy = apprise_noop
    delivering, logged = threading.Event(), threading.Event()

    def host() -> None:
        delivering.wait(timeout=5)
        logging.getLogger("apprise").error("meanwhile, in the program")
        logged.set()

    def send(*args: Any, **kwargs: Any) -> bool:
        delivering.set()
        return logged.wait(timeout=5)

    mocker.patch.object(healthy, "send", side_effect=send)
    thread = threading.Thread(target=host)
    thread.start()
    logger.error("boom")

    appriser.send_notification()

    thread.join()
    assert [message.record["message"] for message in appriser.buffer] == ["meanwhile, in the program"]


@pytest.mark.parametrize("outcome", [True, SystemExit], ids=["delivered", "interrupted"])
def test_errors_after_a_delivery_still_count(
    apprise_noop: tuple[Appriser, NoOpNotifier], mocker: MockerFixture, outcome: Any
) -> None:
    appriser, healthy = apprise_noop
    mocker.patch.object(healthy, "send", side_effect=[outcome])
    logger.error("boom")

    try:
        appriser.send_notification()
    except SystemExit:
        appriser.clear()
    logger.error("next")

    assert [message.record["message"] for message in appriser.buffer] == ["next"]


def test_a_service_that_cannot_be_loaded_is_reported_to_the_others(tmp_path: Path, mocker: MockerFixture) -> None:
    """Nobody would know otherwise. It is logged once, when apprise first needs the services."""
    (tmp_path / "logprise.conf").write_text("[apprise]\nslak://tokens/#channel\n")
    mocker.patch("logprise._CONFIG_PATHS", (str(tmp_path / "logprise.conf"),))
    appriser = make_appriser()
    healthy = NoOpNotifier()
    appriser.add(healthy)
    logger.error("boom")

    flush(appriser, times=3)

    assert len(healthy.calls) == 2
    assert "slak://" in healthy.calls[1]["body"]


@pytest.mark.parametrize("level", ["DEBUG", "WARNING"])
def test_what_other_libraries_say_about_a_delivery_causes_no_alerts(
    apprise_noop: tuple[Appriser, NoOpNotifier], caplog: pytest.LogCaptureFixture, level: str
) -> None:
    """Such as the one that connects to the service."""
    appriser, healthy = apprise_noop
    caplog.set_level(logging.DEBUG)
    appriser.notification_level = "DEBUG"

    class Talkative(NoOpNotifier):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            logging.getLogger("urllib3.connectionpool").log(logging.getLevelName(level), "POST / HTTP/1.1")
            return True

    appriser.add(Talkative())
    logger.info("backup completed")

    flush(appriser, times=3)

    assert len(healthy.calls) == 1
