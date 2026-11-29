"""Use the bot's loguru logger when it's installed, plain logging otherwise."""

from __future__ import annotations

import logging
from typing import Any


def _make() -> Any:
    try:
        from loguru import logger as lg

        return lg
    except ImportError:  # pragma: no cover
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        return logging.getLogger("watcher")


logger: Any = _make()
