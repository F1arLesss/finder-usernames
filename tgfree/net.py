"""Сетевой слой: HTTP-клиент, прокси, preflight, адаптивная конкурентность, 429."""

from __future__ import annotations

import asyncio
import random
import time

import httpx

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1",
]


class ProxyError(RuntimeError):
    """Прокси или t.me недоступны — проверять бессмысленно."""


def make_client(
    proxy: str | None,
    timeout: float,
    follow_redirects: bool = False,
) -> httpx.AsyncClient:
    """Создаёт переиспользуемый async-клиент с пулом keep-alive соединений."""
    limits = httpx.Limits(max_connections=256, max_keepalive_connections=128)
    return httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(timeout),
        limits=limits,
        follow_redirects=follow_redirects,
        headers={
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        },
    )


async def preflight(client: httpx.AsyncClient) -> None:
    """Проверяет, что маршрут до t.me жив.

    Без этого все запросы упадут, и парсер мог бы записать «свободен» на любой ник.
    Заведомо занятый @telegram должен вернуть 200 и <meta property="og:title">.
    """
    try:
        r = await client.get("https://t.me/telegram", timeout=20)
    except httpx.HTTPError as exc:
        raise ProxyError(
            f"Не удалось подключиться к t.me через прокси: {exc.__class__.__name__}: {exc}"
        ) from exc

    if r.status_code != 200:
        raise ProxyError(f"t.me ответил HTTP {r.status_code} при проверке прокси.")

    if "tgme_page_title" not in r.text and "og:title" not in r.text:
        raise ProxyError("t.me вернул неожиданную страницу — возможно, прокси отдаёт заглушку.")


class AdaptiveLimiter:
    """Семафор с адаптивным размером: режется на 429, плавно растёт на успехах."""

    def __init__(self, start: int, maximum: int | None = None) -> None:
        self.limit = max(1, start)
        self.maximum = max(self.limit, maximum if maximum is not None else self.limit)
        self._active = 0
        self._cond = asyncio.Condition()
        self._pause_until = 0.0
        self._ok_streak = 0

    async def acquire(self) -> None:
        while True:
            async with self._cond:
                remaining = self._pause_until - time.monotonic()
                if remaining > 0:
                    delay = remaining
                elif self._active < self.limit:
                    self._active += 1
                    return
                else:
                    await self._cond.wait()
                    continue
            await asyncio.sleep(delay)

    async def release(self) -> None:
        async with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify(1)

    async def penalize(self, seconds: float) -> None:
        """Получен 429: ужимаемся и ставим общую паузу."""
        async with self._cond:
            self.limit = max(1, self.limit // 2)
            self._ok_streak = 0
            self._pause_until = max(self._pause_until, time.monotonic() + seconds)
            self._cond.notify_all()

    async def reward(self) -> None:
        """Серия успехов: осторожно возвращаем прежнюю конкурентность."""
        async with self._cond:
            self._ok_streak += 1
            if self._ok_streak >= 25 and self.limit < self.maximum:
                self.limit += 1
                self._ok_streak = 0
                self._cond.notify_all()
