"""Process logging setup, in one place: each entry point calls `configure` once at start.

- `QUIET` holds third-party loggers that would log what must stay out of the logs: httpx logs
  every request's URL at INFO, and a webhook URL can carry a token (ADR 0018); httpcore logs
  hosts and ports at DEBUG. They are held at WARNING.
"""

import logging
from collections.abc import Mapping
from typing import Final

FORMAT: Final = "%(asctime)s %(levelname)s %(name)s %(message)s"

QUIET: Final[Mapping[str, int]] = {"httpx": logging.WARNING, "httpcore": logging.WARNING}


def quiet_third_party() -> None:
    """Hold the `QUIET` loggers at their level, whatever the root logger's level."""
    for name, level in QUIET.items():
        logging.getLogger(name).setLevel(level)


def configure(level: int = logging.INFO) -> None:
    """The root handler and level (a no-op if the root logger has handlers), then `QUIET`."""
    logging.basicConfig(level=level, format=FORMAT)
    quiet_third_party()
