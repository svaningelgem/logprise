"""End-to-end check that a test's error logs never reach the flush at exit.

Spawns a real pytest subprocess that actually exits. The inline test file
registers its own shutdown hook with ``threading`` *after* importing logprise,
so by LIFO order that hook runs *before* logprise's first flush -- capturing
``len(appriser.buffer)`` at that moment. An ``atexit`` handler would be too
late: that flush has emptied the buffer by then, whatever was in it.

If the autouse buffer-clearing fixture in ``logprise.pytest_plugin`` did its
job, the buffer is empty by then and the sentinel file reads ``"0"``.
"""

import subprocess
import sys
import textwrap
from pathlib import Path


def test_sessionfinish_clears_buffer(tmp_path: Path) -> None:
    sentinel = tmp_path / "buffer_len.txt"
    test_file = tmp_path / "test_emits_error.py"
    test_file.write_text(
        textwrap.dedent(
            f"""\
            import threading
            from pathlib import Path

            import apprise

            from logprise import appriser, logger

            # Defend against a developer machine with real apprise config: if the
            # sessionfinish hook ever regresses, this keeps the subprocess from
            # paging via real services. The buffer-length sentinel below is the
            # actual signal we measure.
            appriser.apprise_obj = apprise.Apprise()

            _SENTINEL = Path({sentinel.as_posix()!r})


            def _record_buffer_state() -> None:
                _SENTINEL.write_text(str(len(appriser.buffer)))


            # Registered AFTER logprise's own hook -> fires FIRST in LIFO order,
            # capturing the buffer state at the moment logprise is about to flush.
            threading._register_atexit(_record_buffer_state)


            def test_emits_error() -> None:
                logger.error("boom")
            """
        )
    )

    subprocess.run(
        [sys.executable, "-m", "pytest", str(test_file), "-q"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert sentinel.read_text() == "0", f"Expected appriser.buffer empty at exit; got {sentinel.read_text()!r}"
