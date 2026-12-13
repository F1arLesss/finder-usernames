"""Проверка юзернеймов Telegram по публичной странице t.me.

Признаки (проверены на живом t.me):
  занятый  -> на странице есть class="tgme_page_title"
  свободный-> og:title вида "Telegram: Contact @name" и/или class="tgme_page_icon"
  невалидный -> og:title обычного лендинга "Telegram - a new era of messaging"
"""

from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass, field
from enum import Enum

import httpx

from .net import AdaptiveLimiter, USER_AGENTS

# Telegram: 5..32 символа, начинается с латинской буквы, дальше буквы/цифры/подчёркивания.
USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{4,31}$")
# Для проверки только через Fragment допускаем 4 символа.
FRAGMENT_MIN_LEN = 4

_RE_OG_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_RE_PAGE_TITLE = re.compile(r'class="tgme_page_title"')
_RE_PAGE_ICON = re.compile(r'class="tgme_page_icon"')
_RE_PAGE_EXTRA = re.compile(r'class="tgme_page_extra">([^<]*)<')
_RE_ACTION = re.compile(r'class="tgme_action_button_new[^"]*"[^>]*>([^<]+)<')

_LANDING_MARK = "a new era of messaging"
_CONTACT_MARK = "Telegram: Contact @"


class Status(str, Enum):
    FREE = "FREE"           # свободен в Telegram (и в API) и не принадлежит никому в блокчейне
    MARKET = "MARKET"       # свободен в Telegram, но выставлен на площадке Fragment
    TAKEN = "TAKEN"         # занят в Telegram (пользователь / канал / бот / группа)
    ONCHAIN = "ONCHAIN"     # свободен в Telegram, но принадлежит кому-то в блокчейне
    RESERVED = "RESERVED"   # занят/заблокирован Telegram («Некорректное имя» в API)
    INVALID = "INVALID"
    RATE_LIMITED = "RATE_LIMITED"
    ERROR = "ERROR"


@dataclass(slots=True)
class Result:
    username: str
    status: Status
    kind: str | None = None
    extra: str | None = None
    title: str | None = None
    http_status: int | None = None
    error: str | None = None
    # Скоринг «красоты»: балл и теги-причины. Заполняется до сетевой проверки.
    score: int | None = None
    tags: list[str] = field(default_factory=list)
    # Подтверждён ли итог через Telegram API (Telethon CheckUsernameRequest).
    api_checked: bool = False


def normalize(raw: str) -> str:
    """Приводит ввод к чистому нику: t.me/x, @x, https://t.me/x -> x (lowercase)."""
    s = raw.strip().strip("\ufeff\u200b\u200e\u200f")
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s, flags=re.I)
    s = re.sub(r"^(www\.)?(t\.me|telegram\.me|telegram\.dog)/", "", s, flags=re.I)
    s = s.split("?")[0].split("/")[0].strip()
    s = s.lstrip("@").strip()
    return s.lower()


def is_valid_username(name: str, min_len: int = 5) -> bool:
    if min_len >= 5:
        return bool(USERNAME_RE.match(name))
    pattern = rf"^[a-z][a-z0-9_]{{{min_len - 1},31}}$"
    return bool(re.match(pattern, name))


def _classify_kind(html: str) -> str | None:
    action = _RE_ACTION.search(html)
    label = (action.group(1).strip().lower() if action else "")

    extra_match = _RE_PAGE_EXTRA.search(html)
    extra = (extra_match.group(1) if extra_match else "").strip().lower()

    if "bot" in label:
        return "bot"
    if "send message" in label:
        return "user"
    if "member" in extra:
        return "group"
    if "view in telegram" in label or "subscriber" in extra:
        return "channel"
    return None


@dataclass
class Checker:
    client: httpx.AsyncClient
    limiter: AdaptiveLimiter
    retries: int = 3
    delay: float = 0.0
    _counter: int = 0

    async def check(self, username: str) -> Result:
        if not is_valid_username(username):
            return Result(username, Status.INVALID, error="недопустимый формат")

        for attempt in range(1, self.retries + 1):
            await self.limiter.acquire()
            try:
                if self.delay:
                    await asyncio.sleep(random.uniform(0, self.delay))
                resp = await self.client.get(f"https://t.me/{username}")
                return await self._interpret(username, resp)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == self.retries:
                    return Result(username, Status.ERROR, error=exc.__class__.__name__)
                await asyncio.sleep(min(2 ** attempt, 10) * (0.5 + random.random()))
            finally:
                await self.limiter.release()
        return Result(username, Status.ERROR, error="retries exhausted")

    async def _interpret(self, username: str, resp: httpx.Response) -> Result:
        code = resp.status_code

        if code == 429:
            retry_after = float(resp.headers.get("retry-after", "5") or 5)
            await self.limiter.penalize(min(max(retry_after, 2.0), 120.0))
            return Result(username, Status.RATE_LIMITED, http_status=code)

        if code >= 500:
            await self.limiter.penalize(2.0)
            return Result(username, Status.ERROR, http_status=code, error=f"HTTP {code}")

        if code in (302, 301):
            # Редирект t.me обычно означает несуществующий ник.
            return Result(username, Status.FREE, http_status=code)

        if code != 200:
            return Result(username, Status.ERROR, http_status=code, error=f"HTTP {code}")

        html = resp.text
        og = _RE_OG_TITLE.search(html)
        og_title = og.group(1) if og else ""

        if _RE_PAGE_TITLE.search(html):
            extra_match = _RE_PAGE_EXTRA.search(html)
            extra = extra_match.group(1).strip() if extra_match else None
            if extra and extra.startswith("@"):
                extra = None  # у ботов вместо счётчика дублируется сам ник
            kind = _classify_kind(html)
            await self.limiter.reward()
            return Result(
                username,
                Status.TAKEN,
                kind=kind,
                extra=extra,
                title=og_title or None,
                http_status=code,
            )

        if og_title.startswith(_CONTACT_MARK) or _RE_PAGE_ICON.search(html):
            await self.limiter.reward()
            return Result(username, Status.FREE, http_status=code)

        if _LANDING_MARK in og_title:
            return Result(username, Status.INVALID, http_status=code, error="страница-лендинг Telegram")

        # Не смогли распознать — это НЕ «свободен». Ошибку нельзя путать с успехом.
        return Result(username, Status.ERROR, http_status=code, error="неизвестная разметка")
