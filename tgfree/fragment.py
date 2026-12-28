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
from urllib.parse import urljoin, urlparse

import httpx

from .logger import get_logger
from .net import AdaptiveLimiter, ClientPool, TRANSIENT_ERRORS
from .pacer import AdaptivePacer

log = get_logger("fragment")

FRAGMENT_BASE = "https://fragment.com/username/"
FRAGMENT_QUERY_BASE = "https://fragment.com/?query="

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
    r'data-username="@([^"]+)"|href="/username/([^"/]+)"|tm-value">@([^<]+)<'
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


def _is_home_redirect(base_url: str, location: str) -> tuple[bool, str]:
    target = urljoin(base_url, location or "")
    parsed = urlparse(target)
    is_home = parsed.path in ("", "/") and "query=" not in parsed.query
    return is_home, target


class FragmentChecker:
    """Отдельный клиент с адаптивным AIMD-пейсером на каждый прокси/IP."""

    def __init__(
        self,
        client: httpx.AsyncClient | ClientPool,
        limiter: AdaptiveLimiter,
        retries: int = 2,
        delay: float = 0.0,
        available_is_free: bool = False,
        on_slow_change: Callable[[bool], None] | None = None,
        status_cb: Callable[[str | None], None] | None = None,
        pacer: AdaptivePacer | None = None,
        proxy_cb: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.limiter = limiter
        self.retries = retries
        self.delay = delay
        self.available_is_free = available_is_free
        self.on_slow_change = on_slow_change
        self.status_cb = status_cb
        self.proxy_cb = proxy_cb
        self._base_limit = limiter.limit
        self._in_flight: dict[str, int] = {}
        self.max_in_flight_per_proxy = max(4, limiter.limit // max(1, self._pool_size()))
        default_rps = max(0.5, min(6.0, 1.0 / delay)) if delay > 0 else 3.0
        if pacer is not None:
            self.pacer = pacer
            if self.pacer.status_cb is None and status_cb is not None:
                self.pacer.status_cb = status_cb
            if self.pacer.on_slow_change is None and on_slow_change is not None:
                self.pacer.on_slow_change = on_slow_change
        else:
            self.pacer = AdaptivePacer(
                default_rps=default_rps,
                status_cb=status_cb,
                on_slow_change=on_slow_change,
            )

    def _all_labels(self) -> list[str]:
        if isinstance(self.client, ClientPool):
            return self.client.labels()
        return ["client"]

    @property
    def slow_mode(self) -> bool:
        return self.pacer.is_all_cooling_down(self._all_labels())

    def _pick_client(self) -> tuple[str, httpx.AsyncClient]:
        if isinstance(self.client, ClientPool):
            return self.client.pick_ready(self.pacer.is_ready, self.pacer.earliest_ready_at)
        return "client", self.client

    def _pool_size(self) -> int:
        return len(self.client) if isinstance(self.client, ClientPool) else 1

    def _has_other_ready(self, exclude_label: str) -> bool:
        if not isinstance(self.client, ClientPool) or len(self.client) <= 1:
            return False
        now = time.monotonic()
        return any(lbl != exclude_label and self.pacer.is_ready(lbl, now) for lbl in self.client.labels())

    async def _fetch(self, http_client: httpx.AsyncClient, url: str) -> tuple[httpx.Response | None, str | None, int | None]:
        """Один GET к Fragment /?query=<ник> без лишнего 302-редиректа и без скачивания главной 811 КБ."""
        resp = await http_client.get(url, follow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location", "")
            is_home, target = _is_home_redirect(url, location)
            if is_home:
                return None, "RATE_LIMITED (302 -> /)", resp.status_code
            resp = await http_client.get(target, follow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                location2 = resp.headers.get("location", "")
                is_home2, _ = _is_home_redirect(target, location2)
                if is_home2:
                    return None, "RATE_LIMITED (302 -> /)", resp.status_code
                return resp, f"HTTP {resp.status_code}", resp.status_code
        return resp, None, None

    def _client_for_label(self, label: str) -> httpx.AsyncClient:
        if isinstance(self.client, ClientPool):
            for lbl, (_, cli) in zip(self.client.labels(), self.client.entries):
                if lbl == label:
                    return cli
            return self.client.entries[0][1]
        return self.client

    async def check(
        self,
        username: str,
        stop_event: asyncio.Event | None = None,
    ) -> FragmentResult:
        url = f"{FRAGMENT_QUERY_BASE}{username}"
        all_labels = self._all_labels()
        tried_bad: set[str] = set()
        for attempt in range(1, self.retries + 1):
            if stop_event is not None and stop_event.is_set():
                return FragmentResult(username, error="остановлено")

            proxy_label, started_at = await self.pacer.acquire_best(
                all_labels,
                exclude=tried_bad if tried_bad else None,
                in_flight=self._in_flight if len(all_labels) > 1 else None,
                max_in_flight=self.max_in_flight_per_proxy if len(all_labels) > 1 else None,
                stop_event=stop_event,
                all_labels=all_labels,
            )
            if proxy_label is None:
                return FragmentResult(username, error="остановлено")

            http_client = self._client_for_label(proxy_label)
            self._in_flight[proxy_label] = self._in_flight.get(proxy_label, 0) + 1
            await self.limiter.acquire()
            try:
                resp, early_err, early_code = await self._fetch(http_client, url)
                dt = int((time.monotonic() - started_at) * 1000)
                if early_err is not None:
                    res = FragmentResult(username, error=early_err, http_status=early_code)
                    log.warning(
                        "@%s fragment soft-ban/redirect %r HTTP=%s via %s (%dms), attempt %d/%d",
                        username, early_err, early_code, proxy_label, dt, attempt, self.retries,
                    )
                    self.pacer.record_error(
                        proxy_label, early_err, started_at, is_rate_limit=True, all_labels=all_labels
                    )
                    tried_bad.add(proxy_label)
                    if attempt < self.retries and self._has_other_ready(proxy_label):
                        continue
                    return res

                assert resp is not None
                res = self._interpret(username, resp)
                if res.error is not None:
                    log.warning(
                        "@%s fragment error=%r HTTP=%s via %s (%dms), attempt %d/%d",
                        username, res.error, res.http_status, proxy_label, dt, attempt, self.retries,
                    )
                    if res.error == "не удалось разобрать Fragment":
                        snippet = re.sub(r"\s+", " ", resp.text[:220]).strip()
                        log.debug("@%s fragment unparsed body snippet: %r", username, snippet)
                    is_rl = res.error in ("RATE_LIMITED", "RATE_LIMITED (302 -> /)", "не удалось разобрать Fragment") or (
                        res.http_status is not None and res.http_status >= 500
                    )
                    self.pacer.record_error(
                        proxy_label, res.error, started_at, is_rate_limit=is_rl, all_labels=all_labels
                    )
                    tried_bad.add(proxy_label)
                    if attempt < self.retries and self._has_other_ready(proxy_label):
                        continue
                else:
                    self.pacer.record_success(proxy_label, started_at, all_labels=all_labels)
                    if self.proxy_cb is not None:
                        self.proxy_cb(proxy_label)
                return res
            except TRANSIENT_ERRORS as exc:
                dt = int((time.monotonic() - started_at) * 1000)
                log.warning(
                    "@%s fragment %s via %s (%dms), attempt %d/%d: %s",
                    username, exc.__class__.__name__, proxy_label, dt, attempt, self.retries, exc,
                )
                tried_bad.add(proxy_label)
                if attempt == self.retries:
                    self.pacer.record_error(
                        proxy_label,
                        exc.__class__.__name__,
                        started_at,
                        is_rate_limit=False,
                        all_labels=all_labels,
                    )
                    return FragmentResult(username, error=exc.__class__.__name__)
                if self._pool_size() == 1:
                    await asyncio.sleep(min(2 ** attempt, 8) * (0.5 + random.random()))
            finally:
                cur_inf = self._in_flight.get(proxy_label, 1) - 1
                if cur_inf <= 0:
                    self._in_flight.pop(proxy_label, None)
                else:
                    self._in_flight[proxy_label] = cur_inf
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

        # Страховка: если клиент всё же последовал за редиректом на главную страницу.
        try:
            resp_url = getattr(resp, "url", None)
        except RuntimeError:
            resp_url = None
        if resp_url is not None:
            parsed_url = urlparse(str(resp_url))
            if parsed_url.path in ("", "/") and "query=" not in parsed_url.query:
                return FragmentResult(username, error="RATE_LIMITED (302 -> /)", http_status=302)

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
            row_name = (found.group(1) or found.group(2) or found.group(3) or "").lower()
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
