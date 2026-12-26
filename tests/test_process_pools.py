"""Alerts from the workers of a ``multiprocessing.Pool``, which it stops as soon as the program has its results."""

import multiprocessing
import multiprocessing.pool
import os
import signal
import subprocess
import sys
import textwrap
import threading
from collections.abc import Generator
from pathlib import Path
from queue import Queue

import pytest
from apprise import Apprise
from conftest import NoOpNotifier, make_appriser
from pytest_mock import MockerFixture

from logprise import appriser, logger


pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows stops a process without a signal")

SCRIPT = """\
import multiprocessing
import os
import signal
import sys
import time

import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import appriser, logger


@notify(on="slow")
def slow(body, *args, **kwargs):
    time.sleep(0.3)
    # one write: several processes share this output
    sys.stdout.write("".join(f"{line.split(' - ')[-1]}\\n" for line in body.splitlines() if "ERROR" in line))
    sys.stdout.flush()


def work(n):
    logger.error(f"in task {n}")
    time.sleep(0.2)  # so that every worker gets a task


appriser.add("slow://")
Pool = multiprocessing.get_context(sys.argv[1]).Pool
"""


def received(tmp_path: Path, method: str, code: str) -> list[str]:
    """The errors in the alerts of a program and its workers."""
    script = tmp_path / "job.py"
    script.write_text(SCRIPT + textwrap.dedent(code))
    result = subprocess.run([sys.executable, script, method], capture_output=True, text=True, check=True, timeout=20)
    return sorted(result.stdout.splitlines())


@pytest.mark.parametrize("method", ["fork", "spawn"])
@pytest.mark.parametrize(
    "code",
    [
        pytest.param("with Pool(3) as pool:\n    pool.map(work, range(3))", id="with block"),
        pytest.param("pool = Pool(3)\npool.map(work, range(3))", id="never closed"),
        pytest.param("with Pool(3, maxtasksperchild=1) as pool:\n    pool.map(work, range(3))", id="one task each"),
        pytest.param(
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))\n"
            "with Pool(3) as pool:\n    pool.map(work, range(3))",
            id="in a program that catches the signal",
        ),
    ],
)
def test_the_errors_of_every_worker_arrive(tmp_path: Path, method: str, code: str) -> None:
    code = f'if __name__ == "__main__":\n{textwrap.indent(code, "    ")}'

    assert received(tmp_path, method, code) == ["in task 0", "in task 1", "in task 2"]


class Service(NoOpNotifier):
    """The signal to end arrives while this one is sending."""

    def send(self, *args: object, **kwargs: object) -> bool:
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        self.calls.append("alert")
        return True


@pytest.fixture
def seen(mocker: MockerFixture) -> Generator[list[str], None, None]:
    """What a worker does that runs in this very process, where it cannot really send a signal."""
    service = Service()
    seen = service.calls
    mocker.patch("os.kill", autospec=True, side_effect=lambda pid, number: seen.append(signal.Signals(number).name))
    mocker.patch.multiple(appriser, apprise_obj=Apprise([service]), buffer=[], _pool_worker=None)
    mocker.patch("multiprocessing.process.BaseProcess._bootstrap", lambda self: self.run())
    make_appriser()
    handler, fd = signal.signal(signal.SIGTERM, signal.SIG_DFL), signal.set_wakeup_fd(-1)
    try:
        yield seen
    finally:
        signal.set_wakeup_fd(fd)
        signal.signal(signal.SIGTERM, handler)


def do_a_task() -> None:
    tasks = Queue()
    tasks.put((0, 0, logger.error, ["in a task"], {}))
    tasks.put(None)
    multiprocessing.Process(target=multiprocessing.pool.worker, args=(tasks, Queue()))._bootstrap()


def test_a_signal_between_two_tasks_waits_for_the_alert(seen: list[str]) -> None:
    do_a_task()
    [thread] = [thread for thread in threading.enumerate() if thread.name == "logprise-pool"]

    os.write(signal.set_wakeup_fd(-1), bytes([signal.SIGUSR1, signal.SIGTERM]))  # as Python does when they arrive
    thread.join(timeout=10)

    assert seen == ["alert", "SIGKILL"]


def test_a_signal_at_the_end_waits_for_the_alert(seen: list[str]) -> None:
    """The handler of the program gets it after that."""
    signal.signal(signal.SIGTERM, print)
    do_a_task()

    appriser._flush_at_exit()

    assert seen == ["alert", "SIGTERM"]
    assert signal.getsignal(signal.SIGTERM) is print


def test_a_worker_that_is_busy_is_stopped_at_once(tmp_path: Path) -> None:
    """Whatever it has logged before: it may be waiting for something that never comes."""
    code = """
        with Pool(1) as pool:
            pool.apply(work, [1])
            start = time.monotonic()
            pool.apply_async(time.sleep, [30])
            time.sleep(0.2)
        assert time.monotonic() - start < 5
        """

    assert received(tmp_path, "fork", code) == []


CATCHES_THE_SIGNAL = "signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))"
either_way = pytest.mark.parametrize("prepare", ["", CATCHES_THE_SIGNAL], ids=["default", "catches the signal"])


def test_a_service_that_hangs_does_not_keep_the_pool(tmp_path: Path) -> None:
    code = """
        import logprise

        logprise._EXIT_TIMEOUT = 0.5
        notify(on="hangs")(lambda *args, **kwargs: time.sleep(30))
        appriser.apprise_obj.clear()
        appriser.add("hangs://")
        start = time.monotonic()
        with Pool(3) as pool:
            pool.map(work, range(3))
        assert time.monotonic() - start < 10
        """

    assert received(tmp_path, "fork", code) == []


def test_a_worker_without_errors_is_stopped_at_once_at_its_end_as_well(tmp_path: Path) -> None:
    code = """
        import threading


        def begin(_):
            threading.Thread(target=time.sleep, args=[30]).start()


        pool = Pool(1)
        pool.map(begin, [0])
        pool.close()
        time.sleep(0.5)  # so that the worker only waits for its thread
        pool.terminate()
        pool.join()
        assert pool._pool[0].exitcode == -signal.SIGTERM
        """

    assert received(tmp_path, "fork", code) == []


def test_a_worker_gives_a_program_its_signals_back(tmp_path: Path) -> None:
    """While it runs a task, the process works as it did before."""
    code = """
        def prepare():
            global reader
            reader, writer = os.pipe()
            os.set_blocking(writer, False)
            signal.set_wakeup_fd(writer)
            signal.signal(signal.SIGUSR1, lambda *_: None)


        def look(_):
            os.kill(os.getpid(), signal.SIGUSR1)
            return os.read(reader, 1)[0], signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


        with Pool(1, prepare) as pool:
            pool.apply(work, [1])
            assert pool.apply(look, [0]) == (signal.SIGUSR1, True)
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


@pytest.mark.parametrize(
    ("prepare", "after_the_first"), [("", True), ("start.failures = 2", False)], ids=["always", "no thread at first"]
)
def test_a_worker_holds_the_signal_after_every_task(tmp_path: Path, prepare: str, after_the_first: bool) -> None:
    code = f"""
        import threading
        import types

        from logprise._pool import PoolWorker


        def start(self):
            if start.failures:
                start.failures -= 1
                raise RuntimeError("can't start new thread")
            start.original(self)


        def look():
            fd = signal.set_wakeup_fd(-1)
            signal.set_wakeup_fd(fd)
            fds.add(fd)
            return signal.getsignal(signal.SIGTERM) != signal.SIG_DFL


        start.original, start.failures, threading.Thread.start = threading.Thread.start, 0, start
        {prepare}
        fds, seen = set(), []
        tasks = types.SimpleNamespace(get=iter([1, 2, 3, None]).__next__)
        results = types.SimpleNamespace(put=lambda result: seen.append(look()))
        worker = types.SimpleNamespace(run=None, _args=(tasks, results))
        PoolWorker(worker, has_errors=lambda: True, send=None, timeout=0)
        for task in iter(tasks.get, None):
            seen.append(look())
            results.put(task)
        assert seen == [False, {after_the_first}, False, True, False, True]
        assert look(), "nor does the end give it back"
        assert len(fds) == 2, "one is that of the program"
        assert [thread.name for thread in threading.enumerate()].count("logprise-pool") == 1
        """

    assert received(tmp_path, "fork", code) == []


# A pool tells its workers to end, and stops the ones that have not heard it yet. Here that is all of them.
NOBODY_HEARS_IT = """
from multiprocessing import pool as pools

pools.Pool._help_stuff_finish = staticmethod(lambda *_: None)  # else the pool would wait for this lock itself


def prepare(*args):
    if args:
        logger.error(*args)
    time.sleep(0.5)


def run(*args):
    with Pool(2, prepare, args) as pool:
        pool._inqueue._rlock.acquire()  # while the workers are in there
        time.sleep(1)
        return pool._pool
"""


def test_a_worker_without_errors_is_left_alone(tmp_path: Path) -> None:
    code = "assert [worker.exitcode for worker in run()] == [-signal.SIGTERM] * 2"

    assert received(tmp_path, "fork", NOBODY_HEARS_IT + code) == []


def test_nor_does_it_touch_the_signal_at_its_end(tmp_path: Path) -> None:
    """Python loses a signal that comes just while its handler changes, and says so."""
    code = """
        signal.signal = lambda *args: os.write(1, b"changed\\n")
        with Pool(2) as pool:
            pool.map(abs, range(2))
            pool.close()
            pool.join()
        """

    assert received(tmp_path, "fork", code) == []


def test_a_worker_that_is_stopped_while_it_starts_does_end(tmp_path: Path) -> None:
    """Python ignores what a signal handler raises in a function that it calls after a fork, as it does here."""
    code = """
        import atexit


        def signal_arrives():
            sys.exit(143)


        Process = multiprocessing.get_context("fork").Process
        other = Process(target=time.sleep, args=[30], daemon=True)
        other.start()
        atexit.register(os.write, 1, b"the end of the program\\n")
        appriser._start_periodic_flush = signal_arrives
        worker = Process(target=time.sleep, args=[30])
        worker.start()
        worker.join(timeout=5)
        assert worker.exitcode == 143
        time.sleep(0.2)
        assert other.is_alive(), "it has nothing to do with the processes of its parent"
        """

    assert received(tmp_path, "fork", code) == ["the end of the program"]


def test_a_worker_that_cannot_have_another_thread_does_its_work(tmp_path: Path) -> None:
    """It can do without the thread that sends its errors after a minute: its end sends them as well."""
    code = """
        def start():
            raise RuntimeError("can't start new thread")


        appriser._start_periodic_flush = start
        worker = multiprocessing.get_context("fork").Process(target=work, args=[1])
        worker.start()
        worker.join()
        assert worker.exitcode == 0
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


@pytest.mark.parametrize(
    "use_up",
    [
        pytest.param("resource.setrlimit(resource.RLIMIT_NOFILE, (3, 3))", id="files"),
        pytest.param("threading._start_joinable_thread = threading._start_new_thread = no_more", id="threads"),
    ],
)
def test_a_worker_with_nothing_left_still_hands_over_its_results(tmp_path: Path, use_up: str) -> None:
    """A program that runs out of files logs that, and it would wait forever for a result that never comes."""
    code = f"""
        import resource
        import threading


        def no_more(*args, **kwargs):
            raise RuntimeError("can't start new thread")


        def use_up(n):
            {use_up}
            logger.error(f"in task {{n}}")
            return n


        with Pool(1) as pool:
            assert pool.map(use_up, range(3), chunksize=1) == [0, 1, 2]
            pool.close()
            pool.join()
        """

    assert received(tmp_path, "fork", code) == ["in task 0", "in task 1", "in task 2"]


def test_a_signal_between_two_steps_is_not_lost(tmp_path: Path) -> None:
    """The program would wait forever for a worker that does not know that it has to end."""
    code = """
        set_wakeup_fd, set_handler = signal.set_wakeup_fd, signal.signal


        def slow_set_wakeup_fd(*args):
            previous = set_wakeup_fd(*args)
            time.sleep(0.3)
            return previous


        def slow_set_handler(*args):
            previous = set_handler(*args)
            time.sleep(0.3)
            return previous


        signal.set_wakeup_fd, signal.signal = slow_set_wakeup_fd, slow_set_handler
        with Pool(1) as pool:
            results = pool.imap(work, range(3))
            next(results)  # so the worker is taking the second one
            time.sleep(0.1)
        """

    assert received(tmp_path, "fork", code) == [], "it stops at once with a task"


def test_a_signal_that_arrived_earlier_does_not_stop_the_next_process(tmp_path: Path) -> None:
    code = """
        start = appriser._start_periodic_flush


        def signal_arrives():
            appriser._start_periodic_flush = start
            sys.exit(143)


        appriser._start_periodic_flush = signal_arrives
        if os.fork():  # Python ignored it in the other one, which goes on
            os._exit(os.waitstatus_to_exitcode(os.wait()[1]))
        worker = multiprocessing.get_context("fork").Process(target=work, args=[1])
        worker.start()
        worker.join()
        assert worker.exitcode == 0
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


def test_the_alert_that_a_worker_is_sending_arrives(tmp_path: Path) -> None:
    code = """
        appriser.first_error_delay = 0.1  # so while it is still in its task
        with Pool(2) as pool:
            pool.map(work, range(2))
        """

    assert received(tmp_path, "fork", code) == ["in task 0", "in task 1"]


@pytest.mark.parametrize(
    ("prepare", "exit_code"),
    [("", "-signal.SIGKILL"), (CATCHES_THE_SIGNAL, "143")],
    ids=["default", "catches the signal"],
)
def test_the_errors_of_a_worker_that_never_got_a_task_arrive(tmp_path: Path, prepare: str, exit_code: str) -> None:
    code = f"""
{prepare}
assert [worker.exitcode for worker in run("in the initializer")] == [{exit_code}] * 2
"""

    assert received(tmp_path, "fork", NOBODY_HEARS_IT + code) == ["in the initializer"] * 2


def test_a_service_that_hangs_does_not_keep_a_worker_that_never_got_a_task(tmp_path: Path) -> None:
    code = """
import logprise

logprise._EXIT_TIMEOUT = 0.5
notify(on="hangs")(lambda *args, **kwargs: time.sleep(30))
appriser.apprise_obj.clear()
appriser.add("hangs://")
start = time.monotonic()
run("in the initializer")
assert time.monotonic() - start < 10
"""

    assert received(tmp_path, "fork", NOBODY_HEARS_IT + code) == []


def test_the_errors_of_a_worker_that_is_still_handing_over_its_result_arrive(tmp_path: Path) -> None:
    code = """
        from multiprocessing.queues import SimpleQueue

        put = SimpleQueue.put


        def slow_put(self, result):
            put(self, result)
            if multiprocessing.parent_process():
                time.sleep(0.5)


        SimpleQueue.put = slow_put
        with Pool(1) as pool:
            pool.apply(work, [1])
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


# The signal comes while a worker that has ended by itself is sending its errors.
WHILE_IT_SENDS = """
import logprise

Pool = multiprocessing.get_context("fork").Pool
is_sending = multiprocessing.get_context("fork").Event()


@notify(on="watched")
def watched(*args, **kwargs):
    is_sending.set()
    return service(*args, **kwargs)


def stop_while_it_sends(*args):
    pool = Pool(1, *args)
    pool.apply(work, [1])
    pool.close()
    assert is_sending.wait(10)
    start = time.monotonic()
    pool.terminate()
    pool.join()
    assert time.monotonic() - start < 10
    return pool._pool


def stop(*_):
    os.write(1, b"stopped\\n")
    sys.exit(143)


service = slow
appriser.apprise_obj.clear()
appriser.add("watched://")
"""


@pytest.mark.parametrize(
    ("prepare", "also"),
    [("", []), ("signal.signal(signal.SIGTERM, stop)", ["stopped"])],
    ids=["default", "catches the signal"],
)
def test_a_worker_that_ends_by_itself_is_not_cut_off(tmp_path: Path, prepare: str, also: list[str]) -> None:
    """The handler of a program gets its turn after that."""
    code = f"{WHILE_IT_SENDS}\n{prepare}\nstop_while_it_sends()\n"

    assert received(tmp_path, "fork", code) == ["in task 1", *also]


def test_nor_does_it_keep_the_pool_when_the_service_hangs(tmp_path: Path) -> None:
    code = f"""{WHILE_IT_SENDS}
logprise._EXIT_TIMEOUT = 0.5
service = lambda *args, **kwargs: time.sleep(30)
signal.signal(signal.SIGTERM, stop)
stop_while_it_sends()
"""

    assert received(tmp_path, "fork", code) == []


def test_nor_when_one_of_its_threads_goes_on(tmp_path: Path) -> None:
    """The handler of a program ends that as well."""
    code = f"""{WHILE_IT_SENDS}
import threading


def tick():
    threading.Timer(0.1, tick).start()


signal.signal(signal.SIGTERM, stop)
stop_while_it_sends(tick)
"""

    assert received(tmp_path, "fork", code) == ["in task 1", "stopped"]


def test_the_rest_of_the_worker_has_all_the_time_that_the_program_gives_it(tmp_path: Path) -> None:
    """When its handler does not end the worker. Only the alert has a limit."""
    code = f"""{WHILE_IT_SENDS}
import threading


def finish():
    time.sleep(2)
    os.write(1, b"finished\\n")


logprise._EXIT_TIMEOUT = 1
signal.signal(signal.SIGTERM, lambda *_: os.write(1, b"stopped\\n"))
stop_while_it_sends(threading.Thread(target=finish).start)
"""

    assert received(tmp_path, "fork", code) == ["finished", "in task 1", "stopped"]


def test_a_task_can_clean_up_in_a_thread(tmp_path: Path) -> None:
    """Python only allows the main thread to change what a signal does."""
    code = """
        import threading


        def clean_up(n):
            logger.error(f"in task {n}")
            thread = threading.Thread(target=appriser.cleanup)
            thread.start()
            thread.join()
            return len(appriser.buffer)


        with Pool(1) as pool:
            assert pool.apply(clean_up, [1]) == 0
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


def test_the_handler_of_a_program_is_called_in_every_worker(tmp_path: Path) -> None:
    """There may be something else to stop, such as a browser that the worker has started."""
    code = f"""{WHILE_IT_SENDS}
appriser.apprise_obj.clear()
appriser.add("slow://")
signal.signal(signal.SIGTERM, stop)
with Pool(3) as pool:
    pool.map(work, range(3))
"""

    assert received(tmp_path, "fork", code) == ["in task 0", "in task 1", "in task 2", *["stopped"] * 3]


def test_a_worker_that_a_task_ends_has_all_the_time_it_needs(tmp_path: Path) -> None:
    """Nobody waits for it."""
    code = """
        import logprise

        logprise._EXIT_TIMEOUT = 0.1


        def leave(n):
            logger.error(f"in task {n}")
            sys.exit(1)


        with Pool(1) as pool:
            pool.apply_async(leave, [1])
            time.sleep(1.5)
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


def test_the_event_loop_of_a_worker_gets_the_other_signals(tmp_path: Path) -> None:
    """It hears of them in the same way."""
    code = """
        import asyncio


        def prepare():
            global loop, seen
            loop, seen = asyncio.new_event_loop(), []
            loop.add_signal_handler(signal.SIGUSR1, seen.append, "SIGUSR1")


        def look(_):
            loop.run_until_complete(asyncio.sleep(0.1))
            return seen


        with Pool(1, prepare) as pool:
            pool.apply(work, [1])
            os.kill(pool._pool[0].pid, signal.SIGUSR1)  # which waits for the next task
            time.sleep(0.3)
            assert pool.apply(look, [0]) == ["SIGUSR1"]
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


@either_way
def test_a_worker_that_nobody_stops_has_all_the_time_it_needs(tmp_path: Path, prepare: str) -> None:
    """Many services pause between two messages, so an alert for several of them can take a while."""
    code = f"""
        import logprise

        logprise._EXIT_TIMEOUT = 0.1
        {prepare}
        with Pool(2) as pool:
            pool.map(work, range(2))
            pool.close()
            pool.join()
        """

    assert received(tmp_path, "fork", code) == ["in task 0", "in task 1"]


@either_way
def test_a_service_that_is_down_is_tried_once(tmp_path: Path, prepare: str) -> None:
    """The program waits for that."""
    code = f"""
        notify(on="down")(lambda *args, **kwargs: bool(os.write(1, b"attempt\\n")) and False)
        appriser.apprise_obj.clear()
        appriser.add("down://")
        {prepare}
        with Pool(1) as pool:
            pool.apply(work, [1])
            pool.close()
            pool.join()
        """

    assert received(tmp_path, "fork", code) == ["attempt"]


def test_another_signal_does_not_stop_a_worker(tmp_path: Path) -> None:
    code = """
        def look(_):
            return os.getpid()


        with Pool(1, signal.signal, [signal.SIGUSR1, lambda *_: None]) as pool:
            pool.apply(work, [1])
            worker = pool._pool[0].pid
            os.kill(worker, signal.SIGUSR1)
            time.sleep(0.5)
            assert pool.apply(look, [0]) == worker
        """

    assert received(tmp_path, "fork", code) == ["in task 1"]


def test_a_worker_can_finish_what_it_does_in_another_thread(tmp_path: Path) -> None:
    """When the program waits for it, however long that takes."""
    code = """
        import threading

        import logprise

        logprise._EXIT_TIMEOUT = 0.5


        def work_on():
            time.sleep(1.5)
            os.write(1, b"finished\\n")


        def begin(n):
            threading.Thread(target=work_on).start()
            logger.error(f"in task {n}")


        with Pool(1) as pool:
            pool.apply(begin, [1])
            pool.close()
            pool.join()
        """

    assert received(tmp_path, "fork", code) == ["finished", "in task 1"]
