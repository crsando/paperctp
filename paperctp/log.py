"""Logging configuration with automatic systemd/journald priority formatting."""

import logging
import os
import sys
import time

LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warn": logging.WARNING,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "off": logging.CRITICAL + 10,
}

JOURNAL_PREFIXES = {
    logging.DEBUG: "<7>",
    logging.INFO: "<6>",
    logging.WARNING: "<4>",
    logging.ERROR: "<3>",
    logging.CRITICAL: "<2>",
}

TEXT_LABELS = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO ",
    logging.WARNING: "WARN ",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRIT ",
}


def stderr_is_journal(stream=None, env=None):
    """Return True when stream matches systemd's JOURNAL_STREAM device/inode."""
    stream = sys.stderr if stream is None else stream
    env = os.environ if env is None else env
    spec = env.get("JOURNAL_STREAM", "")
    parts = spec.split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return False
    try:
        st = os.fstat(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return False
    return (st.st_dev, st.st_ino) == (int(parts[0]), int(parts[1]))


class PaperFormatter(logging.Formatter):
    """Format log lines for journald (<priority> prefix) or terminal text."""

    def __init__(self, journal=False):
        super().__init__()
        self.journal = journal

    def format(self, record):
        message = record.getMessage()
        if record.exc_info:
            if not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            message = f"{message}\n{record.exc_text}" if message else record.exc_text
        if self.journal:
            prefix = JOURNAL_PREFIXES.get(record.levelno, "<6>")
            return "\n".join(f"{prefix}{line}" for line in message.splitlines() or [""])
        ts = time.localtime(record.created)
        stamp = f"{time.strftime('%Y-%m-%d %H:%M:%S', ts)}.{int(record.msecs):03d}"
        label = TEXT_LABELS.get(record.levelno, f"{record.levelname:<5}")
        return f"{stamp} {label} {message}"


def configure_logging(level=None, fmt=None, *, stream=None):
    """Configure the 'paperctp' logger from CLI flags or environment variables."""
    level_name = (level or os.environ.get("PAPERCTP_LOG_LEVEL") or "info").strip().lower()
    if level_name not in LEVELS:
        raise ValueError(f"Invalid log level: {level_name!r} (expected debug, info, warn, error, off)")

    fmt_name = (fmt or os.environ.get("PAPERCTP_LOG_FORMAT") or "auto").strip().lower()
    if fmt_name not in ("auto", "text", "journal"):
        raise ValueError(f"Invalid log format: {fmt_name!r} (expected auto, text, journal)")

    target = sys.stderr if stream is None else stream
    use_journal = stderr_is_journal(target) if fmt_name == "auto" else (fmt_name == "journal")

    logger = logging.getLogger("paperctp")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(LEVELS[level_name])

    handler = logging.StreamHandler(target)
    handler.setFormatter(PaperFormatter(journal=use_journal))
    logger.addHandler(handler)
    return logger
