"""Structured JSON logs for long-running processes (the worker, the API, `corelata delete`).

The module lives in bonham-keel (CRL-3): change it there, not here. This file keeps the old
import path and Corelata's field list.
"""

import logging
from typing import TextIO

from bonham_keel import logs as _shared
from bonham_keel.logs import JsonFormatter, JsonHandler, remove_json_logging

from corelata.product import PRODUCT

# The extra= fields a line carries, in this order (discovery_id: the worker's sweep).
FIELDS = ("run_id", "discovery_id", "stage", "state", "duration_ms")

__all__ = [
    "FIELDS",
    "JsonFormatter",
    "JsonHandler",
    "configure_json_logging",
    "remove_json_logging",
]


def configure_json_logging(level: int = logging.INFO, stream: TextIO | None = None) -> JsonHandler:
    """Attach one JSON handler to the corelata and procrastinate loggers (the root logger is
    left alone). Idempotent: an earlier JSON handler is replaced. Returns the handler so the
    caller can detach it with remove_json_logging when it stops."""
    return _shared.configure_json_logging(PRODUCT, level, stream, fields=FIELDS)
