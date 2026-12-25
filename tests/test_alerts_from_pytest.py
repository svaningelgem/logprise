"""A test run never alerts the services that the developer has configured, whatever it logs and whenever."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


CONFTEST = """\
import pytest

from logprise import logger

logger.error("while importing the conftest")


@pytest.fixture(scope="session", autouse=True)
def database():
    yield
    logger.error("after the last test")
"""
TESTS = """\
import threading

import apprise
import pytest

from logprise import appriser, logger

logger.error("while importing the tests")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_that_exercises_errors():
    logger.error("in a test")
    appriser.send_notification()
    thread = threading.Thread(target=lambda: 1 / 0)  # a crash is sent at once
    thread.start()
    thread.join()


def test_that_adds_a_service_of_its_own():
    appriser.add("tests://")
    logger.error("in a test about alerts")
    appriser.send_notification()
"""
PROGRAM = """\
import sys
from pathlib import Path

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

import pytest


def write_down(body, title, notify_type, meta, *args, **kwargs):
    with Path("alerts.txt").open("a") as file:
        for line in body.splitlines():
            if "| ERROR" in line:
                print(meta["url"], line.split(" - ", 1)[1], file=file)


notify(on="real")(write_down)
notify(on="tests")(write_down)


exit_code = pytest.main([*sys.argv[1:], "-p", "no:cacheprovider"])
assert exit_code == 0, exit_code

from logprise import logger

logger.error("in the program itself")
"""


@pytest.mark.parametrize(
    ("args", "from_tests"),
    [
        pytest.param([], ["tests:// in a test about alerts"], id="test run"),
        pytest.param(["--collect-only"], [], id="test discovery"),
    ],
)
def test_only_the_program_itself_reaches_the_real_services(
    tmp_path: Path, args: list[str], from_tests: list[str]
) -> None:
    (tmp_path / ".logprise.conf").write_text("[apprise]\nreal://\n[ignore]\n")
    (tmp_path / "conftest.py").write_text(CONFTEST)
    (tmp_path / "test_project.py").write_text(TESTS)
    (tmp_path / "program.py").write_text(PROGRAM)
    env = os.environ | {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}

    subprocess.run([sys.executable, "program.py", *args], cwd=tmp_path, env=env, capture_output=True, check=True)

    alerts = (tmp_path / "alerts.txt").read_text().splitlines()
    assert alerts == [*from_tests, "real:// in the program itself"]
