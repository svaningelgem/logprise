"""One optional file, ``logprise.conf``, can hold both the apprise services and the scripts to ignore."""

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import make_appriser
from loguru import logger
from pytest_mock import MockerFixture

from logprise import Appriser


SCRIPT = """\
import apprise.cli
from apprise.decorators import notify

apprise.cli.DEFAULT_CONFIG_PATHS = ()  # ignore any real config on this machine

from logprise import logger


@notify(on="printer")
def printer(body, *args, **kwargs):
    print("NOTIFIED", body, flush=True)


logger.error("boom")
"""


@pytest.fixture
def system_config(tmp_path: Path, mocker: MockerFixture) -> Path:
    """The only logprise config files consulted are this one and ``home_config``; neither exists yet."""
    path = tmp_path / "system.conf"
    mocker.patch("logprise._CONFIG_PATHS", (str(path), str(tmp_path / "home.conf")))
    return path


@pytest.fixture
def home_config(system_config: Path) -> Path:
    return system_config.with_name("home.conf")


@pytest.fixture
def warnings() -> list[str]:
    messages: list[str] = []
    logger.add(messages.append, level="WARNING")
    return messages


def hosts(appriser: Appriser) -> list[str]:
    return [service.host for service in appriser._services]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("[apprise]\njson://one\njson://two\n\n[ignore]\n-c\n", id="as documented"),
        pytest.param(
            "  [ Apprise ]\n    json://one\n\n    ops=json://two\n  [ignore]\n    # why\n    -c\n    ; /old\n",
            id="indented, with comments and a tag",
        ),
        pytest.param("json://one\njson://two\n[ignore]\n-c\n", id="an apprise text config with a section added"),
        pytest.param("[apprise]\njson://one\n[ignore]\n-c\n[apprise]\njson://two\n", id="a section in two parts"),
        pytest.param("\ufeff[ignore]\n-c\n[apprise]\njson://one\njson://two\n", id="saved by a Windows editor"),
        pytest.param("[ignore]\n-c\n[apprise]  # mine\njson://one\njson://two\n", id="a comment after a header"),
        pytest.param("[ignore]\n-c\n[apprise\njson://one\njson://two\n", id="a header that is not closed"),
    ],
)
def test_both_sections_are_read(system_config: Path, content: str) -> None:
    system_config.write_text(content, encoding="utf-8")

    appriser = make_appriser()

    assert (hosts(appriser), appriser._ignored_scripts) == (["one", "two"], {"-c"})


def test_a_real_process_notifies_the_services_from_the_config_file(tmp_path: Path) -> None:
    (tmp_path / ".logprise.conf").write_text("[apprise]\nprinter://\nprinter://dev\n[ignore]\n")
    env = os.environ | {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}

    result = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, check=True)

    assert result.stdout.count("NOTIFIED") == 2  # both, although their url() is the same
    assert "boom" in result.stdout


def test_a_service_that_is_listed_more_than_once_counts_once(
    system_config: Path, tmp_path: Path, mocker: MockerFixture
) -> None:
    (tmp_path / "apprise").write_text("json://own\njson://both\n")
    mocker.patch("apprise.cli.DEFAULT_CONFIG_PATHS", [str(tmp_path / "apprise")])
    system_config.write_text("[apprise]\nJSON://both/\njson://one\n")
    sent = mocker.patch("apprise.plugins.custom_json.NotifyJSON.send", autospec=True, return_value=True)
    appriser = make_appriser()
    appriser.add("json://one")

    logger.error("boom")
    appriser.send_notification()

    assert [call.args[0].host for call in sent.call_args_list] == ["own", "both", "one"]


def test_two_recipients_on_one_account_are_not_duplicates(system_config: Path) -> None:
    system_config.write_text(
        "[apprise]\nmailto://me:pw@example.com?to=ann@example.com\nmailto://me:pw@example.com?to=bob@example.com\n"
    )

    assert len(make_appriser()._services) == 2


def test_a_malformed_service_costs_only_that_service(system_config: Path, warnings: list[str]) -> None:
    system_config.write_text("[apprise]\njson://one\nmailto:/me@example.com\njson://two\n")

    assert hosts(make_appriser()) == ["one", "two"]
    assert "service 2" in warnings.pop()


def test_home_config_replaces_the_system_one_per_section(system_config: Path, home_config: Path) -> None:
    system_config.write_text("[apprise]\njson://system\n[ignore]\n/system\n")
    home_config.write_text("[ignore]\n/home\n")
    appriser = make_appriser()
    assert (hosts(appriser), appriser._ignored_scripts) == (["system"], {"/home"})

    home_config.write_text("[apprise]\n")
    appriser = make_appriser()
    assert (hosts(appriser), appriser._ignored_scripts) == ([], {"/system"})


def test_a_broken_config_is_reported_and_skipped(system_config: Path, home_config: Path, warnings: list[str]) -> None:
    system_config.write_bytes(b"[apprise]\njson://system\n\xff\n")
    home_config.write_text("[apprise]\njson://home\n")
    assert hosts(make_appriser()) == ["home"]
    assert str(system_config) in warnings.pop()

    system_config.unlink()
    system_config.mkdir()  # unreadable for every user, root included
    assert hosts(make_appriser()) == ["home"]
    assert str(system_config) in warnings.pop()


@pytest.mark.parametrize("path", ["missing.conf", "a_file/logprise.conf"])
def test_having_no_config_is_nothing_to_warn_about(
    tmp_path: Path, mocker: MockerFixture, warnings: list[str], path: str
) -> None:
    (tmp_path / "a_file").touch()  # a home like /dev/null, as some services have
    mocker.patch("logprise._CONFIG_PATHS", (str(tmp_path / path),))

    make_appriser()

    assert not warnings


@pytest.mark.parametrize("line", ["json://me:s3cret@example.com", "scratch/probe.py", "$HOME/scratch/", "/scratch\0"])
def test_an_ignored_script_that_can_never_match_is_reported(
    system_config: Path, warnings: list[str], line: str
) -> None:
    """Without quoting the line: a service that ended up in the wrong section holds a password."""
    system_config.write_text(f"[ignore]\n-c\n{line}\n")

    assert make_appriser()._ignored_scripts == {"-c"}
    assert "script 2" in warnings[0]
    assert line not in warnings[0]


def test_an_unknown_section_is_reported_and_skipped(system_config: Path, warnings: list[str]) -> None:
    system_config.write_text("[aprise]\njson://one\n[ignore]\n-c\n[old-ignore]\n/scratch\n")

    appriser = make_appriser()

    assert (hosts(appriser), appriser._ignored_scripts) == ([], {"-c"})
    assert "aprise, old-ignore" in warnings.pop()


@pytest.mark.parametrize(
    ("service", "logged"),
    [
        pytest.param("mailto://me:s3cret@example.com", "example.com", id="valid"),
        pytest.param("ops=mailto://me:s3cret@example.com", "example.com", id="tagged"),
        pytest.param("mailto:/me:s3cret@example.com", "service 1", id="mistyped"),
        pytest.param("- mailto://me:s3cret@example.com", "service 1", id="copied from a yaml config"),
        pytest.param("[mailto://me:s3cret@example.com]", "service 1", id="in brackets, like a section"),
        pytest.param("slak://me:s3cret@example.com", "example.com", id="unknown to apprise"),
    ],
)
def test_no_password_reaches_the_log(
    system_config: Path, caplog: pytest.LogCaptureFixture, service: str, logged: str
) -> None:
    """Not even in an error about the line, which would be sent on to the other services."""
    caplog.set_level(logging.DEBUG)
    system_config.write_text(f"[apprise]\n{service}\n")

    len(make_appriser().apprise_obj)  # apprise only looks at the services when it needs them

    assert logged in caplog.text
    assert "s3cret" not in caplog.text


def test_windows_has_no_config_for_every_user(system_config: Path, warnings: list[str], mocker: MockerFixture) -> None:
    """There, /etc is a folder on the current drive. Any user may create it, and would get the alerts of the others."""
    system_config.write_text("[apprise]\njson://system\n")
    appriser = Appriser()

    mocker.patch("os.name", "nt")
    appriser._load_logprise_config()
    mocker.stopall()

    assert hosts(appriser) == []
    assert not warnings  # it was not even tried
