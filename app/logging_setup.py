import logging
import os
import sys
from copy import copy
from logging.handlers import RotatingFileHandler

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DATE_FORMAT = "%H:%M:%S"
APP_HANDLER_ATTR = "_clipboard_history_handler"


def _has_console_stream():
    return sys.stderr is not None and not getattr(sys.stderr, "closed", False)


def _is_app_handler(handler):
    return getattr(handler, APP_HANDLER_ATTR, False)


def _remove_app_handlers(logger):
    for handler in list(logger.handlers):
        if not _is_app_handler(handler):
            continue
        logger.removeHandler(handler)
        try:
            handler.close()
        except (OSError, ValueError):
            logger.debug("Could not close the previous logging handler")


def _mark_app_handler(handler):
    setattr(handler, APP_HANDLER_ATTR, True)
    return handler


class _AppFormatter(logging.Formatter):
    def format(self, record):
        # Other handlers can cache an unredacted traceback on the same record.
        if record.exc_info or record.exc_text:
            record = copy(record)
            record.exc_text = None
        return super().format(record)

    def formatException(self, exc_info):
        kind, error, trace = exc_info
        if kind is None:
            return "No active exception"
        while trace and trace.tb_next:
            trace = trace.tb_next
        location = f" in {trace.tb_frame.f_code.co_name}:{trace.tb_lineno}" if trace else ""
        code = getattr(error, "winerror", None) or getattr(error, "sqlite_errorcode", None)
        suffix = f" (code {code})" if isinstance(code, int) else ""
        return f"{kind.__name__}{location}{suffix}"


def _add_handler(logger, handler, level, formatter):
    handler.setLevel(level)
    handler.setFormatter(formatter)
    logger.addHandler(_mark_app_handler(handler))


def configure_logging(
    log_path,
    level=logging.INFO,
    console=None,
    max_bytes=1_000_000,
    backup_count=3,
    logger=None,
):
    logger = logger or logging.getLogger()
    logger.setLevel(level)
    _remove_app_handlers(logger)

    formatter = _AppFormatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    added_handler = False
    file_error = None

    try:
        log_dir = os.path.dirname(os.path.abspath(log_path))
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        _add_handler(logger, file_handler, level, formatter)
        added_handler = True
    except OSError as exc:
        file_error = exc

    wants_console = _has_console_stream() if console is None else console
    if wants_console:
        _add_handler(logger, logging.StreamHandler(), level, formatter)
        added_handler = True

    if not added_handler:
        _add_handler(logger, logging.NullHandler(), level, formatter)
    elif file_error is not None:
        logger.warning("Failed to configure file logging", exc_info=file_error)

    return logger
