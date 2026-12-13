"""Уведомления о «красивых» никах: файл + Windows-toast.

Локальный канал: без внешних сервисов и токенов.
  results/beautiful.txt — накопительный журнал находок (ник, балл, теги, статус)
  Windows toast         — всплывающее уведомление в трее (через PowerShell,
                          необязательное: если не сработает — просто пропускаем)
"""

from __future__ import annotations

import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .checker import Result, Status

# Не чаще одного тоста в N секунд, чтобы не заваливать экран при потоке находок.
TOAST_COOLDOWN = 2.0

STATUS_TEXT = {
    Status.FREE: "свободен",
    Status.MARKET: "на площадке Fragment",
    Status.TAKEN: "занят в Telegram",
    Status.ONCHAIN: "принадлежит в блокчейне",
    Status.RESERVED: "некорректное имя (занят Telegram)",
    Status.INVALID: "невалидный",
    Status.ERROR: "ошибка проверки",
}


def _ps_escape(text: str) -> str:
    return text.replace("'", "''").replace("\r", " ").replace("\n", " ")


TOAST_SCRIPT = """
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::Information
$icon.BalloonTipTitle = '{title}'
$icon.BalloonTipText = '{body}'
$icon.Visible = $true
$icon.ShowBalloonTip(6000)
Start-Sleep -Seconds 3
$icon.Dispose()
"""


@dataclass
class Notifier:
    results_dir: Path
    min_score: int = 50
    enabled: bool = True
    toast: bool = True
    _last_toast: float = 0.0

    def __post_init__(self) -> None:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.results_dir / "beautiful.txt"
        self._handle = self.path.open("a", encoding="utf-8")
        self._sent: set[str] = set()

    # --------------------------- API --------------------------- #
    def should_notify(self, result: Result) -> bool:
        if not self.enabled or result.score is None:
            return False
        return result.score >= self.min_score

    def notify(self, result: Result) -> bool:
        """Записывает находку в журнал и (по возможности) показывает тост."""
        if not self.should_notify(result):
            return False

        tags = ", ".join(result.tags) if result.tags else "—"
        status = STATUS_TEXT.get(result.status, result.status.value)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        line = (
            f"@{result.username} | балл {result.score} | {tags} | {status} | {now}"
        )

        if result.username not in self._sent:
            self._handle.write(line + "\n")
            self._handle.flush()
            self._sent.add(result.username)

        if self.toast and result.status is Status.FREE:
            self._maybe_toast(result, tags, status)
        return True

    def close(self) -> None:
        try:
            self._handle.close()
        except Exception:
            pass

    # --------------------------- toast --------------------------- #
    def _maybe_toast(self, result: Result, tags: str, status: str) -> None:
        if sys.platform != "win32":
            return
        now = time.monotonic()
        if now - self._last_toast < TOAST_COOLDOWN:
            return
        self._last_toast = now

        title = f"@{result.username} — {result.score} баллов"
        body = f"{status}\n{tags}"
        script = TOAST_SCRIPT.format(
            title=_ps_escape(title), body=_ps_escape(body)
        )
        try:
            subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    script,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            # Тост — необязательный канал: находка уже записана в файл.
            pass
