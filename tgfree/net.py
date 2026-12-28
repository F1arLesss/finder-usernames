"""Сетевой слой: HTTP-клиент, пул прокси (round-robin), preflight, адаптивная конкурентность."""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import time
from urllib.parse import urlparse

import httpx

try:
    from socksio import SOCKSError as _SocksError
    TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (httpx.TimeoutException, httpx.TransportError, _SocksError)
except ImportError:
    TRANSIENT_ERRORS = (httpx.TimeoutException, httpx.TransportError)

from .logger import get_logger

log = get_logger("net")

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1",
]


class ProxyError(RuntimeError):
    """Прокси или t.me недоступны — проверять бессмысленно."""


def normalize_proxy_url(raw: str | None) -> str | None:
    """Приводит адрес прокси к URL (поддерживает direct, URL, ip:port и ip:port:user:pass)."""
    if raw is None:
        return None
    token = raw.strip()
    if token.lower() in ("", "none", "direct", "off"):
        return None
    if "://" in token:
        return token
    parts = token.split(":")
    if len(parts) == 4 and parts[1].isdigit() and "@" not in token:
        host, port, user, pwd = parts
        return f"http://{user}:{pwd}@{host}:{port}"
    return f"http://{token}"


def parse_proxy_list(raw: str | list[str] | tuple[str, ...] | None) -> list[str | None]:
    """Разбирает строку прокси (через запятую/перенос) в список в исходном порядке."""
    if raw is None:
        return [None]
    if isinstance(raw, (list, tuple)):
        tokens = [str(item) for item in raw]
    else:
        tokens = [part for part in re.split(r"[,;\r\n]+", str(raw)) if part.strip()]
    if not tokens:
        return [None]

    result: list[str | None] = []
    seen: set[str | None] = set()
    for token in tokens:
        normalized = normalize_proxy_url(token)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result or [None]


def mask_proxy_label(proxy_url: str | None) -> str:
    """Читаемое имя прокси без пароля (логин сохраняется для различения аккаунтов на одном host:port)."""
    if not proxy_url:
        return "direct"
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname or proxy_url
        port = f":{parsed.port}" if parsed.port else ""
        scheme = f"{parsed.scheme}://" if parsed.scheme else ""
        user = f"{parsed.username}@" if parsed.username else ""
        return f"{scheme}{user}{host}{port}"
    except Exception:
        return proxy_url


def _build_unique_labels(entries: list[tuple[str | None, httpx.AsyncClient]]) -> list[str]:
    """Строит уникальные безопасные метки для пула прокси даже при одинаковых host:port (и даже логине)."""
    bases = [mask_proxy_label(proxy) for proxy, _ in entries]
    counts: dict[str, int] = {}
    for base in bases:
        counts[base] = counts.get(base, 0) + 1
    labels: list[str] = []
    seen: dict[str, int] = {}
    for (proxy, _), base in zip(entries, bases):
        if counts[base] == 1:
            labels.append(base)
            continue
        candidate = f"{base}#{hashlib.sha1(proxy.encode('utf-8')).hexdigest()[:4]}" if proxy else base
        count = seen.get(candidate, 0) + 1
        seen[candidate] = count
        labels.append(candidate if count == 1 else f"{candidate}-{count}")
    return labels


def format_proxy_summary(raw: str | list[str] | None) -> str:
    """Короткое описание прокси для меню и статуса."""
    items = parse_proxy_list(raw)
    if items == [None]:
        return "напрямую (VPN / direct)"
    if len(items) == 1:
        return mask_proxy_label(items[0])
    return f"{len(items)} прокси (параллельно)"


def make_client(
    proxy: str | None,
    timeout: float,
    follow_redirects: bool = False,
) -> httpx.AsyncClient:
    """Создаёт переиспользуемый async-клиент с защищённым от PoolTimeout пулом соединений."""
    normalized = normalize_proxy_url(proxy)
    limits = httpx.Limits(
        max_connections=512,
        max_keepalive_connections=64,
        keepalive_expiry=10.0,
    )
    req_timeout = httpx.Timeout(
        timeout,
        connect=min(timeout, 8.0),
        pool=max(timeout * 4.0, 60.0),
    )
    return httpx.AsyncClient(
        proxy=normalized,
        timeout=req_timeout,
        limits=limits,
        follow_redirects=follow_redirects,
        headers={
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        },
    )


class ClientPool:
    """Пул HTTP-клиентов для последовательной ротации прокси (round-robin)."""

    def __init__(self, entries: list[tuple[str | None, httpx.AsyncClient]]) -> None:
        if not entries:
            raise ValueError("ClientPool не может быть пустым")
        self.entries = entries
        self._labels = _build_unique_labels(entries)
        self._index = 0

    def __len__(self) -> int:
        return len(self.entries)

    def next(self) -> httpx.AsyncClient:
        """Возвращает следующий клиент строго по порядку."""
        client = self.entries[self._index][1]
        self._index = (self._index + 1) % len(self.entries)
        return client

    def next_with_label(self) -> tuple[str, httpx.AsyncClient]:
        """Возвращает (уникальный адрес прокси без пароля, клиент) строго по порядку."""
        idx = self._index
        _, client = self.entries[idx]
        self._index = (idx + 1) % len(self.entries)
        return self._labels[idx], client

    def pick_ready(self, is_ready, earliest_ready_at) -> tuple[str, httpx.AsyncClient]:
        """Выбирает следующий готовый (не в кулдауне) прокси по порядку, иначе ближайший освобождающийся."""
        n = len(self.entries)
        for offset in range(n):
            idx = (self._index + offset) % n
            label = self._labels[idx]
            if is_ready(label):
                self._index = (idx + 1) % n
                return label, self.entries[idx][1]
        best_idx = min(range(n), key=lambda idx: earliest_ready_at(self._labels[idx]))
        self._index = (best_idx + 1) % n
        return self._labels[best_idx], self.entries[best_idx][1]

    def labels(self) -> list[str]:
        return list(self._labels)

    async def drop_clients(self, bad_clients: set[httpx.AsyncClient]) -> None:
        kept: list[tuple[str | None, httpx.AsyncClient]] = []
        for proxy, client in self.entries:
            if client in bad_clients:
                await client.aclose()
            else:
                kept.append((proxy, client))
        self.entries = kept
        self._labels = _build_unique_labels(kept)
        self._index = 0

    async def aclose(self) -> None:
        for _, client in self.entries:
            await client.aclose()


def make_client_pool(
    proxies: str | list[str] | tuple[str, ...] | None,
    timeout: float,
    follow_redirects: bool = False,
) -> ClientPool:
    """Создаёт ClientPool по списку прокси (через запятую или одиночный адрес)."""
    parsed = parse_proxy_list(proxies)
    entries: list[tuple[str | None, httpx.AsyncClient]] = []
    for proxy_url in parsed:
        try:
            client = make_client(proxy_url, timeout, follow_redirects=follow_redirects)
        except Exception as exc:
            raise ProxyError(f"Некорректный прокси '{mask_proxy_label(proxy_url)}': {exc}") from exc
        entries.append((proxy_url, client))
    return ClientPool(entries)


async def _check_single_client(client: httpx.AsyncClient, label: str) -> str | None:
    last_err: str | None = None
    for attempt in range(1, 3):
        t0 = time.monotonic()
        try:
            r = await client.get("https://t.me/telegram", timeout=15)
        except (httpx.HTTPError, *TRANSIENT_ERRORS) as exc:
            dt = int((time.monotonic() - t0) * 1000)
            last_err = f"{label}: {exc.__class__.__name__}: {exc}"
            log.warning("preflight t.me failed (%dms, attempt %d/2): %s", dt, attempt, last_err)
            if attempt < 2 and isinstance(exc, TRANSIENT_ERRORS):
                await asyncio.sleep(1.0)
                continue
            return last_err
        dt = int((time.monotonic() - t0) * 1000)
        if r.status_code != 200:
            msg = f"{label}: HTTP {r.status_code}"
            log.warning("preflight t.me bad status (%dms): %s", dt, msg)
            return msg
        if "tgme_page_title" not in r.text and "og:title" not in r.text:
            msg = f"{label}: вернул неожиданную страницу (заглушка?)"
            log.warning("preflight t.me unexpected html (%dms): %s", dt, msg)
            return msg
        log.info("preflight t.me ok (%dms): %s", dt, label)
        return None
    return last_err


async def _check_single_fragment_client(client: httpx.AsyncClient, label: str) -> str | None:
    last_err: str | None = None
    for attempt in range(1, 3):
        t0 = time.monotonic()
        try:
            r = await client.get("https://fragment.com/?query=telegram", timeout=12, follow_redirects=False)
        except (httpx.HTTPError, *TRANSIENT_ERRORS) as exc:
            dt = int((time.monotonic() - t0) * 1000)
            last_err = f"{label}: {exc.__class__.__name__}: {exc}"
            log.warning("preflight fragment failed (%dms, attempt %d/2): %s", dt, attempt, last_err)
            if attempt < 2 and isinstance(exc, TRANSIENT_ERRORS):
                await asyncio.sleep(1.0)
                continue
            return last_err
        dt = int((time.monotonic() - t0) * 1000)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location", "")
            if "query=" not in loc:
                msg = f"{label}: софт-бан Fragment (302 -> {loc or '/'})"
                log.warning("preflight fragment soft-ban (%dms): %s", dt, msg)
                return msg
            log.info("preflight fragment ok (%dms): %s (302 -> query)", dt, label)
            return None
        if r.status_code != 200:
            msg = f"{label}: HTTP {r.status_code}"
            log.warning("preflight fragment bad status (%dms): %s", dt, msg)
            return msg
        if "<main" not in r.text and "fragment" not in r.text.lower():
            msg = f"{label}: вернул неожиданную страницу"
            log.warning("preflight fragment unexpected html (%dms): %s", dt, msg)
            return msg
        log.info("preflight fragment ok (%dms): %s (HTTP %d)", dt, label, r.status_code)
        return None
    return last_err


async def preflight_fragment(target: httpx.AsyncClient | ClientPool) -> list[str]:
    """Проверяет маршрут до fragment.com и отсеивает неработающие прокси."""
    if isinstance(target, httpx.AsyncClient):
        err = await _check_single_fragment_client(target, "fragment.com")
        if err:
            raise ProxyError(f"Не удалось подключиться к fragment.com: {err}")
        return []

    sem = asyncio.Semaphore(40)

    async def _run_frag(client: httpx.AsyncClient, label: str) -> str | None:
        async with sem:
            return await _check_single_fragment_client(client, label)

    checks = await asyncio.gather(
        *(_run_frag(client, mask_proxy_label(proxy)) for proxy, client in target.entries)
    )
    warnings: list[str] = []
    bad_clients: set[httpx.AsyncClient] = set()
    for (_proxy, client), err in zip(target.entries, checks):
        if err:
            warnings.append(err)
            bad_clients.add(client)

    if len(bad_clients) == len(target.entries):
        raise ProxyError(
            "Не удалось подключиться к fragment.com через fragment_proxy:\n  "
            + "\n  ".join(warnings)
        )

    if bad_clients:
        await target.drop_clients(bad_clients)
    return warnings


async def preflight(target: httpx.AsyncClient | ClientPool) -> list[str]:
    """Проверяет маршрут до t.me. Для пула из нескольких прокси отсеивает мёртвые."""
    if isinstance(target, httpx.AsyncClient):
        err = await _check_single_client(target, "t.me")
        if err:
            raise ProxyError(f"Не удалось подключиться к t.me: {err}")
        return []

    sem = asyncio.Semaphore(40)

    async def _run_tme(client: httpx.AsyncClient, label: str) -> str | None:
        async with sem:
            return await _check_single_client(client, label)

    checks = await asyncio.gather(
        *(_run_tme(client, mask_proxy_label(proxy)) for proxy, client in target.entries)
    )
    warnings: list[str] = []
    bad_clients: set[httpx.AsyncClient] = set()
    for (_proxy, client), err in zip(target.entries, checks):
        if err:
            warnings.append(err)
            bad_clients.add(client)

    if len(bad_clients) == len(target.entries):
        raise ProxyError("Не удалось подключиться к t.me ни напрямую, ни через прокси:\n  " + "\n  ".join(warnings))

    if bad_clients:
        await target.drop_clients(bad_clients)
    return warnings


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
            old = self.limit
            self.limit = max(1, self.limit // 2)
            self._ok_streak = 0
            self._pause_until = max(self._pause_until, time.monotonic() + seconds)
            log.warning("limiter penalize: limit %d -> %d, pause=%.1fs", old, self.limit, seconds)
            self._cond.notify_all()

    async def reward(self) -> None:
        """Серия успехов: осторожно возвращаем прежнюю конкурентность."""
        async with self._cond:
            self._ok_streak += 1
            if self._ok_streak >= 25 and self.limit < self.maximum:
                old = self.limit
                self.limit += 1
                self._ok_streak = 0
                log.debug("limiter reward: limit %d -> %d", old, self.limit)
                self._cond.notify_all()
