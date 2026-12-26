"""Exception-hook and cleanup behaviour that the hook tests in test_apprise_cannot_handle_notification.py
do not cover: a thread crash must not silence the exit flush, SystemExit in a thread is not an error, a host
excepthook wrapped in functools.partial is still chained, and cleanup() on a never-installed instance leaves
the process hooks alone."""

import functools
import io
import logging
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from threading import ExceptHookArgs

import pytest
from conftest import NoOpNotifier, make_appriser
from loguru import logger
from pytest_mock import MockerFixture

from logprise import Appriser
from logprise._sinks import without_console


# pytest's own thread hook (a functools.partial) is the "original" hook here and is now correctly chained,
# so pytest sees the simulated crash and would report it; that report is the expected outcome, not a defect.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_thread_crash_does_not_silence_the_exit_flush(apprise_noop):
    """A thread excepthook fires mid-process; errors logged afterwards must still reach cleanup()'s send."""
    appriser, noop = apprise_noop

    threading.excepthook(ExceptHookArgs((RuntimeError, RuntimeError("worker died"), None, None)))
    assert len(noop.calls) == 1  # the crash itself is reported immediately

    logger.error("must still be delivered at exit")
    appriser.cleanup()

    assert any("must still be delivered at exit" in call["body"] for call in noop.calls)


class SpeechlessError(Exception):
    def __str__(self):
        return self.args[0]  # not a string, which is a TypeError

    __repr__ = __str__


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize(
    "crash",
    [
        pytest.param(lambda error: sys.excepthook(SpeechlessError, error, None), id="program"),
        pytest.param(
            lambda error: threading.excepthook(ExceptHookArgs((SpeechlessError, error, None, None))), id="thread"
        ),
    ],
)
def test_an_exception_that_cannot_describe_itself_is_still_sent(apprise_noop, crash):
    _, noop = apprise_noop

    crash(SpeechlessError(503))

    assert len(noop.calls) == 1
    assert "SpeechlessError" in noop.calls[0]["body"]


def test_sys_exit_in_a_thread_is_not_an_error():
    """threading.excepthook ignores SystemExit; ending a thread with sys.exit() must not page anyone."""
    threading.excepthook = threading.__excepthook__  # the stdlib default as the original: never chained
    appriser = make_appriser()
    noop = NoOpNotifier()
    appriser.add(noop)

    threading.excepthook(ExceptHookArgs((SystemExit, SystemExit(0), None, None)))

    assert appriser.buffer == []
    assert noop.calls == []


def test_host_excepthook_installed_as_partial_is_still_called():
    """A functools.partial has no module of its own; it must not be mistaken for a stdlib hook and skipped."""
    seen = []

    def host_hook(exc_type, exc_value, exc_traceback, *, extra):
        seen.append(extra)

    sys.excepthook = functools.partial(host_hook, extra="x")
    make_appriser()

    sys.excepthook(ValueError, ValueError("boom"), None)

    assert seen == ["x"]


def test_cleanup_on_an_uninstalled_appriser_leaves_the_hooks_alone():
    """cleanup() before install() has nothing to restore and must not overwrite the hooks with None."""
    before = (sys.excepthook, threading.excepthook)

    Appriser().cleanup()

    assert (sys.excepthook, threading.excepthook) == before


@pytest.fixture(params=["program", "thread"])
def crash(request: pytest.FixtureRequest) -> Callable[[], None]:
    """Crash, in a program that has no hooks of its own."""
    sys.excepthook, threading.excepthook = sys.__excepthook__, threading.__excepthook__
    make_appriser()

    def crash() -> None:
        try:
            raise RuntimeError("no luck")
        except RuntimeError as error:
            if request.param == "program":
                sys.excepthook(RuntimeError, error, error.__traceback__)
            else:
                threading.excepthook(ExceptHookArgs((RuntimeError, error, error.__traceback__, None)))

    return crash


@pytest.mark.parametrize(
    "add_sink",
    [
        pytest.param(lambda folder: None, id="nothing"),
        pytest.param(lambda folder: logger.add(folder / "app.log"), id="a file"),
        pytest.param(lambda folder: logger.add(io.StringIO()), id="some other stream"),
        pytest.param(lambda folder: logger.add(logging.StreamHandler(io.StringIO())), id="the same, with logging"),
        pytest.param(lambda folder: logger.add(logging.FileHandler(folder / "app.log")), id="a file, with logging"),
        pytest.param(lambda folder: logger.add(sys.stderr, level="CRITICAL"), id="the console, for something worse"),
        pytest.param(lambda folder: logger.add(sys.stderr, filter="myapp"), id="the console, for the program only"),
        pytest.param(lambda folder: logger.add(sys.stderr), id="the console"),
        pytest.param(lambda folder: logger.add(lambda message: print(message, file=sys.stderr)), id="a function"),
        pytest.param(lambda folder: logger.add(logging.StreamHandler(sys.stderr)), id="a handler of logging"),
    ],
)
def test_a_crash_is_shown_once_wherever_the_program_logs_to(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, crash: Callable[[], None], add_sink: Callable[[Path], object]
) -> None:
    """Python prints it when loguru does not, as it would without logprise."""
    add_sink(tmp_path)

    crash()

    assert capsys.readouterr().err.count("Traceback (most recent call last)") == 1


@pytest.mark.parametrize(
    ("hook", "events"),
    [
        pytest.param(threading.__excepthook__, ["traceback", "alert"], id="of Python"),
        pytest.param(lambda args: sys.stderr.write("RuntimeError: hook\n"), ["alert", "hook"], id="of the program"),
    ],
)
def test_what_happens_first_when_a_thread_crashes(
    capsys: pytest.CaptureFixture[str], hook: Callable[[ExceptHookArgs], object], events: list[str]
) -> None:
    """The program can end as soon as the alert is out, and a thread that still prints something then can abort Python.

    What the program does in its own hook is up to that. It may even end the process.
    """

    class Loud(NoOpNotifier):
        def send(self, *args: object, **kwargs: object) -> bool:
            return bool(sys.stderr.write("RuntimeError: alert\n"))

    threading.excepthook = hook
    make_appriser().add(Loud())

    try:
        raise RuntimeError("traceback")
    except RuntimeError as error:
        threading.excepthook(ExceptHookArgs((RuntimeError, error, error.__traceback__, None)))

    assert re.findall(r"^RuntimeError: (.*)", capsys.readouterr().err, re.MULTILINE) == events


def test_a_hook_of_the_program_is_called_whatever_the_console_shows(crash: Callable[[], None]) -> None:
    calls: list[object] = []
    sys.excepthook = lambda *args: calls.append(args)
    threading.excepthook = calls.append
    make_appriser()
    logger.add(sys.stderr)

    crash()

    assert len(calls) == 1


@pytest.mark.parametrize(
    "fail", [lambda record: record["extra"]["task"], lambda record: record.name], ids=["KeyError", "AttributeError"]
)
def test_a_filter_that_cannot_handle_it_does_no_harm(
    capsys: pytest.CaptureFixture[str], crash: Callable[[], None], fail: Callable[[dict], bool]
) -> None:
    """loguru's documentation has one that looks for something that only the messages of the program have."""
    noop = NoOpNotifier()
    make_appriser().add(noop)
    logger.add(sys.stderr, filter=fail)

    crash()

    assert capsys.readouterr().err.endswith("RuntimeError: no luck\n"), "Python has printed it"
    assert len(noop.calls) == 1


def test_a_loguru_that_makes_its_logger_differently_does_no_harm(mocker: MockerFixture) -> None:
    mocker.patch.object(logger, "_options", range(99))

    assert without_console() is logger


def test_a_console_can_be_wrapped(capsys: pytest.CaptureFixture[str], crash: Callable[[], None]) -> None:
    """colorama does that on Windows."""

    class Console(io.StringIO):
        name = "<stderr>"

    console = Console()
    logger.add(console)

    crash()

    assert "no luck" in console.getvalue()
    assert not capsys.readouterr().err


def test_a_crash_is_not_shown_twice_when_loguru_changes_inside(
    capsys: pytest.CaptureFixture[str], mocker: MockerFixture, crash: Callable[[], None]
) -> None:
    """Which sinks it has is private to it."""
    logger.add(sys.stderr)
    mocker.patch("logprise._sinks.logger", spec=[])

    crash()

    assert capsys.readouterr().err.count("Traceback (most recent call last)") == 1


PROGRAM = """\
import sys
import threading

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import appriser, logger


@notify(on="printer")
def printer(body, *args, **kwargs):
    for line in body.splitlines():
        if "| ERROR" in line:
            print(line.split(" - ", 1)[1], flush=True)


def pass_on(*crash, previous=sys.excepthook):
    previous(*crash)


def in_a_thread(function, *args):
    thread = threading.Thread(target=function, args=args)
    thread.start()
    thread.join()


def fail():
    raise RuntimeError("no luck")


appriser.add("printer://")
"""
CRASH = "Uncaught exception: RuntimeError: no luck"


@pytest.mark.parametrize(
    ("code", "alerts"),
    [
        pytest.param("fail()", [CRASH], id="no other hook"),
        pytest.param("sys.excepthook = lambda *crash: None; fail()", [CRASH], id="instead of ours"),
        pytest.param("sys.excepthook = pass_on; fail()", [CRASH], id="on top of ours"),
        pytest.param(
            "sys.excepthook = lambda *crash: logger.opt(exception=crash).error('Sorry'); fail()",
            ["Sorry"],
            id="logs the exception itself",
        ),
        pytest.param(
            "sys.excepthook = lambda *crash: logger.error(f'Sorry: {crash[1]}'); fail()",
            ["Sorry: no luck"],
            id="logs only its text",
        ),
        pytest.param(
            "sys.excepthook = lambda *crash: logger.error('x'); fail()", ["x", CRASH], id="logs something else"
        ),
        pytest.param(
            "sys.excepthook = lambda *crash: logger.error('x'); raise RuntimeError",
            ["x", "Uncaught exception: RuntimeError: "],
            id="logs something else than an exception without text",
        ),
        pytest.param(
            "sys.excepthook = lambda *crash: logger.opt(exception=crash).warning('Sorry'); fail()",
            [CRASH],
            id="logs it as something less, which alerts nobody",
        ),
        pytest.param(
            "appriser.notification_level = 'WARNING'\n"
            "sys.excepthook = lambda *crash: logger.opt(exception=crash).warning('Sorry')\nfail()",
            [],  # this service only shows errors
            id="logs it as something less, which alerts as well",
        ),
        pytest.param(
            "sys.excepthook = lambda *crash: in_a_thread(logger.error, 'no luck there either'); fail()",
            ["no luck there either", CRASH],
            id="another thread logs something with the same text",
        ),
        pytest.param(
            "sys.excepthook = lambda *crash: in_a_thread(logger.opt(exception=crash).error, 'Sorry'); fail()",
            ["Sorry"],
            id="logs the exception itself in a thread",
        ),
        pytest.param(
            "import asyncio; sys.excepthook = lambda *crash: None; raise asyncio.CancelledError",
            ["Uncaught exception: CancelledError: "],
            id="no ordinary exception",
        ),
        pytest.param("sys.excepthook = lambda *crash: None; sys.exit(1)", [], id="no crash"),
        pytest.param("sys.excepthook = lambda *crash: None; raise KeyboardInterrupt", [], id="Ctrl+C"),
        pytest.param(
            "def run():\n    try:\n        fail()\n    except RuntimeError as e:\n        sys.last_value = e\nrun()",
            [],
            id="what a debugger or a test runner looked at",
        ),
    ],
)
@pytest.mark.parametrize("command", [["program.py"], ["-m", "program"]], ids=["script", "module"])
def test_a_crash_is_alerted_once_whoever_has_the_hook(
    tmp_path: Path, command: list[str], code: str, alerts: list[str]
) -> None:
    """Typer puts its own hook in the place of ours, and so does rich."""
    (tmp_path / "program.py").write_text(f"{PROGRAM}\n{code}\n")

    result = subprocess.run(
        [sys.executable, *command], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30
    )

    assert result.stdout.splitlines() == alerts


@pytest.mark.parametrize("hook", ["", "sys.excepthook = lambda *crash: None"], ids=["ours", "instead of ours"])
def test_a_crash_is_written_down_once_when_it_alerts_nobody(tmp_path: Path, hook: str) -> None:
    code = f"appriser.notification_level = 'CRITICAL'\nlogger.add('app.log')\n{hook}\nfail()\n"
    (tmp_path / "program.py").write_text(f"{PROGRAM}\n{code}")

    subprocess.run([sys.executable, "program.py"], cwd=tmp_path, capture_output=True, check=False, timeout=30)

    assert (tmp_path / "app.log").read_text().count(CRASH) == 1


def test_what_ended_a_cell_of_a_notebook_costs_nothing_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """IPython remembers it, and it can be a lot of work to make its text."""

    class SlowError(Exception):
        def __str__(self) -> str:
            looks.append(self)
            return "slow"

    looks: list[SlowError] = []
    monkeypatch.setattr(sys, "last_value", SlowError(), raising=False)
    make_appriser()

    logger.debug("the next cell")

    assert not looks


def test_a_crash_that_something_else_has_shown_is_not_printed_again(tmp_path: Path) -> None:
    """Typer leaves out the values of the variables, which may be passwords."""
    code = """
import atexit
import logging

logger.add("app.log")
logger.add(logging.FileHandler("logging.log", delay=True))
atexit.register(lambda: logger.warning("this is"))
sys.excepthook = lambda *crash: print("Sorry", file=sys.stderr)
fail()
"""
    (tmp_path / "program.py").write_text(f"{PROGRAM}{code}")

    result = subprocess.run(
        [sys.executable, "program.py"], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30
    )

    sorry, this_is = result.stderr.splitlines()
    assert sorry == "Sorry"
    assert "this is" in this_is  # in colour on some machines
    assert result.stdout.splitlines() == [CRASH]
    assert CRASH in (tmp_path / "app.log").read_text()
    assert CRASH in (tmp_path / "logging.log").read_text()
