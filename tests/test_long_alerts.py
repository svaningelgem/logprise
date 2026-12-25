"""Most chat and SMS services limit the length of a message. An alert over that limit still has to arrive."""

import json
from typing import Any

import pytest
import requests
from apprise import NotifyBase
from conftest import make_appriser
from pytest_mock import MockerFixture

from logprise import Appriser, logger


class Chat(NotifyBase):
    """Refuses any message longer than ``accepts``, which need not be the limit that apprise knows."""

    service_name = "Chat"
    protocol = "chat"
    title_maxlen = 0
    request_rate_per_sec = 0

    def __init__(self, limit: int, accepts: int | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.body_maxlen = limit
        self.accepts = limit if accepts is None else accepts
        self.attempts = 0
        self.messages: list[str] = []

    def url(self, privacy: bool = False, *args: Any, **kwargs: Any) -> str:
        return "chat://"

    def send(self, body: str, title: str = "", **kwargs: Any) -> bool:
        self.attempts += 1
        if len(body) > self.accepts:
            return False
        self.messages.append(body)
        return True


def appriser_for(service: NotifyBase | str) -> Appriser:
    appriser = make_appriser()
    appriser.add(service)
    return appriser


def log_errors(count: int) -> list[str]:
    errors = [f"error-{number:03d}" for number in range(count)]
    for error in errors:
        logger.error(error)
    return errors


@pytest.mark.parametrize(
    ("url", "limit", "field"),
    [
        pytest.param("discord://4174216298/JHMHI8qBe7bk2ZwO5U711o3dV_js", 2000, "content", id="discord"),
        pytest.param("tgram://123456789:abcdefghijklmnopqrstuvwxyzABCDEFGHI/111111111", 4096, "text", id="telegram"),
    ],
)
def test_a_long_alert_arrives_in_parts(mocker: MockerFixture, url: str, limit: int, field: str) -> None:
    messages: list[str] = []

    def post(url: str, data: str, **kwargs: Any) -> requests.Response:
        response = requests.Response()
        response._content = b"{}"
        message = json.loads(data)[field]
        response.status_code = 200 if len(message) <= limit else 400
        if response.ok:
            messages.append(message)
        return response

    mocker.patch("requests.post", autospec=True, side_effect=post)
    appriser = appriser_for(url)
    errors = log_errors(80)

    appriser.send_notification()

    assert [error for error in errors if error not in "".join(messages)] == []
    assert 1 < len(messages) < 10
    assert not appriser.buffer


@pytest.mark.parametrize("body_format", ["text", None])
def test_a_huge_alert_is_no_flood(body_format: str | None) -> None:
    """A text message costs money, so the middle is left out instead."""
    sms = Chat(limit=160)
    appriser = appriser_for(sms)
    appriser.body_format = body_format

    for _ in range(2):  # one long alert does not change how the next one is sent
        sms.messages.clear()
        errors = log_errors(200)
        appriser.send_notification()

        text = "".join(sms.messages)
        assert errors[0] in text
        assert "[...]" in text
        assert errors[-1] in text
        assert len(sms.messages) < 10
        assert not appriser.buffer


def test_a_service_that_takes_more_than_apprise_knows_gets_one_message() -> None:
    chat = Chat(limit=1000, accepts=100_000)
    appriser = appriser_for(chat)
    errors = log_errors(200)

    appriser.send_notification()

    assert len(chat.messages) == 1
    assert [error for error in errors if error not in chat.messages[0]] == []


def test_the_title_counts_too() -> None:
    chat = Chat(limit=1000)
    appriser = appriser_for(chat)
    logger.opt(raw=True).error("x" * 990)

    appriser.send_notification()

    assert "".join(chat.messages).count("x") == 990
    assert not appriser.buffer


def test_the_overflow_option_of_a_service_is_respected() -> None:
    chat = Chat(limit=1000, overflow="truncate")
    appriser = appriser_for(chat)
    log_errors(200)

    appriser.send_notification()

    assert len(chat.messages) == 1


@pytest.mark.parametrize(
    ("errors", "options"),
    [
        pytest.param(1, {"limit": 1000}, id="short alert"),
        pytest.param(200, {"limit": 1000, "overflow": "truncate"}, id="alert already cut to size"),
        pytest.param(200, {"limit": 0}, id="service without room for any text"),
    ],
)
def test_an_alert_that_is_refused_for_another_reason_is_sent_once(errors: int, options: dict[str, Any]) -> None:
    """The service may have passed it on to some of its recipients."""
    chat = Chat(accepts=-1, **options)
    appriser = appriser_for(chat)
    log_errors(errors)

    appriser.send_notification()

    assert chat.attempts == 1
    assert len(appriser.buffer) == errors
