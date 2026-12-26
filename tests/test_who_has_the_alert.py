"""An alert is done as soon as somebody has it. It is kept for the next flush when nobody does."""

import json
import math
import threading
import time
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


class Posts(NoOpNotifier):
    """Posts from a thread of its own, and waits for that. The thread crashes as often as it is told to."""

    def __init__(self, crashes: float) -> None:
        super().__init__()
        self.crashes = crashes

    def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
        super().send(body, title)
        self.crashes -= 1
        if self.crashes < 0:
            return True
        logger.error("logged meanwhile")
        thread = threading.Thread(target=lambda: 1 / 0)
        thread.start()
        thread.join()
        return False


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_thread_can_crash_while_another_one_is_sending(mocker: MockerFixture) -> None:
    """That one sends the crash as well, with all that came meanwhile. The two may even be waiting for each other."""
    mocker.patch("logprise._EXIT_TIMEOUT", 5)
    appriser, service = make_appriser(), Posts(crashes=1)
    appriser.add(service)
    logger.error("boom")

    start = time.monotonic()
    appriser.cleanup()

    assert time.monotonic() - start < 2
    assert len(service.calls) == 2
    assert all(text in service.calls[1]["body"] for text in ("boom", "logged meanwhile", "ZeroDivisionError"))
    assert not appriser.buffer


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_crash_of_a_thread_is_tried_once_when_the_service_is_down() -> None:
    appriser, service = make_appriser(), Down()
    appriser.add(service)

    thread = threading.Thread(target=lambda: 1 / 0)
    thread.start()
    thread.join()

    assert len(service.calls) == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_service_that_always_crashes_is_not_tried_without_end() -> None:
    """Every attempt would cause the next one."""
    appriser, service = make_appriser(), Posts(crashes=math.inf)
    appriser.add(service)
    logger.error("boom")

    appriser._send_in_turn()

    assert len(service.calls) == 2
    assert waiting(appriser)[0] == "boom"


def test_a_program_can_still_use_apprise_itself() -> None:
    class Working(NoOpNotifier):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            self.mark_delivered("somebody")
            return super().send(body, title)

    assert apprise.Apprise(services=Working()).notify(body="hello")


class Chats(NoOpNotifier):
    """A service that refuses a long message, with chats that each take these parts of it."""

    body_maxlen = 1000
    request_rate_per_sec = 0

    def __init__(self, chats: dict[str, set[int]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.chats = chats

    def __len__(self) -> int:
        return len(self.chats)

    def send(self, body: str, title: str = "", *, index: int = 0, **kwargs: Any) -> bool:
        super().send(body, title)
        if len(body) > self.body_maxlen:
            return False
        for chat in self.chats:
            if index in self.chats[chat]:
                self.mark_delivered(chat)
        return all(index in parts for parts in self.chats.values())


ALL_PARTS = set(range(10))


@pytest.mark.parametrize(
    ("chats", "retry", "is_done"),
    [
        pytest.param({"a": {0}}, 1, False, id="one chat, with a part, also after a retry by apprise"),
        pytest.param({"a": {0}, "b": {0}}, 0, False, id="two chats, with the same part"),
        pytest.param({"a": {0}, "b": ALL_PARTS - {0}}, 0, False, id="two chats, with all parts between them"),
        pytest.param({"a": {0}, "b": ALL_PARTS}, 0, True, id="two chats, one with all parts"),
        pytest.param({"a": {0}, "b": ALL_PARTS}, 1, True, id="two chats, one with all parts, after a retry"),
    ],
)
def test_somebody_has_to_have_all_of_it(chats: dict[str, set[int]], retry: int, is_done: bool) -> None:
    appriser = make_appriser()
    service = Chats(chats, retry=retry)
    appriser.add(service)
    for _ in range(30):
        logger.error("boom")

    appriser.send_notification()

    assert len(service.calls) > 2  # in parts
    assert waiting(appriser) == ([] if is_done else ["boom"] * 30)


def test_an_apprise_that_works_differently_inside_does_no_harm(mocker: MockerFixture) -> None:
    """Whether a part has arrived is only known from a private method."""
    mocker.patch.object(apprise.NotifyBase, "_timed_send", None)

    make_appriser()

    assert apprise.NotifyBase._timed_send is None


def test_what_nobody_has_stays_in_front_of_what_is_logged_meanwhile() -> None:
    class Talkative(Down):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            logger.error("meanwhile")
            return super().send(body, title)

    appriser = make_appriser()
    appriser.add(Talkative())
    logger.error("first")

    appriser.send_notification()

    assert waiting(appriser) == ["first", "meanwhile"]


@pytest.mark.parametrize("retry", [0, 1], ids=["plain", "with a retry by apprise"])
def test_a_step_on_the_way_does_not_count(retry: int) -> None:
    """Some services note what they have done already in the same way as who has the message."""

    class StepByStep(NoOpNotifier):
        def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
            self.mark_delivered("first half")
            return False

    appriser = make_appriser()
    appriser.add(StepByStep(retry=retry))
    logger.error("boom")

    appriser.send_notification()

    assert waiting(appriser) == ["boom"]


def test_a_service_keeps_its_settings_when_two_threads_send_at_the_same_time() -> None:
    both_are_sending, is_done = threading.Barrier(2, timeout=10), threading.Event()
    service = NoOpNotifier(asset=apprise.AppriseAsset())
    asset = service.asset

    def send(**kwargs: Any) -> bool:
        both_are_sending.wait()
        return threading.current_thread() is not threading.main_thread() or is_done.wait(timeout=10)

    def send_alert() -> None:
        appriser.send_notification()
        is_done.set()

    service.send = send
    appriser = make_appriser()
    appriser.add(service)
    logger.error("first")
    thread = threading.Thread(target=send_alert)
    thread.start()
    while appriser.buffer:  # it has not begun yet
        time.sleep(0.01)
    logger.error("second")
    appriser.send_notification()
    thread.join(timeout=10)

    assert service.asset is asset


def test_a_service_that_a_program_made_itself_keeps_its_settings() -> None:
    service = NoOpNotifier(asset=apprise.AppriseAsset(app_id="Shop"))
    asset, settings = service.asset, {**vars(service.asset)}
    seen: list[str] = []
    service.send = lambda **kwargs: seen.append(service.app_id) or True
    appriser = make_appriser()
    appriser.add(service)
    logger.error("boom")

    appriser.send_notification()

    assert seen == ["Shop"]
    assert service.asset is asset
    assert vars(asset) == settings
