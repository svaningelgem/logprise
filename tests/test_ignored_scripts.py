"""Scripts listed under ``[ignore]`` in the logprise config log as usual but never notify; all others still do."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import make_appriser
from loguru import logger
from pytest_mock import MockerFixture


# Logs one error whose text names "<stdin>", and prints whatever gets notified.
SCRIPT = """\
import sys

import apprise
from apprise import NotifyBase, NotifyType

from logprise import appriser, logger


class Printer(NotifyBase):
    secure_protocol = False
    protocol = ("printer",)

    def __init__(self, **kwargs):
        super().__init__(secure=False, **kwargs)

    def url(self, privacy=False, *args, **kwargs):
        return "printer://"

    def send(self, body, title="", notify_type=NotifyType.INFO, **kwargs):
        print("NOTIFIED", body, flush=True)
        return True


appriser.apprise_obj = apprise.Apprise()  # ignore any real config on this machine
appriser.add(Printer())


def fail():
    logger.error(f"boom while reading {sys.stdin}")
"""
FAILS = f"{SCRIPT}\n\nfail()\n"
FAILS_IN_A_WORKER = f"""{SCRIPT}

def work():
    fail()
    appriser.send_notification()  # a worker exits without running atexit


if __name__ == "__main__":
    import multiprocessing

    process = multiprocessing.get_context("spawn").Process(target=work)
    process.start()
    process.join()
"""


@pytest.fixture
def config(tmp_path: Path, mocker: MockerFixture) -> Path:
    """The only logprise config file consulted."""
    path = tmp_path / "logprise.conf"
    mocker.patch("logprise._CONFIG_PATHS", (str(path),))
    return path


def pretend_to_run(mocker: MockerFixture, main_file: str | None, argv0: str = "") -> None:
    mocker.patch.object(sys.modules["__main__"], "__file__", main_file, create=True)
    mocker.patch.object(sys, "argv", [argv0])


@pytest.mark.parametrize(
    ("main_file", "argv0", "notifies"),
    [
        pytest.param("<stdin>", "-", False, id="piped code"),
        pytest.param(None, "-c", False, id="python -c"),
        pytest.param("/scratch/a/probe.py", "probe.py", False, id="in an ignored folder"),
        pytest.param("/srv/noisy.py", "noisy.py", False, id="ignored by name"),
        pytest.param("/srv/job.py", "job.py", True, id="not listed"),
        pytest.param("/scratchpad/job.py", "job.py", True, id="folder name only starts the same"),
        pytest.param("/srv/scratch/job.py", "job.py", True, id="ignored folder name further down the path"),
        pytest.param("/scratch/../srv/job.py", "../srv/job.py", True, id="relative path out of an ignored folder"),
        pytest.param("/srv/<stdin>/job.py", "job.py", True, id="path that contains <stdin>"),
        pytest.param(None, "-m", True, id="python -m while the package is still importing"),
    ],
)
def test_only_listed_scripts_are_ignored(
    config: Path, mocker: MockerFixture, main_file: str | None, argv0: str, notifies: bool
) -> None:
    config.write_text("[ignore]\n<stdin>\n-c\n/scratch\n/srv/noisy.py\n")
    pretend_to_run(mocker, main_file, argv0)
    appriser = make_appriser()

    logger.error("boom")

    assert bool(appriser.buffer) is notifies


@pytest.mark.parametrize(
    ("args", "stdin", "notifies"),
    [
        pytest.param(["-"], FAILS, False, id="heredoc"),
        pytest.param([], FAILS, False, id="heredoc without a dash"),
        pytest.param(["-c", FAILS], "", False, id="python -c"),
        pytest.param(["link/probe.py"], "", False, id="script in an ignored folder"),
        pytest.param(["scratch/probe.py"], "", False, id="script in the folder an ignored symlink points to"),
        pytest.param(["-m", "scratch.probe"], "", False, id="module whose package already imported logprise"),
        pytest.param(["job.py"], "data", True, id="job with data piped in"),
        pytest.param(["job.py", "<stdin>", "-c", "scratch/probe.py"], "", True, id="job with lookalike arguments"),
        pytest.param(["worker_job.py"], "", True, id="job failing in a worker, which is started with python -c"),
    ],
)
def test_real_python_processes(tmp_path: Path, args: list[str], stdin: str, notifies: bool) -> None:
    """How Python names what it runs is Python's own business, so check it on the real thing."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "__init__.py").write_text("import logprise\n")
    (scratch / "probe.py").write_text(FAILS)
    (tmp_path / "link").symlink_to(scratch)
    (tmp_path / "job.py").write_text(FAILS)
    (tmp_path / "worker_job.py").write_text(FAILS_IN_A_WORKER)
    (tmp_path / ".logprise.conf").write_text("[apprise]\n[ignore]\n<stdin>\n-c\n~/link/\n")
    env = os.environ | {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}

    result = subprocess.run(
        [sys.executable, *args], input=stdin, cwd=tmp_path, env=env, capture_output=True, text=True, check=True
    )

    assert "boom" in result.stderr  # logged either way
    assert ("NOTIFIED" in result.stdout) is notifies


# The workers of pytest-xdist run as "-c" as well.
RUNS_TESTS = """\
import pytest
from logprise import appriser, logger

print("exit code", int(pytest.main(["-q", "-p", "no:cacheprovider"])))
logger.error("after the tests")
print("waiting afterwards:", len(appriser.buffer))
"""
IN_A_TEST = """\
from logprise import appriser, logger


def test_it():
    logger.error("boom")
    assert len(appriser.buffer) == 1
"""
IN_A_WORKER_OF_A_TEST = """\
import multiprocessing
import sys

from logprise import appriser, logger


def work():
    logger.error("boom")
    sys.exit(len(appriser.buffer))


def test_it():
    process = multiprocessing.get_context("spawn").Process(target=work)
    process.start()
    process.join()
    assert process.exitcode == 1
"""


@pytest.mark.parametrize("test", [IN_A_TEST, IN_A_WORKER_OF_A_TEST], ids=["test", "worker of a test"])
def test_a_test_run_does_not_use_the_list(tmp_path: Path, test: str) -> None:
    """What is on this machine must not decide whether a test passes. It does apply to the program around the run."""
    (tmp_path / ".logprise.conf").write_text("[apprise]\n[ignore]\n-c\n")
    (tmp_path / "test_it.py").write_text(test)

    result = subprocess.run(
        [sys.executable, "-c", RUNS_TESTS],
        cwd=tmp_path,
        env=os.environ | {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert "exit code 0" in result.stdout, result.stdout + result.stderr
    assert "waiting afterwards: 0" in result.stdout
