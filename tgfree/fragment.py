"""Проверка блокчейна Fragment (TON) — отсев ников с площадки и из блокчейна.

Зачем это нужно рядом с проверкой t.me:
  @news свободен в Telegram (t.me отдаёт страницу "Contact @news"),
  но на Fragment он «Sold» — принадлежит конкретному владельцу в блокчейне.

Как устроены страницы Fragment (проверено на живом сайте):
  ник в блокчейне / на площадке -> 200 со страницей аукциона, в <main> есть
      "tm-section-header-status" (Taken / Sold / On auction / Available / For sale)
  ник никому не принадлежит     -> 302 на /?query=<ник>, в таблице поиска
      строка с классом js-auction-unavail и статусом "Unavailable"

Категории (важно: "Available" на Fragment — это ЛОТ НА ПЛОЩАДКЕ с минимальной
ставкой, а не «полностью свободен»):
  free   — ником никто не владеет, брать можно бесплатно
           (Unavailable / Not for sale / Coming soon)
  market — выставлен на площадке: Available / For sale / On auction
  owned  — уже продан или занят: Sold / Taken

Если понадобится считать "Available" свободным — есть флаг
available_is_free (config: fragment_available_is_free).
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from dataclasses import dataclass
from typing import Callable

import httpx

from .net import AdaptiveLimiter

FRAGMENT_BASE = "https://fragment.com/username/"

CATEGORY_FREE = "free"
CATEGORY_MARKET = "market"
CATEGORY_OWNED = "owned"

FREE_STATUSES = frozenset({"unavailable", "not for sale", "coming soon"})
MARKET_STATUSES = frozenset({"available", "for sale", "on auction", "auction"})
# BANNED — ник заблокирован площадкой, получить его нельзя.
OWNED_STATUSES = frozenset({"sold", "taken", "banned"})

_RE_MAIN = re.compile(r"<main\b[\s\S]*?</main>")
_RE_HDR_STATUS = re.compile(r'tm-section-header-status tm-status-([a-z]+)">([^<]*)<')
# Строка таблицы поиска. Разметка Fragment менялась: у занятых ников атрибут
# data-username есть, у доступных — вместо него ссылка <a href="/username/<ник>">.
_RE_ROW = re.compile(r"<tr\b[^>]*>([\s\S]*?)</tr>")
_RE_ROW_USERNAME = re.compile(
    r'data-username="@([^"]+)"|href="/username/([^"/]+)"'
)
_RE_ROW_STATUS = re.compile(r'tm-status-([a-z]+)">([^<]*)<')


def categorize(status: str | None, available_is_free: bool = False) -> str:
    """Переводит текстовый статус Fragment в категорию free / market / owned."""
    if not status:
        return CATEGORY_FREE
    normalized = status.strip().lower()
    if available_is_free and normalized == "available":
        return CATEGORY_FREE
    if normalized in FREE_STATUSES:
        return CATEGORY_FREE
    if normalized in MARKET_STATUSES:
        return CATEGORY_MARKET
    if normalized in OWNED_STATUSES:
        return CATEGORY_OWNED
    # Неизвестный статус: безопаснее считать, что ник не свободен.
    return CATEGORY_MARKET


@dataclass(slots=True)
class FragmentResult:
    username: str
    category: str = CATEGORY_FREE
    status: str | None = None
    error: str | None = None
    http_status: int | None = None

    @property
    def on_chain(self) -> bool:
        """Совместимость со старой логикой: любой не-free статус = не свободен."""
        return self.category != CATEGORY_FREE


class FragmentChecker:
    """Отдельный клиент: fragment.com медленнее t.me и строже к нагрузке."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        limiter: AdaptiveLimiter,
        retries: int = 2,
        delay: float = 0.0,
        available_is_free: bool = False,
        on_slow_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.client = client
        self.limiter = limiter
        self.retries = retries
        self.delay = delay
        self.available_is_free = available_is_free
        self.on_slow_change = on_slow_change
        self._base_limit = limiter.limit
        self.slow_mode = False
        self._slow_lock = asyncio.Lock()
        self._last_slow_call = 0.0

    def _set_slow_mode(self, enabled: bool) -> None:
        if self.slow_mode == enabled:
            return
        self.slow_mode = enabled
        self.limiter.limit = 1 if enabled else self._base_limit
        if enabled:
            self._last_slow_call = time.monotonic()
        if self.on_slow_change is not None:
            self.on_slow_change(enabled)

    async def _wait_slow_slot(self, stop_event: asyncio.Event | None) -> bool:
        async with self._slow_lock:
            now = time.monotonic()
            remaining = (self._last_slow_call + 1.0) - now
            while remaining > 0:
                if stop_event is not None and stop_event.is_set():
                    return False
                await asyncio.sleep(min(0.2, remaining))
                remaining = (self._last_slow_call + 1.0) - time.monotonic()
            if stop_event is not None and stop_event.is_set():
                return False
            self._last_slow_call = time.monotonic()
            return True

    async def check(
        self,
        username: str,
        stop_event: asyncio.Event | None = None,
    ) -> FragmentResult:
        url = f"{FRAGMENT_BASE}{username}"
        for attempt in range(1, self.retries + 1):
            if stop_event is not None and stop_event.is_set():
                return FragmentResult(username, error="остановлено")
            if self.slow_mode:
                if not await self._wait_slow_slot(stop_event):
                    return FragmentResult(username, error="остановлено")

            await self.limiter.acquire()
            try:
                if self.delay and not self.slow_mode:
                    await asyncio.sleep(random.uniform(self.delay * 0.5, self.delay * 1.5))
                resp = await self.client.get(url)
                res = self._interpret(username, resp)
                if res.error is not None:
                    self._set_slow_mode(True)
                    await self.limiter.penalize(1.0)
                else:
                    self._set_slow_mode(False)
                    await self.limiter.reward()
                return res
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == self.retries:
                    self._set_slow_mode(True)
                    await self.limiter.penalize(1.0)
                    return FragmentResult(username, error=exc.__class__.__name__)
                await asyncio.sleep(min(2 ** attempt, 8) * (0.5 + random.random()))
            finally:
                await self.limiter.release()
        return FragmentResult(username, error="retries exhausted")

    def _interpret(self, username: str, resp: httpx.Response) -> FragmentResult:
        code = resp.status_code
        if code == 429:
            return FragmentResult(username, error="RATE_LIMITED", http_status=code)
        if code >= 500:
            return FragmentResult(username, error=f"HTTP {code}", http_status=code)
        if code != 200:
            return FragmentResult(username, error=f"HTTP {code}", http_status=code)

        html = resp.text
        main = _RE_MAIN.search(html)
        scope = main.group(0) if main else html

        # 1) Страница аукциона: статус в заголовке относится к самому нику.
        header = _RE_HDR_STATUS.search(scope)
        if header:
            status = header.group(2).strip()
            return FragmentResult(
                username,
                category=categorize(status, self.available_is_free),
                status=status,
                http_status=code,
            )

        # 2) Страница поиска: берём строку с ИМЕННО нашим ником — в таблице
        #    бывают и чужие ники со своими статусами.
        wanted = username.lower()
        for match in _RE_ROW.finditer(scope):
            row_html = match.group(0)
            found = _RE_ROW_USERNAME.search(row_html)
            if not found:
                continue
            row_name = (found.group(1) or found.group(2) or "").lower()
            if row_name != wanted:
                continue
            row_status = _RE_ROW_STATUS.search(row_html)
            status = row_status.group(2).strip() if row_status else "Unavailable"
            return FragmentResult(
                username,
                category=categorize(status, self.available_is_free),
                status=status,
                http_status=code,
            )

        # 3) Ничего не нашли — разметка неожиданная. Не считаем ник свободным.
        return FragmentResult(username, status=None, error="не удалось разобрать Fragment")
