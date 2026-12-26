# Logprise

[![PyPI version](https://img.shields.io/pypi/v/logprise.svg)](https://pypi.org/project/logprise/)
[![Python versions](https://img.shields.io/pypi/pyversions/logprise.svg)](https://pypi.org/project/logprise/)
[![Build and Test](https://github.com/svaningelgem/logprise/actions/workflows/python.yml/badge.svg)](https://github.com/svaningelgem/logprise/actions/workflows/python.yml)
[![codecov](https://img.shields.io/codecov/c/github/svaningelgem/logprise?logo=codecov)](https://codecov.io/gh/svaningelgem/logprise)
[![License: MIT](https://img.shields.io/pypi/l/logprise.svg)](https://github.com/svaningelgem/logprise/blob/master/LICENSE)

Logprise provides a one-stop logger for your Python application by integrating [loguru](https://github.com/Delgan/loguru/) and [apprise](https://github.com/caronc/apprise). It intercepts all standard `logging` calls and routes them through a unified interface. Above a configurable threshold, errors are automatically sent as alerts via Slack, Discord, email, or 100+ other services - no code changes needed.

## Why Logprise?

Your script crashes at 3 AM. You want to know about it immediately, not when you check logs tomorrow. Logprise automatically captures errors and sends them to your notification service of choice.

**Works with your existing code:** Logprise intercepts standard Python `logging` calls and redirects them through loguru. No need to refactor your codebase or update third-party libraries.

```python
from logprise import logger
import logging

logger.error("Payment processing failed")  # You get notified
logging.error("Database connection lost")  # Also notified (auto-intercepted)
logger.warning("High memory usage")  # Silent (unless configured)
```

## Installation

```bash
pip install logprise
```

## Quick Start

**Step 1:** Configure notification service (create `~/.logprise.conf` file):

```ini
[apprise]
mailto://user:pass@gmail.com
```

**Step 2:** Use it in your code:

```python
from logprise import logger

logger.info("Script started")

# The first error is sent after a minute, later ones every hour, and the rest when the program exits
logger.error("This triggers a notification")
```

That's it. Errors automatically trigger notifications. No configuration needed beyond setting up your notification service.

Already using apprise? Its own config files, such as `~/.apprise`, [keep working too](#notification-services).

## Configuration

### Notification Services

Apprise supports 100+ services. List them under `[apprise]` in `~/.logprise.conf`, the [config file](#configuration-file):

```ini
[apprise]
# Email
mailto://user:pass@gmail.com

# Slack
slack://tokenA/tokenB/tokenC/#channel

# Discord
discord://webhook_id/webhook_token

# Telegram
tgram://bot_token/chat_id
```

See [Apprise's service list](https://github.com/caronc/apprise/wiki) for all options.

Some services limit the length of a message: Discord to 2,000 characters, Telegram to 4,096. An alert that is refused for its length is sent again in a few parts, and a huge one loses its middle. To decide that yourself, add `?overflow=split` or `?overflow=truncate` to the URL of the service.

Apprise's own config files keep working too: `~/.apprise` and its other [standard locations](https://github.com/caronc/apprise/blob/master/apprise/cli.py). Their services are used on top of those in your logprise config. A service of your own, made with apprise's `@notify`, works once your program has imported it: logprise does not look in the plugin folders of apprise's command line.

You can also add services programmatically:

```python
from logprise import appriser

appriser.add("mailto://user:pass@gmail.com")
appriser.add(["slack://token/...", "discord://webhook/..."])
```

### Notification Level

Control which log levels trigger notifications:

```python
from logprise import appriser

appriser.notification_level = "WARNING"  # Notify on WARNING and above
appriser.notification_level = "CRITICAL"  # Only critical issues
appriser.notification_level = 50  # Numeric levels work too
```

Default is ERROR (40).

### Timing Control

Notifications batch to prevent spam. The first error is sent after a minute, together with what was logged by then. Later errors are sent once an hour. When an hour passes without any, the next error counts as the first again. Control when they're sent:

```python
from logprise import appriser

# Change how long the first error waits (default: 60 seconds)
appriser.first_error_delay = 300  # Send it after 5 minutes

# Change flush interval (default: 3600 seconds)
appriser.flush_interval = 1800  # Send later errors every 30 minutes

# Send immediately
appriser.send_notification()

# Clear pending notifications without sending
appriser.clear()
```

If you don't want the early notification, set `first_error_delay` to the same value as `flush_interval`. Messages below ERROR, which you only get with a lower [notification level](#notification-level), wait for the flush interval, or go along with an error.

Notifications automatically flush when your program exits. A program that is stopped from outside, by `timeout`, `systemctl stop` or `docker stop`, doesn't get that far, and what was still waiting is lost. To send it, turn the stop signal into a normal exit:

```python
import signal
import sys

signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
```

Logprise doesn't do this for you, because Python only gets to run that function between its own steps: a program that hangs inside a C library, such as a database driver, would then no longer stop. For the same reason, a `multiprocessing.Pool` can hang when its workers inherit that function. Give them the normal signal back:

```python
Pool(initializer=signal.signal, initargs=(signal.SIGTERM, signal.SIG_DFL))
```

### Configuration File

Besides your services, `~/.logprise.conf` can list one-off scripts to ignore. On Linux and macOS, use `/etc/logprise.conf` to set either for every user of the machine:

```ini
[apprise]
mailto://user:pass@gmail.com
slack://tokenA/tokenB/tokenC/#channel

[ignore]
<stdin>
-c
/tmp/
```

Both sections are optional. When both files have the same section, the one in `~/.logprise.conf` is used. The file holds credentials, so only let the users who run your scripts read it.

**`[apprise]`** lists services, one URL per line. They are used on top of apprise's own config files. A service that is listed more than once still gets each alert once.

**`[ignore]`** lists scripts whose errors should not notify anyone. Each line is `<stdin>` (code piped into Python, such as a shell heredoc), `-c` (`python -c "..."`), or the full path of a script or a folder of scripts (`~` works, patterns do not). Only the script Python was started with counts, never its arguments, piped data or log messages: `python job.py < data.csv` still notifies.

An ignored script logs to the console as usual. A scheduled job that pipes its code into Python looks exactly like a one-off, so give it a file of its own if you want to hear from it.

## Use Cases

**Long-running scripts:**
```python
from logprise import logger

for item in large_dataset:
    try:
        process(item)
    except Exception as e:
        logger.error(f"Failed processing {item}: {e}")
        # Notification sent, script continues
```

**Scheduled jobs:**
```python
from logprise import logger, appriser

appriser.notification_level = "INFO"  # Get notified of completion too


def daily_backup():
    logger.info("Backup started")
    # ... backup logic ...
    logger.info("Backup completed")
```

**Monitoring critical sections:**
```python
from logprise import logger

if disk_usage > 90:
    logger.critical(f"Disk usage at {disk_usage}%")
    # Immediate notification on program exit
```

**Works with third-party libraries:**
```python
from logprise import logger
import requests
import logging

# Third-party libraries using standard logging are automatically captured
response = requests.get("https://api.example.com")
# If requests logs an error, you'll be notified

# Your existing logging code works too
logging.error("Custom error from standard logging")
logger.error("Error from loguru")
# Both trigger notifications
```

## How It Works

1. **Automatic interception:** Logprise intercepts both loguru and standard library `logging`, redirecting all logs through a unified interface. Logprise never changes the root logger's level. Set it before the import, or afterwards with `logging.getLogger().setLevel(...)`; a plain `logging.basicConfig(level=...)` after the import is a no-op because the root logger already has a handler. Console handlers are replaced by loguru's own output; file and other handlers are left in place and keep receiving records
2. **Smart batching:** The first error waits a minute for others to join it. After that, messages accumulate until flush interval or program exit
3. **Exception capture:** Uncaught exceptions are logged and trigger immediate notification, also when Typer or rich shows them. A notification has the traceback without the values of your variables, since those may be passwords; the console does show them
4. **Multiple services:** Send to multiple notification services simultaneously. An alert is done once one of them has taken it. If none has, it is sent again at the next flush
5. **Worker processes:** Every process that you start with `multiprocessing` sends its own errors, and the exception that ends it. A `Pool` passes the exceptions of its tasks on to your program instead, and stops its workers as soon as you leave it. Those that are done first send the errors they still have, but a task that is running then is cut off, and so is every worker on Windows. Call `close()` and `join()` on the pool to wait for them

This means third-party libraries using standard `logging` will also trigger notifications when they log errors.

## Advanced Features

**Prevent handler removal:**
```python
from logprise import logger

logger.remove()  # Logprise handler persists automatically
```

**Custom notification format:**
```python
from logprise import appriser
from apprise import NotifyType, NotifyFormat

appriser.send_notification(
    title="Production Alert",
    notify_type=NotifyType.FAILURE,
    body_format=NotifyFormat.MARKDOWN,
)
```

## Testing with `caplog`

Loguru logs don't normally show up in pytest's built-in `caplog` fixture, because loguru bypasses the standard `logging` machinery that `caplog` hooks into. Logprise ships a pytest plugin that bridges this gap automatically - it's enabled the moment logprise is installed, with no configuration or `conftest.py` changes required.

Just use `caplog` as you always would:

```python
import logging
from logprise import logger


def test_payment_failure_is_logged(caplog):
    with caplog.at_level(logging.ERROR):
        logger.error("Payment processing failed")

    assert "Payment processing failed" in caplog.text
    assert caplog.records[0].levelno == logging.ERROR
```

This works for logs from `logprise.logger`, from the standard `logging` module, and from third-party libraries - anything logprise intercepts. The `caplog.at_level()` context manager and level filtering behave exactly as they do with standard logging. When pytest runs tests that are written with `unittest`, their `assertLogs()` sees all of it as well, unless you give it the name of a logger: Loguru messages don't belong to one.

While pytest runs, the services in your config files are set aside, so your tests don't alert them. That includes worker processes that a test starts with `multiprocessing`. Services that are added in code do work: by a test, by a `conftest.py`, or by your program when they import it. A separate program that a test starts, for example with `subprocess`, uses the config files as usual.

## Contributing

```bash
git clone https://github.com/svaningelgem/logprise.git
cd logprise
uv sync
uv run pytest
```

Contributions welcome via pull requests.

## License

MIT License - see LICENSE file for details.
