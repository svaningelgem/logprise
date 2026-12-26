"""Alerts from the workers of a ``multiprocessing.Pool``.

A pool stops its workers with SIGTERM, usually as soon as the program has their results. They are waiting for another
task then, or already ending, and what they logged in the last minute would never be sent. So a worker that still has
errors sends them first when the signal comes between two tasks. A task that is running is stopped right away.

A program can have its own handler for the signal, and that is called as always. It only has to wait for an alert
that the worker is sending at its end.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable
    from multiprocessing.process import BaseProcess


class PoolWorker:
    """This process, before it takes its first task from the pool."""

    def __init__(
        self, process: BaseProcess, *, has_errors: Callable[[], bool], send: Callable[[], None], timeout: float
    ) -> None:
        self._has_errors = has_errors
        self._send = send
        self._timeout = timeout
        self._signals: tuple[int, int] | None = None  # a pipe, for the number of every signal that arrives
        self._has_thread = False
        self._is_holding = False
        self._previous_fd = -1

        # What multiprocessing.pool.worker is called with
        tasks, results = process._args[:2]  # type: ignore[attr-defined]
        self._get, self._put = tasks.get, results.put
        tasks.get, results.put = self.get, self.put

    def put(self, result: object) -> None:
        self._hold_signal()  # it can come as soon as the pool has this result
        self._put(result)

    def get(self) -> object:
        self._hold_signal()
        task = self._get()
        if task is not None and self._is_holding:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)  # first, or a signal in between would be lost
            signal.set_wakeup_fd(self._previous_fd)
            self._is_holding = False
        return task

    def end(self) -> None:
        """Send what is left when this process ends. The signal can still come, and has to wait for that."""
        is_main = threading.current_thread() is threading.main_thread()  # which is where Python handles signals
        if not is_main or not self._has_errors():
            self._send()
            return
        limits: list[threading.Timer] = []  # one for every signal that comes meanwhile
        handler = signal.signal(signal.SIGTERM, lambda signum, frame: limits.append(self._limit_time()))
        try:
            self._send()
        finally:
            signal.signal(signal.SIGTERM, handler or signal.SIG_DFL)
        if limits:
            for limit in limits:
                limit.cancel()
            os.kill(os.getpid(), signal.SIGTERM)

    def _hold_signal(self) -> None:
        """Have a thread look out for SIGTERM, unless there is nothing to send or the program has its own handler.

        A handler does not do: Python runs that in the main thread, which can be stuck in the pool by then.
        """
        if self._is_holding or not self._has_errors() or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return
        try:
            if self._signals is None:
                self._signals = os.pipe()
                os.set_blocking(self._signals[1], False)
            if not self._has_thread:
                thread = threading.Thread(target=self._stop, args=self._signals[:1], daemon=True, name="logprise-pool")
                thread.start()
                self._has_thread = True
        except (OSError, RuntimeError):  # no more files, or threads. The pool still needs the results.
            return
        self._previous_fd = signal.set_wakeup_fd(self._signals[1])
        signal.signal(signal.SIGTERM, lambda signum, frame: None)
        self._is_holding = True

    def _stop(self, signals: int) -> None:
        while signal.SIGTERM not in (number := os.read(signals, 1)):
            with contextlib.suppress(OSError):  # it is for an event loop of the program, if there is one
                os.write(self._previous_fd, number)
        try:
            self._limit_time()
            self._send()
        finally:
            os.kill(os.getpid(), signal.SIGKILL)

    def _limit_time(self) -> threading.Timer:
        """The pool waits for this process, also when a service hangs."""
        limit = threading.Timer(self._timeout, os.kill, (os.getpid(), signal.SIGKILL))
        limit.daemon = True
        limit.start()
        return limit
