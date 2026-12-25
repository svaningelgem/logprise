"""A project can send logging to loguru itself, with the handler from loguru's README."""

import subprocess
import sys
from pathlib import Path


CONFTEST = """\
import logging

from loguru import logger


class InterceptHandler(logging.Handler):
    def emit(self, record):
        logger.log(record.levelno, record.getMessage())


logging.basicConfig(handlers=[InterceptHandler()], level=0, force=True)
"""


def test_its_test_run_starts(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(CONFTEST)
    (tmp_path / "test_project.py").write_text("def test_something(): pass\n")

    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path), "-q"], capture_output=True, text=True, check=False
    )

    assert "1 passed" in result.stdout
