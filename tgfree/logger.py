"""Скрытое файловое логирование (results/tgfree.log) с ротацией для диагностики сбоев."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s.%(msecs)03d | %(levelname)-7s | %(name)s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"
_CONFIGURED_PATH: Path | None = None

_base_logger = logging.getLogger("tgfree")
_base_logger.propagate = False
_base_logger.addHandler(logging.NullHandler())


def setup_logger(log_path: Path) -> logging.Logger:
    """Настраивает тихий ротируемый логгер в файл (без вывода в терминал)."""
    global _CONFIGURED_PATH
    root_logger = logging.getLogger("tgfree")
    root_logger.setLevel(logging.DEBUG)
    root_logger.propagate = False

    resolved = log_path.resolve()
    if _CONFIGURED_PATH == resolved and root_logger.handlers:
        return root_logger

    resolved.parent.mkdir(parents=True, exist_ok=True)
    for old in list(root_logger.handlers):
        root_logger.removeHandler(old)
        try:
            old.close()
        except Exception:
            pass

    handler = RotatingFileHandler(
        resolved,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))
    root_logger.addHandler(handler)

    # Перехватываем предупреждения/ошибки самого Telethon в тот же файл.
    tg_lib_logger = logging.getLogger("telethon")
    tg_lib_logger.setLevel(logging.WARNING)
    tg_lib_logger.propagate = False
    for old in list(tg_lib_logger.handlers):
        tg_lib_logger.removeHandler(old)
    tg_lib_logger.addHandler(handler)

    _CONFIGURED_PATH = resolved
    return root_logger


def get_logger(name: str) -> logging.Logger:
    """Возвращает дочерний логгер модуля."""
    return logging.getLogger(f"tgfree.{name}")
