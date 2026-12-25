"""An error still has to arrive when the main script has already ended, and from a forked worker."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


# Three services: one from apprise's own config, one from logprise's, one added in the code.
SCRIPT = """\
import multiprocessing
import threading
import time

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ("apprise.conf",)

from logprise import appriser, logger


@notify(on="printer")
def printer(body, title, notify_type, meta, *args, **kwargs):
    for line in body.strip().splitlines():
        print(meta["url"], line.rsplit(" - ")[-1], flush=True)


def after_the_script():
    threading.main_thread().join()
    time.sleep(0.2)
    logger.error("late thread")


def in_a_worker():
    logger.error("late worker")


appriser.add("printer://code")
"""
AFTER_THE_SCRIPT = """
import atexit

atexit.register(logger.error, "late exit handler")
threading.Thread(target=after_the_script).start()
"""
IN_A_FORKED_WORKER = """
logger.error("early")
appriser.send_notification()
worker = multiprocessing.get_context("fork").Process(target=in_a_worker)
worker.start()
worker.join()
"""
IN_A_WORKER_AND_AFTER_THE_SCRIPT = """
if __name__ == "__main__":
    threading.Thread(target=after_the_script).start()
    worker = multiprocessing.get_context("spawn").Process(target=in_a_worker)
    worker.start()
    worker.join()
"""


def run(home: Path, args: list[str], stdin: str = "", ignore: str = "") -> set[str]:
    """What the services received, apart from anything early."""
    (home / "apprise.conf").write_text("printer://apprise\n")
    (home / ".logprise.conf").write_text(f"[apprise]\nprinter://logprise\n[ignore]\n{ignore}\n")
    env = os.environ | {"HOME": str(home), "USERPROFILE": str(home)}
    result = subprocess.run(
        [sys.executable, *args], input=stdin, cwd=home, env=env, capture_output=True, text=True, check=True, timeout=30
    )
    assert "late" in result.stderr  # logged either way
    return {line for line in result.stdout.splitlines() if "early" not in line}


@pytest.mark.parametrize(
    ("code", "errors"),
    [
        pytest.param(AFTER_THE_SCRIPT, ["late thread", "late exit handler"], id="after the script has ended"),
        pytest.param(
            IN_A_FORKED_WORKER,
            ["late worker"],
            id="in a forked worker",
            marks=pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork"),
        ),
    ],
)
def test_a_late_error_reaches_every_service(tmp_path: Path, code: str, errors: list[str]) -> None:
    services = ["printer://apprise", "printer://logprise", "printer://code"]

    assert run(tmp_path, ["-c", SCRIPT + code]) == {f"{service} {error}" for service in services for error in errors}


@pytest.mark.parametrize(
    ("args", "code"),
    [
        pytest.param(["-"], AFTER_THE_SCRIPT, id="piped code"),
        pytest.param(["scratch/probe.py"], IN_A_WORKER_AND_AFTER_THE_SCRIPT, id="script in an ignored folder"),
    ],
)
def test_a_late_error_of_an_ignored_script_stays_ignored(tmp_path: Path, args: list[str], code: str) -> None:
    """Python forgets what it ran as soon as that has ended, and a worker only gets to know it after its imports."""
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch/probe.py").write_text(SCRIPT + code)

    assert run(tmp_path, args, stdin=SCRIPT + code, ignore="<stdin>\n~/scratch/") == set()
