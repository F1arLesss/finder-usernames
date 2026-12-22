"""Интерактивное меню — для запуска без аргументов (двойной клик по tgfree.cmd)."""

from __future__ import annotations

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.prompt import IntPrompt, Prompt
from rich.table import Table
from rich.text import Text

from .checker import Status
from .cli import console
from .ui import ICON, LABEL, STYLE, fmt_num, score_text

MODE_CHOICES = {
    "1": ("phonetic", "фонетика CVCVC / VCVCV / CVCCV", "lumen, rokel, avako"),
    "2": ("patterns", "палиндромы, ритм-маски, цифры", "aboba, rotar, v1000"),
    "3": ("dictionary", "словарь words.txt + аффиксы", "novaton, devhub, myecho"),
    "4": ("mixed", "смешанный — все виды случайно", "всё перечисленное"),
    "5": ("random", "полный рандом без условий", "x9kqp, zqwvt, a3b9z"),
}


def _ask_len(default: str = "5-6") -> str:
    value = Prompt.ask(
        "  Длина ника (5 | 6 | 5-6 | 5,7 | 4 — только Fragment)",
        default=default,
        console=console,
    )
    return value.strip() or default


def _ask_yes(prompt: str, default: bool = True) -> bool:
    suffix = "[+/-]" if default else "[-/+]"
    value = Prompt.ask(
        f"  {prompt} {suffix}",
        default="+" if default else "-",
        console=console,
    ).strip().lower()
    if value.startswith("-"):
        return False
    return value.startswith(("+", "д", "y", "1", "t"))


def _ask_int(prompt: str, default: int) -> int:
    try:
        return IntPrompt.ask(f"  {prompt}", default=default, console=console)
    except (ValueError, TypeError):
        return default


def show_menu(storage=None, account=None, config: dict | None = None) -> str:
    console.print()

    header = Text()
    header.append("tgfree", style="bold bright_cyan")
    header.append(" — умный поиск свободных юзернеймов Telegram\n", style="bold white")
    header.append("Цепочка проверки: ", style="grey62")
    header.append("t.me", style="cyan")
    header.append(" → ", style="grey50")
    header.append("Fragment (TON)", style="magenta")
    header.append(" → ", style="grey50")
    header.append("Telethon API", style="bright_green")
    header.append(" (отсеивает «Некорректное имя»)", style="grey62")

    status_grid = Table.grid(padding=(0, 2))
    status_grid.add_column(style="grey62", no_wrap=True)
    status_grid.add_column()

    if account is not None:
        status_grid.add_row(
            "Аккаунт API:",
            Text(f"● Подключён: {account.label}", style="bold bright_green"),
        )
    else:
        status_grid.add_row(
            "Аккаунт API:",
            Text("○ Не подключён (проверка без Telegram API)", style="yellow"),
        )

    if config is not None:
        proxy_val = str(config.get("proxy") or "direct")
        proxy_lbl = "напрямую (direct)" if proxy_val.lower() in ("", "direct", "none", "off") else proxy_val
        status_grid.add_row("Прокси t.me:", Text(proxy_lbl, style="cyan"))

    unverified_free = 0
    if storage is not None:
        stats = storage.stats()
        total_checked = sum(stats.values())
        verified_free, unverified_free = storage.free_breakdown()
        free_total = stats.get(Status.FREE.value, 0)
        db_text = Text()
        db_text.append(f"проверено {fmt_num(total_checked)}", style="white")
        db_text.append("  ·  ", style="grey42")
        db_text.append(f"свободных {fmt_num(free_total)}", style="bold bright_green")
        if free_total:
            db_text.append(f" (подтв. API: {fmt_num(verified_free)})", style="grey62")
        status_grid.add_row("База:", db_text)

    menu_table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 1))
    menu_table.add_column(width=4, justify="right", style="bold cyan")
    menu_table.add_column(style="bold white", no_wrap=True)
    menu_table.add_column(style="grey62")

    menu_table.add_row("1", "Найти свободные ники", "генератор + t.me + Fragment + Telethon API")
    menu_table.add_row("2", "Перепроверить FREE через API", "убрать «Некорректное имя» из старых результатов")
    menu_table.add_row("3", "Проверить ники вручную", "один ник, список или текстовый файл")
    menu_table.add_row("4", "Статистика и находки", "сводка по базе и последние FREE")
    menu_table.add_row("5", "Выгрузить результаты", "экспорт в TXT или CSV")
    menu_table.add_row("6", "Подключить / сменить аккаунт", "войти в другую сессию Telethon по номеру")
    menu_table.add_row("0", "Выход", "")

    blocks: list[object] = [header, Text(), status_grid, Text(), menu_table]
    if unverified_free > 0:
        blocks.append(Text())
        blocks.append(
            Text(
                f"! В базе {fmt_num(unverified_free)} FREE-ников без проверки Telethon API — выберите пункт 2 для очистки.",
                style="yellow",
            )
        )

    console.print(
        Panel(
            Group(*blocks),
            border_style="cyan",
            box=box.ROUNDED,
            padding=(1, 2),
        )
    )
    return Prompt.ask("Выберите пункт", default="1", console=console).strip()


def menu_search(config: dict) -> list[str]:
    """Собирает аргументы команды search из ответов пользователя."""
    console.print("\n[bold cyan]Настройка поиска[/]\n")

    table = Table(box=box.ROUNDED, border_style="grey35", show_header=True, header_style="bold grey70")
    table.add_column("№", justify="right", style="bold cyan")
    table.add_column("Режим", style="bold white")
    table.add_column("Описание", style="grey74")
    table.add_column("Примеры", style="green")
    for key, (mode_name, title, examples) in MODE_CHOICES.items():
        table.add_row(key, mode_name, title, examples)
    console.print(table)
    console.print()

    mode_key = Prompt.ask("  Выберите режим", default="4", console=console).strip()
    mode = MODE_CHOICES.get(mode_key, MODE_CHOICES["4"])[0]

    length = _ask_len(str(config.get("default_len", "5-6")))
    extra_flags: list[str] = []
    if mode == "random":
        console.print("  [grey62]Режим random: фильтры чистоты и порог балла отключены.[/]")
        min_score = 0
        extra_flags.append(
            "--digits" if _ask_yes("Использовать цифры (0-9)?", default=True) else "--no-digits"
        )
        extra_flags.append(
            "--underscore" if _ask_yes("Использовать подчёркивание (_)?", default=False) else "--no-underscore"
        )
    else:
        min_score = _ask_int("Минимальный балл красоты", int(config.get("min_score", 50)))
    target = _ask_int("Сколько свободных ников найти (0 = без лимита)", int(config.get("target", 10)))

    argv = [
        "search",
        "--mode", mode,
        "--len", length,
        "--min-score", str(min_score),
        "--target", str(target),
        *extra_flags,
    ]
    if _ask_yes("Показывать Windows-уведомления при находке FREE?", bool(config.get("notify_toast", True))):
        argv.append("--toast")
    else:
        argv.append("--no-toast")
    return argv


def menu_recheck(storage) -> list[str]:
    console.print("\n[bold cyan]Перепроверка FREE-ников через Telegram API[/]\n")
    verified, unverified = storage.free_breakdown()
    console.print(f"  Подтверждены API: [bold green]{fmt_num(verified)}[/]")
    console.print(f"  Не проверены API: [bold yellow]{fmt_num(unverified)}[/]\n")

    argv = ["recheck"]
    if unverified == 0 and verified > 0:
        if _ask_yes("Все FREE уже проверялись API. Перепроверить их заново?", default=False):
            argv.append("--all")
        else:
            return []
    elif verified > 0:
        if _ask_yes("Перепроверить только ещё не проверенные API?", default=True):
            pass
        else:
            argv.append("--all")

    if _ask_yes("Также перепроверить их в блокчейне Fragment?", default=False):
        argv.append("--with-fragment")
    return argv


def menu_check_manual() -> list[str]:
    console.print("\n[bold cyan]Ручная проверка ников[/]")
    console.print(
        "  [grey62]Введите ники через пробел/запятую (напр. [bold]@osama, @rocco[/bold]) "
        "или путь к .txt файлу.[/]\n"
    )
    raw = Prompt.ask("  Ники или путь к файлу", console=console).strip()
    if not raw:
        return []
    from pathlib import Path

    candidate = Path(raw.strip('"').strip("'"))
    if candidate.exists() and candidate.is_file():
        return ["check", "--file", str(candidate)]

    parts = [p.strip() for p in raw.replace(",", " ").split() if p.strip()]
    if not parts:
        return []
    return ["check", *parts]


def menu_show(storage) -> list[str]:
    stats = storage.stats()
    console.print("\n[bold cyan]Статистика базы результатов[/]\n")
    if not any(stats.values()):
        console.print("  [yellow]Пока ничего не проверялось.[/]")
        console.print("  Запустите пункт 1, чтобы начать поиск.\n")
        return []

    stat_table = Table(box=box.ROUNDED, border_style="grey35", show_header=True, header_style="bold grey70")
    stat_table.add_column("Статус")
    stat_table.add_column("Количество", justify="right")
    for status in Status:
        count = stats.get(status.value, 0)
        if count:
            st = STYLE.get(status, "white")
            stat_table.add_row(
                f"[{st}]{ICON.get(status, '·')} {LABEL.get(status, status.value)} ({status.value})[/]",
                f"[{st}]{fmt_num(count)}[/]",
            )
    console.print(stat_table)

    verified_free, unverified_free = storage.free_breakdown()
    console.print(
        f"\n  [grey62]FREE (длина >= 5):[/] [bold green]{fmt_num(verified_free)}[/] подтв. API  ·  "
        f"[yellow]{fmt_num(unverified_free)}[/] без API-проверки"
    )

    recent = storage.recent_free(limit=15)
    if recent:
        console.print()
        free_table = Table(
            box=box.ROUNDED,
            border_style="green",
            title=f"[bold green]Последние свободные ники[/] [grey62]({storage.free_path})[/]",
        )
        free_table.add_column("Юзернейм", style="bold bright_green")
        free_table.add_column("Балл", justify="right")
        free_table.add_column("Telegram API")
        free_table.add_column("Теги", style="grey62")
        for uname, score, api_ok, tags in recent:
            api_badge = (
                Text("✓ подтверждён", style="bright_green")
                if api_ok
                else Text("не проверен", style="yellow")
            )
            free_table.add_row(
                f"@{uname}",
                score_text(score),
                api_badge,
                tags.replace(",", ", ") if tags else "—",
            )
        console.print(free_table)
    console.print()
    return []


def menu_export(storage) -> list[str]:
    console.print("\n[bold cyan]Выгрузка результатов[/]\n")
    status = Prompt.ask(
        "  Что выгружать: free | reserved | market | taken | onchain | all",
        default="free",
        console=console,
    ).strip().lower()
    fmt = Prompt.ask(
        "  Формат: txt | csv",
        default="csv",
        console=console,
    ).strip().lower()
    if fmt not in ("txt", "csv"):
        fmt = "csv"

    argv = ["export", "--format", fmt]
    if status in ("free", "reserved", "market", "taken", "onchain", "invalid", "error"):
        argv += ["--status", status]
    return argv
