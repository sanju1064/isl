"""Logging for a machine that is expected to run for days without a babysitter.

Console output stays readable; the rotating file keeps enough history to explain
a fault that happened overnight without ever filling the disk.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_CONFIGURED = False


def setup_logging(log_dir: Path, level: int = logging.INFO) -> logging.Logger:
    global _CONFIGURED
    logger = logging.getLogger("slvs")
    if _CONFIGURED:
        return logger

    log_dir.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))

    fileh = RotatingFileHandler(
        log_dir / "slvs.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    fileh.setLevel(logging.DEBUG)
    fileh.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
    )

    logger.addHandler(console)
    logger.addHandler(fileh)
    _CONFIGURED = True
    return logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"slvs.{name}")
