"""Telegram API (Telethon): подключение сессии по номеру телефона и проверка ников.

Зачем нужна проверка через MTProto API (account.checkUsername):
  Публичная страница t.me/<ник> и Fragment могут показывать ник как свободный,
  но при попытке занять его в клиенте Telegram отвечает «Некорректное имя»
  (USERNAME_INVALID) — такие имена зарезервированы, находятся в карантине или
  заблокированы самим Telegram.

  Запрос account.checkUsername от имени реальной сессии Telethon даёт точный ответ:
    True                           -> ник действительно свободен и доступен к регистрации
    False / UsernameInvalidError   -> занят/заблокирован Telegram («Некорректное имя»)
    UsernameOccupiedError          -> занят аккаунтом/каналом/ботом
    UsernamePurchaseAvailableError -> продаётся как коллекционный (Fragment)
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from telethon import TelegramClient, errors
from telethon.tl.functions.account import CheckUsernameRequest

from .checker import Status
from .logger import get_logger
from .net import mask_proxy_label, parse_proxy_list

log = get_logger("telethon")


class TelethonFatalError(RuntimeError):
    """Сессия отозвана, заблокирована или разорвана — продолжать проверку нельзя."""


@dataclass(slots=True)
class TelethonSettings:
    enabled: bool
    api_id: int
    api_hash: str
    phone: str
    sessions_dir: Path
    proxy_url: str | None
    delay_ms: int = 1200
    max_flood_wait: int = 60


@dataclass(slots=True)
class ConnectedAccount:
    phone: str
    session_path: Path
    api_id: int
    api_hash: str
    proxy_url: str | None
    user_id: int | None = None
    username: str | None = None
    display_name: str = ""

    @property
    def label(self) -> str:
        if self.username:
            return f"@{self.username} ({self.phone})"
        if self.display_name:
            return f"{self.display_name} ({self.phone})"
        return self.phone

    @property
    def short_label(self) -> str:
        if self.username:
            return f"@{self.username}"
        return self.phone


@dataclass(slots=True)
class ApiCheckResult:
    status: Status
    kind: str | None = None
    extra: str | None = None
    title: str | None = None
    error: str | None = None


def normalize_phone(raw: str) -> str:
    """Нормализует ввод номера телефона (+79991234567)."""
    cleaned = re.sub(r"[\s\-()]+", "", raw.strip())
    if not cleaned:
        return ""
    if cleaned.startswith("00") and cleaned[2:].isdigit():
        cleaned = "+" + cleaned[2:]
    elif cleaned[0].isdigit():
        cleaned = "+" + cleaned
    return cleaned


def session_stem(phone: str) -> str:
    """Имя файла сессии (без расширения) для номера телефона."""
    digits = re.sub(r"\D+", "", phone)
    if digits:
        return f"acc_{digits}"
    safe = re.sub(r"[^a-zA-Z0-9_]+", "_", phone).strip("_")
    return safe or "default"


def resolve_telethon_proxy(telethon_proxy: str | None, http_proxy: str | None) -> str | None:
    """Преобразует значение telethon_proxy ('same' / 'direct' / URL) в итоговый URL или None."""
    raw = (telethon_proxy or "").strip()
    low = raw.lower()
    if low in ("", "same", "auto"):
        raw = (http_proxy or "").strip()
        low = raw.lower()
    if low in ("", "none", "direct", "off"):
        return None
    for candidate in parse_proxy_list(raw):
        if candidate is not None:
            return candidate
    return None


def parse_telethon_proxy(proxy_url: str | None) -> dict | None:
    """Преобразует URL прокси в словарь параметров для Telethon (python-socks)."""
    if not proxy_url:
        return None
    raw = proxy_url.strip()
    if raw.lower() in ("", "none", "direct", "off"):
        return None
    if "://" not in raw:
        raw = f"http://{raw}"

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "http").lower()
    if scheme in ("http", "https"):
        proxy_type = "http"
    elif scheme in ("socks5", "socks5h"):
        proxy_type = "socks5"
    elif scheme in ("socks4", "socks4a"):
        proxy_type = "socks4"
    else:
        raise ValueError(f"Неподдерживаемый тип прокси для Telethon: {scheme}")

    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Некорректный адрес прокси: {proxy_url}")

    cfg: dict[str, object] = {
        "proxy_type": proxy_type,
        "addr": parsed.hostname,
        "port": int(parsed.port),
        "rdns": True,
    }
    if parsed.username is not None:
        cfg["username"] = unquote(parsed.username)
    if parsed.password is not None:
        cfg["password"] = unquote(parsed.password)
    return cfg


def load_telethon_settings(config: dict, root: Path, args=None) -> TelethonSettings:
    """Собирает настройки Telethon из config.toml, переменных окружения и CLI-флагов."""
    env_id = os.environ.get("TGFREE_API_ID") or os.environ.get("TG_API_ID")
    env_hash = os.environ.get("TGFREE_API_HASH") or os.environ.get("TG_API_HASH")

    raw_id = getattr(args, "api_id", None) if args else None
    if raw_id is None and env_id and env_id.isdigit():
        raw_id = int(env_id)
    if raw_id is None:
        raw_id = config.get("api_id", 0)
    try:
        api_id = int(raw_id or 0)
    except (TypeError, ValueError):
        api_id = 0

    api_hash = (
        (getattr(args, "api_hash", None) if args else None)
        or env_hash
        or str(config.get("api_hash", "") or "")
    ).strip()

    phone_raw = (
        (getattr(args, "phone", None) if args else None)
        or str(config.get("phone", "") or "")
    )
    phone = normalize_phone(phone_raw)

    sessions_raw = Path(str(config.get("sessions_dir", "sessions") or "sessions"))
    sessions_dir = sessions_raw if sessions_raw.is_absolute() else root / sessions_raw

    http_proxy = getattr(args, "proxy", None) if args else None
    if http_proxy is None:
        http_proxy = config.get("proxy")
    if str(http_proxy or "").lower() in ("", "none", "direct", "off"):
        http_proxy = None

    telethon_proxy_raw = (
        getattr(args, "telethon_proxy", None) if args else None
    ) or str(config.get("telethon_proxy", "same") or "same")
    proxy_url = resolve_telethon_proxy(telethon_proxy_raw, http_proxy)

    delay_raw = getattr(args, "telethon_delay", None) if args else None
    if delay_raw is not None:
        delay_ms = max(0, int(float(delay_raw) * 1000))
    else:
        delay_ms = max(0, int(config.get("telethon_delay_ms", 1200)))

    max_flood_wait = max(0, int(config.get("telethon_max_flood_wait", 60)))

    enabled = bool(config.get("telethon_enabled", True))
    if args is not None and getattr(args, "no_telethon", False):
        enabled = False

    return TelethonSettings(
        enabled=enabled,
        api_id=api_id,
        api_hash=api_hash,
        phone=phone,
        sessions_dir=sessions_dir,
        proxy_url=proxy_url,
        delay_ms=delay_ms,
        max_flood_wait=max_flood_wait,
    )


def _format_toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def update_config_toml(config_path: Path, updates: dict[str, object]) -> bool:
    """Аккуратно обновляет ключи в config.toml, сохраняя комментарии и структуру."""
    if not updates:
        return True
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    lines = text.splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                val = remaining.pop(key)
                new_lines.append(f"{key} = {_format_toml_value(val)}")
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key} = {_format_toml_value(val)}")

    rendered = "\n".join(new_lines).rstrip("\n") + "\n"
    try:
        tomllib.loads(rendered)
    except tomllib.TOMLDecodeError:
        return False
    config_path.write_text(rendered, encoding="utf-8")
    return True


def _registry_path(sessions_dir: Path) -> Path:
    return sessions_dir / "accounts.json"


def load_saved_accounts(sessions_dir: Path) -> list[dict[str, str]]:
    """Возвращает список ранее подключённых аккаунтов, у которых есть .session файл."""
    sessions_dir.mkdir(parents=True, exist_ok=True)
    reg_file = _registry_path(sessions_dir)
    registry: dict[str, dict] = {}
    if reg_file.exists():
        try:
            data = json.loads(reg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                registry = data
        except (OSError, json.JSONDecodeError):
            registry = {}

    items: list[dict[str, str]] = []
    seen_stems: set[str] = set()
    for session_file in sorted(sessions_dir.glob("*.session")):
        stem = session_file.stem
        seen_stems.add(stem)
        meta = registry.get(stem, {}) if isinstance(registry.get(stem), dict) else {}
        phone = str(meta.get("phone") or "")
        if not phone and stem.startswith("acc_") and stem[4:].isdigit():
            phone = "+" + stem[4:]
        items.append(
            {
                "stem": stem,
                "phone": phone,
                "username": str(meta.get("username") or ""),
                "display_name": str(meta.get("display_name") or ""),
                "path": str(session_file),
            }
        )
    return items


def save_account_metadata(sessions_dir: Path, account: ConnectedAccount) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    reg_file = _registry_path(sessions_dir)
    registry: dict[str, dict] = {}
    if reg_file.exists():
        try:
            data = json.loads(reg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                registry = data
        except (OSError, json.JSONDecodeError):
            registry = {}

    stem = account.session_path.stem
    registry[stem] = {
        "phone": account.phone,
        "username": account.username or "",
        "display_name": account.display_name,
        "user_id": account.user_id,
    }
    reg_file.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")


def make_telegram_client(
    session_path: Path,
    api_id: int,
    api_hash: str,
    proxy_url: str | None = None,
) -> TelegramClient:
    """Создаёт настроенный клиент Telethon для проверки ников."""
    proxy = parse_telethon_proxy(proxy_url)
    return TelegramClient(
        str(session_path),
        api_id,
        api_hash,
        proxy=proxy,
        timeout=15,
        request_retries=2,
        connection_retries=2,
        retry_delay=1,
        auto_reconnect=True,
        receive_updates=False,
        flood_sleep_threshold=0,
        device_model="PC 64bit",
        system_version="Windows 11",
        app_version="2.0",
    )


def _prompt_api_credentials(
    console: Console,
    config: dict,
    config_path: Path,
    current_id: int,
    current_hash: str,
) -> tuple[int, str] | None:
    """Запрашивает api_id и api_hash, если они не заполнены в конфиге."""
    console.print()
    console.print(
        Panel(
            "[bold cyan]Настройка ключей Telegram API (один раз)[/]\n\n"
            "Для проверки ников со статусом [bold yellow]«Некорректное имя»[/] нужна авторизация "
            "через Telegram API.\n"
            "1. Откройте [bold underline cyan]https://my.telegram.org[/] и войдите по номеру\n"
            "2. Перейдите в [bold]API development tools[/] и создайте приложение\n"
            "3. Скопируйте [bold]App api_id[/] и [bold]App api_hash[/]\n\n"
            "[grey62]Введите [bold]skip[/bold] вместо api_id, если хотите работать без Telegram API.[/]",
            border_style="cyan",
            padding=(1, 2),
        )
    )

    api_id = current_id
    while api_id <= 0:
        raw = Prompt.ask("  App api_id", console=console).strip()
        if raw.lower() in ("skip", "нет", "off", "exit"):
            return None
        if raw.isdigit() and int(raw) > 0:
            api_id = int(raw)
            break
        console.print("  [red]✗ api_id должен быть положительным числом.[/]")

    api_hash = current_hash
    while not api_hash:
        raw = Prompt.ask("  App api_hash", console=console).strip()
        if raw.lower() in ("skip", "нет", "off", "exit"):
            return None
        if len(raw) >= 16:
            api_hash = raw
            break
        console.print("  [red]✗ api_hash выглядит слишком коротким — проверьте значение.[/]")

    config["api_id"] = api_id
    config["api_hash"] = api_hash
    if update_config_toml(config_path, {"api_id": api_id, "api_hash": api_hash}):
        console.print("  [green]✓ Ключи API сохранены в config.toml[/]")
    return api_id, api_hash


def _prompt_phone(
    console: Console,
    settings: TelethonSettings,
    saved_accounts: list[dict[str, str]],
) -> str | None:
    """Запрашивает номер телефона при запуске, предлагая сохранённую сессию по умолчанию."""
    console.print()
    lines: list[str] = [
        "[bold cyan]Подключение сессии Telethon[/]",
        "[grey62]Используется для проверки скрытых/зарезервированных ников («Некорректное имя»).[/]",
    ]
    if settings.proxy_url:
        lines.append(f"Прокси Telethon: [cyan]{settings.proxy_url}[/]")
    else:
        lines.append("Прокси Telethon: [grey70]напрямую (direct)[/]")

    if saved_accounts:
        lines.append("")
        lines.append("[bold]Сохранённые сессии:[/]")
        for idx, acc in enumerate(saved_accounts, start=1):
            phone_lbl = acc["phone"] or acc["stem"]
            uname = f"[green]@{acc['username']}[/] " if acc["username"] else ""
            name_lbl = f" — {acc['display_name']}" if acc["display_name"] else ""
            lines.append(f"  [bold cyan][{idx}][/] {uname}[bold]{phone_lbl}[/]{name_lbl}")

    lines.append("")
    if saved_accounts:
        hint = (
            f"Введите номер сессии [bold](1–{len(saved_accounts)})[/bold], "
            "новый телефон (+79991234567) или [bold]skip[/bold] без API."
            if len(saved_accounts) > 1
            else "Введите [bold]1[/bold] для входа в сессию, новый телефон (+79991234567) или [bold]skip[/bold] без API."
        )
        lines.append(f"[grey62]{hint}[/]")
    else:
        lines.append(
            "[grey62]Введите номер в международном формате (+79991234567) или [bold]skip[/bold] без API.[/]"
        )

    console.print(Panel("\n".join(lines), border_style="cyan", padding=(0, 2)))

    default_idx: str | None = None
    if saved_accounts:
        default_idx = "1"
        if settings.phone:
            for idx, acc in enumerate(saved_accounts, start=1):
                if acc["phone"] == settings.phone:
                    default_idx = str(idx)
                    break

    while True:
        if default_idx is not None:
            raw = Prompt.ask(
                "  Номер сессии или телефона",
                default=default_idx,
                console=console,
            ).strip()
        else:
            raw = Prompt.ask("  Номер телефона", console=console).strip()

        if raw.lower() in ("skip", "нет", "off", "no", "-"):
            return None

        if raw.isdigit() and 1 <= int(raw) <= len(saved_accounts):
            chosen = saved_accounts[int(raw) - 1]
            if chosen["phone"]:
                return chosen["phone"]

        phone = normalize_phone(raw)
        digits = re.sub(r"\D+", "", phone)
        if len(digits) < 7 or len(digits) > 16:
            if saved_accounts:
                console.print(
                    f"  [red]✗ Введите номер сессии (1–{len(saved_accounts)}) или телефон (например, +79991234567).[/]"
                )
            else:
                console.print("  [red]✗ Введите корректный номер (например, +79991234567).[/]")
            continue
        return phone


async def _authorize_async(
    console: Console,
    session_path: Path,
    api_id: int,
    api_hash: str,
    phone: str,
    proxy_url: str | None,
) -> ConnectedAccount:
    """Подключается к сессии Telethon и при необходимости выполняет вход по коду / 2FA."""
    client = make_telegram_client(session_path, api_id, api_hash, proxy_url)
    try:
        with console.status(f"[cyan]Подключаюсь к Telegram API ({phone})…[/]"):
            await client.connect()
            authorized = await client.is_user_authorized()

        if not authorized:
            console.print(f"  [cyan]Отправляю код подтверждения на [bold]{phone}[/]…[/]")
            sent = await client.send_code_request(phone)
            delivery = getattr(sent, "type", None).__class__.__name__
            if "App" in delivery:
                console.print("  [grey70]Код отправлен в приложение Telegram (чат от Telegram).[/]")
            elif "Sms" in delivery:
                console.print("  [grey70]Код отправлен по SMS.[/]")

            for attempt in range(1, 4):
                code = Prompt.ask("  Код подтверждения из Telegram", console=console).strip()
                if not code:
                    console.print("  [yellow]Код не может быть пустым.[/]")
                    continue
                try:
                    await client.sign_in(phone=phone, code=code)
                    break
                except errors.SessionPasswordNeededError:
                    console.print(
                        "  [grey62]Требуется облачный пароль (2FA). Введите пароль и нажмите Enter.[/]"
                    )
                    for pwd_attempt in range(1, 4):
                        pwd = Prompt.ask(
                            "  Пароль двухфакторной защиты (2FA)",
                            console=console,
                        )
                        try:
                            await client.sign_in(password=pwd)
                            break
                        except errors.PasswordHashInvalidError:
                            console.print(
                                f"  [red]✗ Неверный пароль 2FA (попытка {pwd_attempt}/3).[/]"
                            )
                    else:
                        raise RuntimeError("Превышено число попыток ввода пароля 2FA.")
                    break
                except errors.PhoneCodeInvalidError:
                    console.print(f"  [red]✗ Неверный код (попытка {attempt}/3).[/]")
                except errors.PhoneCodeExpiredError:
                    console.print("  [yellow]Код истёк — запрашиваю новый…[/]")
                    await client.send_code_request(phone)
            else:
                raise RuntimeError("Не удалось подтвердить вход по коду.")

        me = await client.get_me()
        first = (getattr(me, "first_name", None) or "").strip()
        last = (getattr(me, "last_name", None) or "").strip()
        display_name = " ".join(part for part in (first, last) if part)
        me_phone = getattr(me, "phone", None)
        final_phone = normalize_phone(me_phone) if me_phone else phone

        return ConnectedAccount(
            phone=final_phone,
            session_path=session_path,
            api_id=api_id,
            api_hash=api_hash,
            proxy_url=proxy_url,
            user_id=getattr(me, "id", None),
            username=getattr(me, "username", None),
            display_name=display_name,
        )
    finally:
        await client.disconnect()


def connect_session_interactive(
    console: Console,
    config: dict,
    config_path: Path,
    root: Path,
    args=None,
    ask_phone_always: bool = True,
) -> ConnectedAccount | None:
    """Интерактивное подключение к Telethon-сессии при запуске или смене аккаунта."""
    settings = load_telethon_settings(config, root, args=args)
    if not settings.enabled:
        return None

    api_id = settings.api_id
    api_hash = settings.api_hash
    if api_id <= 0 or not api_hash:
        creds = _prompt_api_credentials(console, config, config_path, api_id, api_hash)
        if creds is None:
            console.print("[yellow]Telegram API пропущен — проверка будет только через t.me и Fragment.[/]")
            return None
        api_id, api_hash = creds
        settings.api_id = api_id
        settings.api_hash = api_hash

    settings.sessions_dir.mkdir(parents=True, exist_ok=True)
    saved_accounts = load_saved_accounts(settings.sessions_dir)

    cli_phone = normalize_phone(getattr(args, "phone", "") or "") if args else ""
    if cli_phone and not ask_phone_always:
        phone: str | None = cli_phone
    else:
        if cli_phone:
            settings.phone = cli_phone
        phone = _prompt_phone(console, settings, saved_accounts)

    if not phone:
        console.print("[yellow]Telegram API пропущен — проверка будет только через t.me и Fragment.[/]")
        return None

    proxy_url = settings.proxy_url
    while True:
        session_path = settings.sessions_dir / f"{session_stem(phone)}.session"
        try:
            account = asyncio.run(
                _authorize_async(console, session_path, api_id, api_hash, phone, proxy_url)
            )
            save_account_metadata(settings.sessions_dir, account)
            config["phone"] = account.phone
            update_config_toml(config_path, {"phone": account.phone})
            console.print(
                f"  [bold green]✓ Сессия Telethon подключена:[/] [bold]{account.label}[/]\n"
            )
            return account

        except errors.ApiIdInvalidError:
            console.print(
                "  [bold red]✗ Неверный api_id или api_hash.[/] Проверьте ключи на https://my.telegram.org."
            )
            creds = _prompt_api_credentials(console, config, config_path, 0, "")
            if creds is None:
                return None
            api_id, api_hash = creds

        except (errors.PhoneNumberInvalidError, errors.PhoneNumberBannedError) as exc:
            reason = (
                "номер заблокирован в Telegram"
                if isinstance(exc, errors.PhoneNumberBannedError)
                else "некорректный номер телефона"
            )
            console.print(f"  [bold red]✗ Ошибка номера ({phone}):[/] {reason}.")
            phone = _prompt_phone(console, settings, saved_accounts)
            if not phone:
                return None

        except errors.FloodError as exc:
            wait_s = int(getattr(exc, "seconds", 0) or 0)
            console.print(
                f"  [bold red]✗ Лимит Telegram на авторизацию:[/] подождите {wait_s} сек."
            )
            return None

        except (OSError, TimeoutError, ConnectionError, ValueError, RuntimeError) as exc:
            log.warning(
                "session connect error via %s: %s: %s",
                mask_proxy_label(proxy_url), exc.__class__.__name__, exc,
            )
            console.print(f"  [bold red]✗ Ошибка подключения к Telegram API:[/] {exc}")
            table = Table(box=None, show_header=False, pad_edge=False)
            table.add_row("  [bold cyan]1[/]", "Повторить подключение")
            if proxy_url:
                table.add_row("  [bold cyan]2[/]", "Попробовать напрямую без прокси (direct)")
            table.add_row("  [bold cyan]3[/]", "Ввести другой номер телефона")
            table.add_row("  [bold cyan]0[/]", "Продолжить без Telegram API (только t.me + Fragment)")
            console.print(table)
            action = Prompt.ask("  Выберите действие", default="1", console=console).strip()
            if action == "1":
                continue
            if action == "2" and proxy_url:
                proxy_url = None
                continue
            if action == "3":
                phone = _prompt_phone(console, settings, saved_accounts)
                if not phone:
                    return None
                continue
            return None


def try_load_existing_account(
    config: dict,
    root: Path,
    args=None,
) -> ConnectedAccount | None:
    """Восстанавливает объект ConnectedAccount для уже известного номера без запроса ввода."""
    settings = load_telethon_settings(config, root, args=args)
    if not settings.enabled or settings.api_id <= 0 or not settings.api_hash or not settings.phone:
        return None
    session_path = settings.sessions_dir / f"{session_stem(settings.phone)}.session"
    if not session_path.exists():
        return None
    saved = {item["stem"]: item for item in load_saved_accounts(settings.sessions_dir)}
    meta = saved.get(session_path.stem, {})
    return ConnectedAccount(
        phone=settings.phone,
        session_path=session_path,
        api_id=settings.api_id,
        api_hash=settings.api_hash,
        proxy_url=settings.proxy_url,
        username=meta.get("username") or None,
        display_name=meta.get("display_name") or "",
    )


class TelethonChecker:
    """Асинхронная проверка ников через account.checkUsername в сессии Telethon."""

    def __init__(
        self,
        account: ConnectedAccount,
        delay_ms: int = 1500,
        max_flood_wait: int = 60,
        status_cb: Callable[[str], None] | None = None,
    ) -> None:
        self.account = account
        self.base_delay_s = max(0.0, delay_ms / 1000.0)
        self.min_delay_s = min(1.0, self.base_delay_s) if self.base_delay_s > 0 else 0.0
        self.delay_s = self.base_delay_s
        self.max_flood_wait = max(0, max_flood_wait)
        self.status_cb = status_cb
        self._client: TelegramClient | None = None
        self._lock = asyncio.Lock()
        self._last_call = 0.0
        self._pause_until = 0.0
        self._ok_streak = 0
        self.fatal_error: str | None = None

    async def __aenter__(self) -> "TelethonChecker":
        log.info(
            "connecting Telethon session %s via %s",
            self.account.short_label,
            mask_proxy_label(self.account.proxy_url),
        )
        self._client = make_telegram_client(
            self.account.session_path,
            self.account.api_id,
            self.account.api_hash,
            self.account.proxy_url,
        )
        await self._client.connect()
        if not await self._client.is_user_authorized():
            await self._client.disconnect()
            self._client = None
            log.error("Telethon session %s is not authorized", self.account.short_label)
            raise TelethonFatalError(
                f"Сессия {self.account.phone} не авторизована. Переподключите аккаунт."
            )
        log.info("Telethon connected: %s", self.account.short_label)
        self._set_status(f"подключён ({self.account.short_label})")
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
                log.info("Telethon disconnected: %s", self.account.short_label)
            finally:
                self._client = None

    def _set_status(self, message: str) -> None:
        if self.status_cb is not None:
            self.status_cb(message)

    async def _sleep_interruptible(
        self,
        seconds: float,
        stop_event: asyncio.Event | None,
        countdown_prefix: str | None = None,
    ) -> bool:
        """Спит указанное число секунд с поддержкой досрочной остановки. Возвращает False если остановлено."""
        end = time.monotonic() + max(0.0, seconds)
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            remaining = end - time.monotonic()
            if remaining <= 0:
                return True
            if countdown_prefix:
                self._set_status(f"{countdown_prefix} {int(remaining + 0.99)}с…")
            await asyncio.sleep(min(0.5, remaining))

    async def _reconnect(self) -> None:
        if self._client is None:
            raise TelethonFatalError("Клиент Telethon не инициализирован.")
        if self._client.is_connected():
            await self._client.disconnect()
        await self._client.connect()

    async def check(
        self,
        username: str,
        stop_event: asyncio.Event | None = None,
    ) -> ApiCheckResult | None:
        """Проверяет юзернейм через Telegram API. Возвращает None при досрочной остановке."""
        if stop_event is not None and stop_event.is_set():
            return None
        if self.fatal_error:
            return ApiCheckResult(Status.ERROR, error=self.fatal_error)

        async with self._lock:
            if stop_event is not None and stop_event.is_set():
                return None
            if self.fatal_error:
                return ApiCheckResult(Status.ERROR, error=self.fatal_error)
            if self._client is None:
                return ApiCheckResult(Status.ERROR, error="API: клиент не подключён")

            now = time.monotonic()
            if self._pause_until > now:
                wait_left = self._pause_until - now
                if wait_left > self.max_flood_wait:
                    return ApiCheckResult(
                        Status.RATE_LIMITED,
                        error=f"Telegram API FloodWait (~{int(wait_left)}с)",
                    )
                if not await self._sleep_interruptible(
                    wait_left, stop_event, countdown_prefix="FloodWait пауза"
                ):
                    return None

            # Выдерживаем адаптивную паузу между запросами к MTProto.
            elapsed = time.monotonic() - self._last_call
            target_gap = self.delay_s + (random.uniform(0.0, 0.08) if self.delay_s > 0 else 0.0)
            if elapsed < target_gap:
                if not await self._sleep_interruptible(target_gap - elapsed, stop_event):
                    return None

            for attempt in range(1, 4):
                if stop_event is not None and stop_event.is_set():
                    return None
                self._set_status(f"проверяет @{username}…")
                self._last_call = time.monotonic()
                try:
                    if not self._client.is_connected():
                        await self._reconnect()
                    available = await self._client(CheckUsernameRequest(username=username))
                    self._ok_streak += 1
                    if self._ok_streak >= 20 and self.delay_s > self.min_delay_s:
                        self.delay_s = max(self.min_delay_s, self.delay_s * 0.85)
                        self._ok_streak = 0
                    if available:
                        self._set_status(f"@{username} свободен ✓")
                        return ApiCheckResult(
                            status=Status.FREE,
                            extra="API: подтверждён свободен",
                        )
                    self._set_status(f"@{username} недоступен (API)")
                    return ApiCheckResult(
                        status=Status.RESERVED,
                        kind="зарезервирован",
                        extra="Недоступен в Telegram API (checkUsername=False)",
                        title="занят/недоступен в Telegram (API)",
                    )

                except errors.UsernameInvalidError:
                    self._set_status(f"@{username} — Некорректное имя")
                    return ApiCheckResult(
                        status=Status.RESERVED,
                        kind="некорректное имя",
                        extra="Некорректное имя (занят/заблокирован Telegram)",
                        title="занят Telegram (Некорректное имя)",
                    )

                except (errors.UsernameOccupiedError, errors.UsernameNotModifiedError):
                    self._set_status(f"@{username} занят (API)")
                    return ApiCheckResult(
                        status=Status.TAKEN,
                        kind="account",
                        extra="Занят в Telegram (API)",
                        title="занят в Telegram (API)",
                    )

                except errors.UsernamePurchaseAvailableError:
                    self._set_status(f"@{username} продаётся (API)")
                    return ApiCheckResult(
                        status=Status.MARKET,
                        kind="Available (API)",
                        extra="Доступен к покупке на Fragment (API)",
                        title="на площадке Fragment",
                    )

                except errors.FloodError as exc:
                    wait_s = max(1, int(getattr(exc, "seconds", 5) or 5))
                    # Антифрод сработал — увеличиваем паузу, затем плавно ускоримся на успехах.
                    self._ok_streak = 0
                    self.delay_s = min(3.5, max(1.5, self.delay_s * 2.0))
                    log.warning(
                        "@%s Telethon %s wait=%ds (max=%ds), new delay=%.2fs, attempt=%d/3",
                        username, exc.__class__.__name__, wait_s, self.max_flood_wait, self.delay_s, attempt,
                    )
                    if wait_s <= self.max_flood_wait and attempt < 3:
                        self._pause_until = time.monotonic() + wait_s
                        ok = await self._sleep_interruptible(
                            wait_s + 1.0,
                            stop_event,
                            countdown_prefix="FloodWait пауза",
                        )
                        if not ok:
                            return None
                        continue
                    self._pause_until = time.monotonic() + min(wait_s, 300)
                    self.fatal_error = (
                        f"Telegram API FloodWait {wait_s}с (лимит аккаунта исчерпан — "
                        "сделайте паузу или смените сессию)"
                    )
                    log.error("Telethon fatal FloodWait %ds on @%s", wait_s, username)
                    self._set_status(f"FloodWait {wait_s}с (превышен лимит ожидания)")
                    return ApiCheckResult(
                        Status.RATE_LIMITED,
                        error=f"Telegram API FloodWait {wait_s}с",
                    )

                except (
                    errors.AuthKeyUnregisteredError,
                    errors.SessionRevokedError,
                    errors.SessionExpiredError,
                    errors.UserDeactivatedBanError,
                    errors.UserDeactivatedError,
                ) as exc:
                    self.fatal_error = f"Сессия Telethon недействительна: {exc.__class__.__name__}"
                    log.error("Telethon fatal session error on @%s: %s", username, exc.__class__.__name__)
                    self._set_status(self.fatal_error)
                    return ApiCheckResult(Status.ERROR, error=self.fatal_error)

                except errors.RPCError as exc:
                    log.warning("@%s Telethon RPCError: %s: %s", username, exc.__class__.__name__, exc)
                    return ApiCheckResult(
                        Status.ERROR,
                        error=f"API {exc.__class__.__name__}",
                    )

                except (OSError, ConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
                    log.warning(
                        "@%s Telethon transport error (%s), attempt=%d/3: %s",
                        username, exc.__class__.__name__, attempt, exc,
                    )
                    if attempt < 3:
                        self._set_status("переподключение API…")
                        try:
                            await self._reconnect()
                            continue
                        except Exception as re_exc:
                            log.warning("Telethon reconnect failed: %s: %s", re_exc.__class__.__name__, re_exc)
                    return ApiCheckResult(
                        Status.ERROR,
                        error=f"API сеть: {exc.__class__.__name__}",
                    )

            return ApiCheckResult(Status.ERROR, error="API: превышены повторы")
