import logging
from typing import Any, ClassVar, TypeAlias

import apprise
import loguru
from apprise import NotifyFormat
from loguru import logger

__all__: list[str] = ["appriser", "logger"]

# Type definitions

_ServerSpec: TypeAlias = str | dict[str, Any] | apprise.NotifyBase | apprise.AppriseConfig | apprise.ConfigBase

class _UnsetType: ...

_UNSET: _UnsetType
_TEST_RUN: str

class InterceptHandler(logging.Handler):
    LOGGING_FILENAMES: ClassVar[set[str]]
    CURRENT_FILENAME: ClassVar[str]

    def _should_ignore_this_frame(self, frame: object) -> bool: ...
    def emit(self, record: logging.LogRecord) -> None: ...

class Appriser:
    apprise_obj: apprise.Apprise
    buffer: list[loguru.Message]
    _ignored_scripts: set[str]
    recursion_depth: int = ...
    first_error_delay: int | float = 60
    flush_interval: int | float = 3600
    notify_type: str | apprise.NotifyType
    body_format: str | NotifyFormat | None

    def __init__(
        self,
        *,
        apprise_trigger_level: int | str | loguru.Level = "ERROR",
        recursion_depth: int = ...,
        first_error_delay: float = 60,
        flush_interval: float = 3600,
        notify_type: str | apprise.NotifyType = ...,
        body_format: str | NotifyFormat | None = ...,
    ) -> None: ...
    def install(self) -> None: ...
    def add(
        self,
        servers: _ServerSpec | list[_ServerSpec],
        asset: apprise.AppriseAsset | None = None,
        tag: list[str] | None = None,
    ) -> bool: ...
    def clear(self) -> None: ...
    def stop_periodic_flush(self) -> None: ...
    def cleanup(self) -> None: ...
    @property
    def notification_level(self) -> int: ...
    @notification_level.setter
    def notification_level(self, value: int | str | loguru.Level) -> None: ...
    def accumulate_log(self, message: loguru.Message) -> None: ...
    def send_notification(
        self,
        title: str = "Script Notifications",
        notify_type: str | apprise.NotifyType | _UnsetType = ...,
        body_format: str | NotifyFormat | _UnsetType | None = ...,
    ) -> None: ...

appriser: Appriser
