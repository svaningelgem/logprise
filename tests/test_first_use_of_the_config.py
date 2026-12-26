"""apprise reads its config files when the first alert is sent, and more than one thread can be sending."""

import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from apprise.config.memory import ConfigMemory
from apprise.plugins.custom_json import NotifyJSON
from conftest import make_appriser
from pytest_mock import MockerFixture

from logprise import logger


@pytest.mark.parametrize("reader", ["thread that sends", "thread that looks whether it has to"])
def test_a_thread_waits_until_another_one_has_read_the_config(mocker: MockerFixture, reader: str) -> None:
    """Until then it sees no services, and would throw its errors away."""
    reading, read_on = threading.Event(), threading.Event()

    def read(*args: Any, **kwargs: Any) -> str:
        reading.set()
        read_on.wait(timeout=10)
        return "json://localhost"

    mocker.patch.object(ConfigMemory, "read", autospec=True, side_effect=read)
    send = mocker.patch.object(NotifyJSON, "send", autospec=True, return_value=True)
    appriser = make_appriser()
    appriser.add(ConfigMemory(content="", format="text"))
    stop = threading.Event()
    stop.set()  # the flush thread looks once, and ends
    first = threading.Thread(
        target=appriser.send_notification if reader == "thread that sends" else lambda: appriser._periodic_flush(stop)
    )
    second = threading.Thread(target=appriser.send_notification)

    logger.error("first")
    first.start()
    assert reading.wait(timeout=10)
    logger.error("second")
    second.start()
    second.join(timeout=0.3)
    read_on.set()
    first.join(timeout=10)
    second.join(timeout=10)

    alerts = "\n".join(call.kwargs["body"] for call in send.call_args_list)
    assert sorted(re.findall(r" - (.*)", alerts)) == ["first", "second"]


SCRIPT = """\
import multiprocessing
import os
import sys
import threading
import time

import apprise.cli
from apprise.config.file import ConfigFile
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = (sys.argv[1],)
reading = threading.Event()
read = ConfigFile.read


def slow_read(*args, **kwargs):
    reading.set()
    time.sleep(0.5)
    return read(*args, **kwargs)


ConfigFile.read = slow_read

import logprise


@notify(on="printer")
def printer(body, *args, **kwargs):
    # Not print: a process that is forked while another thread is busy with that can never print itself.
    os.write(1, "".join(f"{line.split(' - ')[-1]}\\n" for line in body.splitlines() if "| ERROR" in line).encode())


def crash(where):
    raise RuntimeError(where)


threading.Thread(target=crash, args=("thread",)).start()
reading.wait()
worker = multiprocessing.get_context("fork").Process(target=crash, args=("process",), name="A")
worker.start()
worker.join()
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_process_that_is_forked_meanwhile_knows_the_services(tmp_path: Path) -> None:
    (tmp_path / "apprise.conf").write_text("printer://\n")

    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(tmp_path / "apprise.conf")],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    assert sorted(result.stdout.splitlines()) == [
        "Uncaught exception in process A: RuntimeError: process",
        "Uncaught exception in thread Thread-1 (crash): RuntimeError: thread",
    ]
