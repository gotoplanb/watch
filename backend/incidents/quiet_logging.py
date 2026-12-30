"""Watch follows its own telemetry quiet mode (ADR-088).

`QuietModeFilter` drops log records below the level in Watch's quiet-mode flag
(`QUIET_LOGGING_FLAG`, default `telemetry-quiet-mode-watch`, in AppConfig). When a case lifts Watch's
quiet mode the flag reads `debug` and Watch's debug logs flow; when it's restored they stop. The flag is
read at most every TTL seconds, and a read that logs (the HTTP client does) never recurses into itself.
"""
import logging
import os
import threading
import time

from django.conf import settings

LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warn": logging.WARNING, "warning": logging.WARNING,
          "error": logging.ERROR, "fatal": logging.CRITICAL, "critical": logging.CRITICAL}
TTL = 30


def level_of(value, default: int) -> int:
    return LEVELS.get(str(value or "").strip().lower(), default)


class QuietModeFilter(logging.Filter):
    def __init__(self, name=""):
        super().__init__(name)
        self._default = level_of(os.environ.get("LOG_LEVEL", "info"), logging.INFO)
        self._floor, self._read_at = self._default, 0.0
        self._busy = threading.local()

    def floor(self, now=None) -> int:
        now = time.monotonic() if now is None else now
        if now - self._read_at < TTL or getattr(self._busy, "on", False):
            return self._floor
        self._busy.on = True
        try:
            from . import flags
            self._floor = level_of(flags.value(settings.QUIET_LOGGING_FLAG, None), self._default)
        except Exception:
            self._floor = self._default
        finally:
            self._busy.on = False
            self._read_at = now
        return self._floor

    def filter(self, record) -> bool:
        return record.levelno >= self.floor()
