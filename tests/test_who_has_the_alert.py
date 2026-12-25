"""An alert is done as soon as somebody has it. It is kept for the next flush when nobody does."""

import json
import threading
from collections import Counter
from typing import Any

import apprise
import pytest
import requests
from conftest import NoOpNotifier, make_appriser
from pytest_mock import MockerFixture

from logprise import Appriser, logger


class Down(NoOpNotifier):
    def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
        super().send(body, title)
        return False


def waiting(appriser: Appriser) -> list[str]:
    return [message.record["message"] for message in appriser.buffer]


@pytest.mark.parametrize("others", [[], [Down]], ids=["on its own", "besides another"])
def test_an_optional_service_that_fails_does_not_have_it(others: list[type[NoOpNotifier]]) -> None:
    """To apprise that is a success."""
    appriser = make_appriser()
    for service in [Down(optional=True), *(other() for other in others)]:
        appriser.add(service)
    logger.error("boom")

    appriser.send_notification()

    assert waiting(appriser) == ["boom"]


def test_an_optional_service_that_works_has_it() -> None:
    appriser = make_appriser()
    appriser.add(NoOpNotifier(optional=True))
    logger.error("boom")

    appriser.send_notification()

    assert waiting(appriser) == []


@pytest.fixture
def chats(mocker: MockerFixture) -> Counter[str]:
    """How often each Telegram chat got the errors. The chats that start with a 9 no longer exist."""
    received: Counter[str] = Counter()

    def post(url: str, data: str, **kwargs: Any) -> requests.Response:
        message = json.loads(data)
        response = requests.Response()
        response._content = b"{}"
        response.status_code = 403 if str(message["chat_id"]).startswith("9") else 200
        if len(message["text"]) > 4096:
            response.status_code = 400
        if response.ok:
            received[str(message["chat_id"])] += message["text"].count("boom")
        return response

    mocker.patch("requests.post", autospec=True, side_effect=post)
    return received


def appriser_for_chats(chats: str) -> Appriser:
    appriser = make_appriser()
    appriser.add(f"tgram://123456789:abcdefghijklmnopqrstuvwxyzABCDEFGHI/{chats}")
    return appriser


@pytest.mark.parametrize("options", ["", "?retry=2"], ids=["plain", "with retries by apprise"])
@pytest.mark.parametrize("errors", [1, 80], ids=["short", "too long for one message"])
def test_a_recipient_gets_it_once_when_another_is_gone(chats: Counter[str], errors: int, options: str) -> None:
    """It is one service to apprise, which only says that not everybody has it."""
    appriser = appriser_for_chats(f"1111/9999{options}")
    for _ in range(errors):
        logger.error("boom")

    for _ in range(3):
        appriser.send_notification()

    assert chats == {"1111": errors}


def test_it_is_kept_when_every_recipient_is_gone(chats: Counter[str]) -> None:
    appriser = appriser_for_chats("9998/9999")
    logger.error("boom")

    appriser.send_notification()

    assert not chats
    assert waiting(appriser) == ["boom"]


def test_a_part_of_it_does_not_count() -> None:
    """When there is only one recipient, that is: the rest would be lost."""

    class BreaksDown(NoOpNotifier):
        body_maxlen = 1000
        request_rate_per_sec = 0

        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            super().send(body, title)
            return len(body) <= self.body_maxlen and len(self.calls) == 2

    service = BreaksDown()
    appriser = make_appriser()
    appriser.add(service)
    for _ in range(30):
        logger.error("boom")

    appriser.send_notification()

    assert len(service.calls) > 2
    assert waiting(appriser) == ["boom"] * 30


class Group(NoOpNotifier):
    """Two recipients, who never both get a message."""

    def __len__(self) -> int:
        return 2

    def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
        super().send(body, title)
        self.mark_delivered("icon", per_message=True)
        return False


def test_an_icon_does_not_count() -> None:
    """apprise keeps track of what it sends along with a message in the same way."""
    appriser = make_appriser()
    appriser.add(Group())
    logger.error("boom")

    appriser.send_notification()

    assert waiting(appriser) == ["boom"]


def test_threads_that_send_at_the_same_time_look_at_their_own_alert() -> None:
    marked, other_is_done = threading.Event(), threading.Event()

    class SlowGroup(Group):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            if "first" in body:
                self.mark_delivered("somebody")
                marked.set()
                other_is_done.wait(timeout=10)
            return False

    appriser = make_appriser()
    appriser.add(SlowGroup())
    logger.error("first")
    thread = threading.Thread(target=appriser.send_notification)
    thread.start()
    assert marked.wait(timeout=10)

    logger.error("second")
    appriser.send_notification()
    other_is_done.set()
    thread.join(timeout=10)

    assert waiting(appriser) == ["second"]


def test_a_program_can_still_use_apprise_itself() -> None:
    class Working(NoOpNotifier):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            self.mark_delivered("somebody")
            return super().send(body, title)

    assert apprise.Apprise(services=Working()).notify(body="hello")
