"""Logging setup: rotating file plus console (P-30: ``logs/resmon.log``, 5 x 2 MiB).

The console handler writes to **stderr** so that ``resmon probe --json`` keeps stdout parseable
and log lines never interleave with the metric table. Setup is idempotent: calling it again
replaces the handlers this module added rather than duplicating them (RC-10's "once per
transition" guarantee would otherwise degrade into "once per handler").
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
MAX_BYTES = 2 * 1024 * 1024  # P-30
BACKUP_COUNT = 5  # P-30: 5 files x 2 MiB
_HANDLER_TAG = "_resmon_handler"


def setup_logging(level: str = "INFO", path: str | Path = "logs/resmon.log") -> logging.Logger:
    """Configure the ``resmon`` logger and return it.

    The file handler honours the configured level; the console handler stays at INFO so
    warnings reach the operator even when the file is set to ERROR.
    """
    logger = logging.getLogger("resmon")
    logger.setLevel(logging.DEBUG)

    for handler in list(logger.handlers):
        if getattr(handler, _HANDLER_TAG, False):
            logger.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(LOG_FORMAT)

    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        file_path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    file_handler.setFormatter(formatter)
    setattr(file_handler, _HANDLER_TAG, True)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    setattr(console_handler, _HANDLER_TAG, True)
    logger.addHandler(console_handler)

    # Propagation stays on so pytest's caplog can observe records (T-ROB-style log assertions).
    return logger
