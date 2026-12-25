"""What an alert says about an error."""

import pytest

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
