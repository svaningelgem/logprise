"""Before the first test and after the last one, a test run alerts nobody either.

Every run here is a process of its own, in a project with a service ``real://`` in its config file.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


# Python imports this at the start of every process, so also in one that a test starts.
SITECUSTOMIZE = """\
from pathlib import Path

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine


def write_down(body, title, notify_type, meta, *args, **kwargs):
    with Path("~/alerts.txt").expanduser().open("a") as file:
        for line in body.splitlines():
            if "| ERROR" in line:
                print(meta["url"], line.split(" - ", 1)[1], file=file)


notify(on="real")(write_down)
notify(on="tests")(write_down)
"""
IMPORTS = """\
import atexit
import multiprocessing
import sys
import threading

import pytest

from logprise import appriser, logger
from logprise._sinks import protected

"""
A_TEST = """\
def test_something():
    pass
"""
AN_ALERT = """\
def test_an_alert():
    logger.error("in a test")
    appriser.send_notification()
"""


def alerts(project: Path, *command: str, env: dict[str, str] | None = None, **files: str) -> list[str]:
    """What the services get when this command runs in a project with these files."""
    (project / ".logprise.conf").write_text("[apprise]\nreal://\n[ignore]\n")
    (project / "sitecustomize.py").write_text(SITECUSTOMIZE)
    for name, code in files.items():
        (project / f"{name}.py").write_text(IMPORTS + code)
    path = os.pathsep.join(filter(None, [str(project), os.environ.get("PYTHONPATH")]))
    home = {"HOME": str(project), "USERPROFILE": str(project), "PYTHONPATH": path}

    result = subprocess.run(
        [sys.executable, *command, "-p", "no:cacheprovider"],
        cwd=project,
        env=os.environ | home | (env or {}),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    print(result.stdout, result.stderr)  # for when the test fails
    received = project / "alerts.txt"
    return sorted(received.read_text().splitlines()) if received.exists() else []


@pytest.mark.parametrize(
    "conftest",
    [
        pytest.param('appriser.add("tests://")\n', id="at import"),
        pytest.param('def pytest_configure():\n    appriser.add("tests://")\n', id="once pytest is configured"),
    ],
)
def test_a_service_that_the_conftest_adds_gets_the_alerts(tmp_path: Path, conftest: str) -> None:
    assert alerts(tmp_path, "-m", "pytest", conftest=conftest, test_it=AN_ALERT) == ["tests:// in a test"]


@pytest.mark.parametrize(
    ("conftest", "args"),
    [
        pytest.param('logger.error("x")\nraise ImportError\n', [], id="conftest that cannot be imported"),
        pytest.param('logger.error("x")\n', ["--no-such-option"], id="unknown option"),
        pytest.param(
            "thread = threading.Thread(target=lambda: 1 / 0)\nthread.start()\nthread.join()\n", [], id="crash at import"
        ),
    ],
)
def test_nobody_is_alerted_before_the_first_test(tmp_path: Path, conftest: str, args: list[str]) -> None:
    assert alerts(tmp_path, "-m", "pytest", *args, conftest=conftest, test_it=A_TEST) == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param(["-m", "pytest"], [], id="pytest"),
        pytest.param(["program.py"], ["real://"], id="a program that runs tests"),
    ],
)
def test_a_plugin_that_is_missing_alerts_nobody(tmp_path: Path, command: list[str], expected: list[str]) -> None:
    """Unless that ends a program: then it is a crash like any other."""
    received = alerts(tmp_path, *command, env={"PYTEST_PLUGINS": "no_such_plugin"}, program=RUNS_PYTEST, test_it=A_TEST)

    assert sorted({alert.split()[0] for alert in received}) == expected


def test_the_services_are_set_aside_as_well_when_the_conftest_loads_the_plugin(tmp_path: Path) -> None:
    received = alerts(
        tmp_path,
        "-m",
        "pytest",
        env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        conftest='pytest_plugins = ["logprise.pytest_plugin"]\n',
        test_it=AN_ALERT,
    )

    assert received == []


LEAVES_SOMETHING_BEHIND = """\
def lose_connection():
    threading.main_thread().join()
    logger.error("in a thread")


def test_something():
    threading.Thread(target=lose_connection).start()
    atexit.register(logger.error, "in an exit handler")
"""
RUNS_PYTEST = """\
logger.error("before the run")
exit_code = pytest.main(sys.argv[1:])
assert len(protected) == 1, "the plugin has left its sink behind"
logger.error("after the run")
sys.exit(exit_code)
"""


@pytest.mark.parametrize(
    ("command", "conftest"),
    [
        pytest.param(["-m", "pytest"], "", id="python -m pytest"),
        pytest.param(["-m", "pytest"], 'appriser.add("tests://")\n', id="with a service of the tests"),
        pytest.param(["_jb_pytest_runner.py"], "", id="PyCharm"),
        pytest.param(["pytest-3"], "", id="Debian"),
        pytest.param(["pytest-script.py"], "", id="conda on Windows"),
        pytest.param(
            ["program.py"], "def pytest_configure(config):\n    config.workerinput = {}\n", id="worker of pytest-xdist"
        ),
    ],
)
def test_what_the_tests_leave_behind_alerts_nobody(tmp_path: Path, command: list[str], conftest: str) -> None:
    runner = "sys.exit(pytest.main(sys.argv[1:]))\n"
    for name in ("pytest-3", "pytest-script.py"):
        (tmp_path / name).write_text(f"{IMPORTS}{runner}")

    received = alerts(
        tmp_path,
        *command,
        _jb_pytest_runner=runner,
        program=runner,
        conftest=conftest,
        test_it=LEAVES_SOMETHING_BEHIND,
    )

    assert received == []


@pytest.mark.parametrize(
    ("tests", "expected"),
    [
        pytest.param(A_TEST, ["real:// after the run", "real:// before the run"], id="passing"),
        pytest.param(
            'def test_it():\n    __import__("os").environ.pop("LOGPRISE_TEST_RUN")\n',
            ["real:// after the run", "real:// before the run"],
            id="with another environment",
        ),
        pytest.param(
            f"{A_TEST}\nraise SystemExit(3)\n",
            ["real:// after the run", "real:// before the run"],
            id="cannot be collected",
        ),
    ],
)
def test_a_program_that_runs_tests_gets_its_own_alerts(tmp_path: Path, tests: str, expected: list[str]) -> None:
    """Also those that were waiting when it started them."""
    assert alerts(tmp_path, "program.py", program=RUNS_PYTEST, test_it=tests) == expected


FAILS = """\
def fail():
    logger.error("in a worker")
    raise RuntimeError


def in_a_worker():
    process = multiprocessing.get_context("spawn").Process(target=fail, name="A")
    process.start()
    process.join()
    assert process.exitcode == 1
"""


def test_a_worker_process_of_a_test_alerts_nobody(tmp_path: Path) -> None:
    """With "spawn" it starts from scratch, without pytest, and reads the config itself."""
    test = "import worker\n\n\ndef test_a_worker():\n    worker.in_a_worker()\n"

    assert alerts(tmp_path, "-m", "pytest", worker=FAILS, test_it=test) == []


def test_a_worker_process_of_a_test_with_an_appriser_of_its_own_alerts_nobody(tmp_path: Path) -> None:
    test = "import worker\n\n\ndef test_a_worker():\n    type(appriser)().install()\n    worker.in_a_worker()\n"

    assert alerts(tmp_path, "-m", "pytest", worker=FAILS, test_it=test) == []


def test_a_program_that_a_test_starts_gets_the_alerts_of_its_workers(tmp_path: Path) -> None:
    """It uses the config as usual, and they belong to it."""
    program = 'import worker\n\nif __name__ == "__main__":\n    worker.in_a_worker()\n'
    test = """\
import subprocess


def test_the_program():
    subprocess.run([sys.executable, "program.py"], check=True)
"""

    assert alerts(tmp_path, "-m", "pytest", program=program, worker=FAILS, test_it=test) == [
        "real:// Uncaught exception in process A: RuntimeError: ",
        "real:// in a worker",
    ]


def test_a_worker_process_after_the_tests_does(tmp_path: Path) -> None:
    program = 'import worker\n\nif __name__ == "__main__":\n    pytest.main(sys.argv[1:])\n    worker.in_a_worker()\n'

    assert alerts(tmp_path, "program.py", program=program, worker=FAILS, test_it=A_TEST) == [
        "real:// Uncaught exception in process A: RuntimeError: ",
        "real:// in a worker",
    ]


def test_an_error_of_one_test_is_not_sent_by_another(tmp_path: Path) -> None:
    """Nor what was logged before the first test, or by the last one."""
    conftest = """\
appriser.add("tests://")


@pytest.fixture(scope="session", autouse=True)
def send_afterwards():
    yield
    appriser.send_notification()
"""
    tests = """\
logger.error("at import")


def test_that_sends():
    appriser.send_notification()


def test_that_fails_somewhere():
    logger.error("in the last test")
"""

    assert alerts(tmp_path, "-m", "pytest", conftest=conftest, test_it=tests) == []


def test_a_run_inside_a_test_changes_nothing_for_that_test(tmp_path: Path) -> None:
    test = """\
import worker


def test_it(tmp_path):
    appriser.add("tests://")
    pytest.main([str(tmp_path), "-p", "no:cacheprovider"])
    logger.error("after the run inside")
    appriser.send_notification()
    worker.in_a_worker()
"""

    assert alerts(tmp_path, "-m", "pytest", worker=FAILS, test_it=test) == ["tests:// after the run inside"]
