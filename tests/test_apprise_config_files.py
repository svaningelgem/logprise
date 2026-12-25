"""apprise's own config files are read the way its command line reads them."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import make_appriser
from pytest_mock import MockerFixture

from logprise import Appriser, logger


@pytest.fixture
def config(tmp_path: Path, mocker: MockerFixture) -> Path:
    """The only apprise config file there is."""
    path = tmp_path / "apprise.conf"
    mocker.patch("apprise.cli.DEFAULT_CONFIG_PATHS", [str(path)])
    return path


def hosts(appriser: Appriser) -> list[str]:
    return [service.host for service in appriser.apprise_obj]


def test_included_files_are_followed_as_deep_as_configured(config: Path) -> None:
    config.write_text("json://own\ninclude more.conf\n")
    config.with_name("more.conf").write_text("json://included\ninclude deeper.conf\n")
    config.with_name("deeper.conf").write_text("json://deeper\n")

    assert hosts(make_appriser()) == ["own", "included"]  # the default of apprise's command line
    assert hosts(make_appriser(recursion_depth=0)) == ["own"]
    assert hosts(make_appriser(recursion_depth=2)) == ["own", "included", "deeper"]


@pytest.mark.parametrize(
    ("path", "decoder"),
    [
        pytest.param("~/apprise.conf", os.path.expanduser, id="posix"),
        pytest.param("$APPDATA/apprise.conf", os.path.expandvars, id="windows"),
    ],
)
def test_a_path_is_completed_the_way_apprise_does_it(
    config: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, path: str, decoder: Callable[[str], str]
) -> None:
    config.write_text("json://own\n")
    for home in ("HOME", "USERPROFILE", "APPDATA"):
        monkeypatch.setenv(home, str(config.parent))
    mocker.patch("logprise._CONFIG_PATHS", ())
    mocker.patch("apprise.utils.disk.__PATH_DECODER", decoder)
    mocker.patch("apprise.cli.DEFAULT_CONFIG_PATHS", [path])

    assert hosts(make_appriser()) == ["own"]


def test_a_path_out_of_reach_is_skipped(config: Path, mocker: MockerFixture) -> None:
    """A service that root starts as another user often keeps root's home, and some users have none."""
    config.write_text("json://own\n")
    locked = config.with_name("locked")
    locked.mkdir(mode=0)  # only keeps out a user who is not root
    paths = ["~no-such-user/.apprise", str(locked / "apprise.conf"), str(config.with_name("missing")), str(config)]
    mocker.patch("apprise.cli.DEFAULT_CONFIG_PATHS", paths)
    warnings: list[str] = []
    logger.add(warnings.append, level="WARNING")

    try:
        assert hosts(make_appriser()) == ["own"]
    finally:
        locked.chmod(0o700)
    assert not warnings
