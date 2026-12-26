"""Alerts from processes that a program starts with ``multiprocessing`` or ``os.fork``."""

import multiprocessing
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
from conftest import NoOpNotifier, make_appriser
from pytest_mock import MockerFixture

from logprise import Appriser, appriser as global_appriser, logger


needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")

SCRIPT = """\
import multiprocessing
import os
import sys
import time

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import appriser, logger


@notify(on="printer")
def printer(body, *args, **kwargs):
    # one write: several processes share this output
    sys.stdout.write("".join(f"{line.split(' - ')[-1]}\\n" for line in body.splitlines() if "ERROR" in line))
    sys.stdout.flush()


appriser.add("printer://")
"""


def crash() -> None:
    raise RuntimeError("no luck")


def received(tmp_path: Path, code: str) -> list[str]:
    """The errors in the alerts of a program, and of every process it starts."""
    script = tmp_path / "job.py"
    script.write_text(SCRIPT + textwrap.dedent(code))
    result = subprocess.run(
        [sys.executable, script], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=60
    )
    return sorted(result.stdout.splitlines())


@pytest.mark.parametrize("method", [pytest.param("fork", marks=needs_fork), "spawn"])
def test_every_process_alerts_about_its_own_errors_only(tmp_path: Path, method: str) -> None:
    """What ends a worker is an error too, but multiprocessing does not pass it to sys.excepthook."""
    code = f"""
        class Worker(multiprocessing.get_context("{method}").Process):
            def run(self):
                raise RuntimeError("no luck in a class")


        def crash():
            raise RuntimeError("no luck in a function")


        def leave():
            sys.exit(0)


        if __name__ == "__main__":
            logger.error("the program itself")
            Process = multiprocessing.get_context("{method}").Process
            workers = [Worker(name="A"), Process(target=crash, name="B"), Process(target=leave)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
            assert [worker.exitcode for worker in workers] == [1, 1, 0]
        """

    assert received(tmp_path, code) == [
        "Uncaught exception in process A: RuntimeError: no luck in a class",
        "Uncaught exception in process B: RuntimeError: no luck in a function",
        "the program itself",
    ]


def test_a_spawned_process_can_get_the_logger(tmp_path: Path) -> None:
    """loguru wants that, so that both processes can write to one file."""
    code = """
        def work(log):
            log.error("through the logger it got")
            logger.error("through its own")


        if __name__ == "__main__":
            multiprocessing.set_start_method("spawn")
            logger.remove()
            logger.add("both.log", enqueue=True)
            worker = multiprocessing.Process(target=work, args=(logger,))
            worker.start()
            worker.join()
            assert worker.exitcode == 0
        """

    assert received(tmp_path, code) == ["through its own", "through the logger it got"]


@needs_fork
def test_a_forked_process_flushes_on_the_interval(tmp_path: Path) -> None:
    """Threads do not survive a fork."""
    code = """
        appriser.flush_interval = 0.2
        if not os.fork():
            logger.error("in the fork")
            time.sleep(1)
            os._exit(0)  # without the flush at exit
        os.wait()
        """

    assert received(tmp_path, code) == ["in the fork"]


@needs_fork
def test_a_forked_process_does_not_send_what_its_parent_has_waiting(tmp_path: Path) -> None:
    code = """
        appriser.first_error_delay = 0.1
        logger.error("first")
        time.sleep(0.5)
        logger.error("second")  # waits for the interval
        time.sleep(0.2)
        if not os.fork():
            time.sleep(0.5)
            os._exit(0)
        os.wait()
        """

    assert received(tmp_path, code) == ["first", "second"]


@needs_fork
@pytest.mark.parametrize("end", ["sys.exit()", "os._exit(0)"], ids=["normal end", "without the flush at exit"])
def test_a_forked_process_leaves_the_errors_of_its_parent_alone(tmp_path: Path, end: str) -> None:
    """A web server can fork its workers after it has loaded the program, and some of them run for weeks."""
    code = f"""
        appriser.first_error_delay = appriser.flush_interval = 0.5
        logger.error("in the parent")
        if not os.fork():
            time.sleep(1.2)
            logger.error("in the fork")
            time.sleep(1)
            {end}
        os.wait()
        """

    assert received(tmp_path, code) == ["in the fork", "in the parent"]


def test_a_process_that_logs_for_its_parent_sends_that(apprise_noop: tuple[Appriser, NoOpNotifier]) -> None:
    """In loguru's documentation, one process gets the records of all others and logs them as they are."""
    appriser, noop = apprise_noop

    logger.patch(lambda record: setattr(record["process"], "id", os.getppid())).error("in the parent")
    appriser.send_notification()

    assert "in the parent" in noop.calls[0]["body"]


@needs_fork
def test_a_program_that_goes_to_the_background_takes_its_errors_along(tmp_path: Path) -> None:
    """The process that logged them ends without the flush at exit, and leaves the rest to the other one."""
    code = """
        logger.error("before it went")
        if os.fork():
            os._exit(0)
        time.sleep(0.5)
        """

    assert received(tmp_path, code) == ["before it went"]


def test_a_forked_process_does_not_wait_for_an_alert_that_its_parent_is_sending() -> None:
    appriser = make_appriser()

    with appriser._flushing:  # by the flush thread, which does not survive a real fork
        appriser._restart_periodic_flush()
        assert not appriser._flushing.locked()


def test_a_thread_of_a_forked_process_does_not_pass_for_the_one_that_was_sending() -> None:
    """It can have the same id, and would not wait for its turn then."""
    appriser = make_appriser()
    appriser._flushing_thread = threading.get_ident()

    appriser._restart_periodic_flush()

    assert appriser._flushing_thread != threading.get_ident()


@needs_fork
def test_a_signal_that_cuts_off_the_end_of_a_process_loses_nothing(tmp_path: Path) -> None:
    """A program can turn it into an exit, as in the README, and it can come just before the errors are sent."""
    code = """
        import threading


        def work():
            logger.error("in the worker")
            threading._register_atexit(sys.exit, 143)


        worker = multiprocessing.get_context("fork").Process(target=work)
        worker.start()
        worker.join()
        assert worker.exitcode, "one or the other, as it depends on the version of Python"
        """

    assert received(tmp_path, code) == ["in the worker"]


def test_a_signal_is_not_ignored_without_a_word(mocker: MockerFixture) -> None:
    """Python ignores what a function that it calls after a fork raises, but it does say so."""
    appriser = make_appriser()
    mocker.patch.object(appriser, "_start_periodic_flush", autospec=True, side_effect=SystemExit)

    with pytest.raises(SystemExit):
        appriser._restart_periodic_flush()


def test_a_forked_process_without_threads_goes_on(mocker: MockerFixture) -> None:
    """Its end sends its errors as well."""
    appriser = make_appriser()
    mocker.patch.object(appriser, "_start_periodic_flush", autospec=True, side_effect=RuntimeError("no more threads"))

    with pytest.raises(RuntimeError):  # which Python ignores here
        appriser._restart_periodic_flush()

    assert appriser._interruption is None


def test_a_forked_process_only_restarts_a_flush_that_was_running() -> None:
    appriser = make_appriser()
    parents_thread, parents_stop_event = appriser._flush_thread, appriser._stop_event

    appriser._restart_periodic_flush()
    parents_stop_event.set()  # a real fork leaves this thread behind
    own_thread = appriser._flush_thread
    assert own_thread is not parents_thread
    assert own_thread.is_alive()

    appriser.stop_periodic_flush()
    appriser._restart_periodic_flush()
    assert appriser._flush_thread is own_thread
    assert not own_thread.is_alive()


@pytest.fixture
def worker(mocker: MockerFixture) -> multiprocessing.Process:
    """A worker that would run in this very process."""
    mocker.patch("multiprocessing.process.BaseProcess._bootstrap", lambda self: self.run())
    process = multiprocessing.Process(target=crash, name="A")
    mocker.patch("multiprocessing.process.current_process", autospec=True, return_value=process)
    return process


@pytest.fixture
def messages() -> list[str]:
    collected: list[str] = []
    logger.add(lambda message: collected.append(message.record["message"]))
    return collected


def test_the_crash_of_a_worker_is_logged_once(worker: multiprocessing.Process, messages: list[str]) -> None:
    """However many Apprisers there are."""
    make_appriser()
    make_appriser()

    with pytest.raises(RuntimeError):
        worker._bootstrap()

    assert messages == ["Uncaught exception in process A: RuntimeError: no luck"]


def test_a_worker_that_is_stopped_while_it_starts_does_not_run(
    worker: multiprocessing.Process, messages: list[str], mocker: MockerFixture
) -> None:
    make_appriser()
    mocker.patch.object(global_appriser, "_interruption", SystemExit(143))

    with pytest.raises(SystemExit):
        worker._bootstrap()

    assert messages == []


def test_a_worker_whose_exception_cannot_describe_itself_is_still_reported(
    worker: multiprocessing.Process, messages: list[str], mocker: MockerFixture
) -> None:
    class SpeechlessError(Exception):
        def __str__(self) -> str:
            raise RuntimeError

    mocker.patch.object(worker, "run", side_effect=SpeechlessError)
    make_appriser()

    with pytest.raises(SpeechlessError):
        worker._bootstrap()

    assert len(messages) == 1
    assert messages[0].startswith("Uncaught exception in process A: SpeechlessError: ")


def test_a_pool_reports_the_errors_of_its_workers_itself(
    worker: multiprocessing.Process, messages: list[str], mocker: MockerFixture
) -> None:
    """It replaces a worker that dies, so one that cannot start would alert without end."""
    mocker.patch.object(crash, "__module__", "multiprocessing.pool")
    make_appriser()

    with pytest.raises(RuntimeError):
        worker._bootstrap()

    assert messages == []


def test_a_worker_keeps_what_was_logged_while_it_was_starting(mocker: MockerFixture) -> None:
    """Only what it inherited is its parent's."""
    appriser = make_appriser()
    logger.error("import failed")

    appriser._drop_inherited_logs()
    assert len(appriser.buffer) == 1

    mocker.patch("os.getpid", autospec=True, return_value=0)
    appriser._drop_inherited_logs()
    assert not appriser.buffer


def test_the_first_alert_imports_nothing(tmp_path: Path) -> None:
    """A process that is forked at that moment would wait forever: the thread that imports is not there to finish it."""
    code = """
        import http.server
        import threading

        class Server(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):  # imports something as well
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        appriser.apprise_obj.clear()
        appriser.add(f"json://127.0.0.1:{server.server_port}")
        assert appriser._services
        before = set(sys.modules)
        logger.error("boom")
        appriser.send_notification()
        assert not appriser.buffer
        print(*(set(sys.modules) - before))
        """

    assert received(tmp_path, code) == [""]
