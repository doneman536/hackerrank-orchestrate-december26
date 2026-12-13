"""Standalone personal bug-tracking logger (completely independent from EvidenceLogger)."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
from typing import Iterator

_ROOT_PATH = Path(__file__).resolve().parents[1]
_DEFAULT_LOG_DIR = _ROOT_PATH / "code" / "logs"
_ROOT_LOGGER_NAME = "orchestrate.debug"

_CASE_ID_VAR: ContextVar[str] = ContextVar("orchestrate_debug_case_id", default="-")

_KEY_PATTERN = re.compile(
    r"(AIza[0-9A-Za-z\-_]{10,}|(?:api[_-]?key|token|secret)\s*[=:]\s*['\"]?[^\s'\";,]+)",
    flags=re.IGNORECASE,
)


class _ContextAndRedactionFilter(logging.Filter):
    """Attach active case_id from ContextVar and scrub secret API keys from personal debug logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.case_id = _CASE_ID_VAR.get()
        msg = record.getMessage()

        # Scrub exact known env secrets if set in process environment.
        for env_key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ORCHESTRATE_API_KEY"):
            secret = os.environ.get(env_key, "").strip()
            if secret and len(secret) >= 6 and secret in msg:
                msg = msg.replace(secret, "[REDACTED]")

        msg = _KEY_PATTERN.sub("[REDACTED_SECRET]", msg)
        record.msg = msg
        record.args = ()
        return True


def configure_debug_logger(
    *,
    log_dir: Path | None = None,
    log_filename: str = "debug.log",
    level: int = logging.DEBUG,
    console_level: int | None = logging.WARNING,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
    force: bool = False,
) -> logging.Logger:
    """Initialize standalone rotating file debug logger under code/logs/debug.log."""
    logger = logging.getLogger(_ROOT_LOGGER_NAME)
    if logger.handlers and not force:
        return logger

    if force:
        reset_debug_logger()

    target_dir = Path(log_dir) if log_dir is not None else _DEFAULT_LOG_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    log_file = target_dir / log_filename

    logger.setLevel(level)
    logger.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03d | %(levelname)-8s | %(case_id)s | %(name)s:%(funcName)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    filt = _ContextAndRedactionFilter()

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(filt)
    logger.addHandler(file_handler)

    if console_level is not None:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(console_level)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(filt)
        logger.addHandler(stream_handler)

    return logger


def get_debug_logger(component: str | None = None) -> logging.Logger:
    """Return standalone personal debug logger (auto-configures file handler if unset)."""
    root_logger = configure_debug_logger()
    if not component:
        return root_logger
    return logging.getLogger(f"{_ROOT_LOGGER_NAME}.{component}")


def reset_debug_logger() -> None:
    """Flush, close, and detach handlers on the standalone debug logger (useful for tests)."""
    logger = logging.getLogger(_ROOT_LOGGER_NAME)
    for handler in list(logger.handlers):
        try:
            handler.flush()
            handler.close()
        finally:
            logger.removeHandler(handler)


@contextmanager
def debug_case_context(case_id: str | None) -> Iterator[None]:
    """Bind case_id in ContextVar for all personal debug log lines inside this block."""
    token = _CASE_ID_VAR.set(case_id.strip() if isinstance(case_id, str) and case_id.strip() else "-")
    try:
        yield
    finally:
        _CASE_ID_VAR.reset(token)
