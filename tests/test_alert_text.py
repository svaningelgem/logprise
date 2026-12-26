"""What an alert says about an error."""

import logging
import os
import re
import subprocess
import sys

import pytest
from conftest import NoOpNotifier, make_appriser

from logprise import logger


def log_in(user, password):
    raise ConnectionError("refused")


@pytest.mark.parametrize("sinks_removed", [False, True], ids=["as installed", "after logger.remove()"])
def test_an_alert_has_the_traceback_but_not_the_values_of_variables(apprise_noop, sinks_removed):
    """They may be secrets, and an alert leaves the machine."""
    appriser, noop = apprise_noop
    if sinks_removed:
        logger.remove()  # logprise puts its own sink back
    token = "s3cret"

    try:
        log_in("backup", token)
    except ConnectionError:
        logger.exception("Backup failed")
    appriser.send_notification()

    alert = noop.calls[0]["body"]
    assert 'log_in("backup", token)' in alert
    assert "ConnectionError: refused" in alert
    assert "s3cret" not in alert


class Strict(NoOpNotifier):
    """Fails on text that is not valid Unicode, as apprise's own services for email, forms and XML do."""

    def send(self, body, title="", **kwargs):
        body.encode()
        return super().send(body, title)


def test_text_that_is_not_valid_does_not_block_the_alerts_after_it():
    """Half an emoji, for example, which json.loads accepts."""
    appriser = make_appriser()
    service = Strict()
    appriser.add(service)

    logger.error("half an emoji: \ud83d, a whole one: \U0001f600, a line\r\nand another")
    appriser.send_notification()

    assert "half an emoji: \\ud83d, a whole one: \U0001f600, a line\nand another" in service.calls[0]["body"]
    assert not appriser.buffer


def test_an_alert_does_not_look_like_the_console(tmp_path):
    """Whatever the environment tells loguru to do there."""
    script = """
import os

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import appriser, logger

notify(on="printer")(lambda body, *args, **kwargs: print(body.split(" | ")[1:], flush=True))
appriser.add("printer://")
logger.remove()
logger.error("no luck")
appriser.send_notification()
os._exit(0)  # so it has to be there already
"""
    settings = {"COLORIZE": "1", "SERIALIZE": "1", "ENQUEUE": "1", "FILTER": "some_library"}
    env = {f"LOGURU_{name}": value for name, value in settings.items()} | {"HOME": str(tmp_path)}

    result = subprocess.run(
        [sys.executable, "-c", script], env=os.environ | env, capture_output=True, text=True, check=True
    )

    assert re.fullmatch(r"\['ERROR   ', '__main__:<module>:\d+ - no luck'\]\n", result.stdout)


def test_an_alert_about_an_exception_from_logging_has_the_traceback(apprise_noop):
    appriser, noop = apprise_noop

    try:
        log_in("backup", "s3cret")
    except ConnectionError:
        logging.getLogger("backup").exception("Backup failed")
    appriser.send_notification()

    assert "ConnectionError: refused" in noop.calls[0]["body"]
