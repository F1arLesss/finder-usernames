"""Терминальный интерфейс: панель запуска, живое табло поиска и итоговые сводки."""

from __future__ import annotations

import time
from collections import Counter, deque

from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from .checker import Result, Status

STYLE = {
    Status.FREE: "bold bright_green",
    Status.RESERVED: "bold bright_red",
    Status.MARKET: "cyan",
    Status.TAKEN: "red",
    Status.ONCHAIN: "magenta",
    Status.INVALID: "grey50",
    Status.RATE_LIMITED: "yellow",
    Status.ERROR: "yellow",
}

LABEL = {
    Status.FREE: "СВОБОДЕН",
    Status.RESERVED: "НЕКОРР. ИМЯ",
    Status.MARKET: "ПРОДАЖА",
    Status.TAKEN: "ЗАНЯТ",
    Status.ONCHAIN: "БЛОКЧЕЙН",
    Status.INVALID: "НЕВАЛИДНЫЙ",
    Status.RATE_LIMITED: "ЛИМИТ",
    Status.ERROR: "ОШИБКА",
}

ICON = {
    Status.FREE: "✓",
    Status.RESERVED: "⊘",
    Status.MARKET: "◇",
    Status.TAKEN: "✕",
    Status.ONCHAIN: "◆",
    Status.INVALID: "·",
    Status.RATE_LIMITED: "!",
    Status.ERROR: "!",
}


def fmt_num(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def fmt_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def progress_bar(current: int, total: int | None, width: int = 16) -> Text:
    text = Text()
    if not total or total <= 0:
        text.append("•" * 3, style="cyan")
        return text
    ratio = min(max(current / total, 0.0), 1.0)
    filled = int(round(ratio * width))
    text.append("█" * filled, style="bright_green")
    text.append("░" * (width - filled), style="grey30")
    text.append(f" {int(ratio * 100)}%", style="bold white")
    return text


def score_text(score: int | None) -> Text:
    if score is None:
        return Text("—", style="grey50")
    if score >= 80:
        return Text(f"★ {score}", style="bold bright_green")
    if score >= 65:
        return Text(str(score), style="bold green")
    if score >= 50:
        return Text(str(score), style="bold yellow")
    return Text(str(score), style="grey62")


def _describe_reason(result: Result) -> str:
    if result.status is Status.FREE:
        if result.api_checked:
            return "Свободен (подтверждён Telegram API)"
        if len(result.username) == 4:
            return "Свободен в блокчейне (4 симв.)"
        return "Свободен по t.me + Fragment"
    if result.status is Status.RESERVED:
        return result.extra or "Некорректное имя (занят Telegram)"
    if result.status is Status.MARKET:
        return f"На продаже Fragment ({result.kind})" if result.kind else "Выставлен на Fragment"
    if result.status is Status.ONCHAIN:
        return f"Занят в блокчейне ({result.kind or 'TON'})"
    if result.status is Status.TAKEN:
        kind_map = {
            "user": "пользователь",
            "channel": "канал",
            "group": "группа",
            "bot": "бот",
            "account": "подтверждён API",
        }
        kind_lbl = kind_map.get(result.kind or "", result.kind or "")
        return f"Занят в Telegram ({kind_lbl})" if kind_lbl else "Занят в Telegram"
    if result.status is Status.RATE_LIMITED:
        return result.error or "Ограничение частоты (429 / FloodWait)"
    return result.error or result.extra or "Ошибка проверки"


def _verification_badges(result: Result, use_fragment: bool) -> Text:
    text = Text()
    if len(result.username) == 4:
        text.append("TON ✓", style="magenta")
        return text
    text.append("t.me ✓", style="cyan")
    if use_fragment:
        text.append("  TON ✓", style="magenta")
    if result.api_checked:
        text.append("  API ✓", style="bright_green")
    return text


class Dashboard:
    """Живое табло поиска с воронкой отсева, таблицей находок и лентой API."""

    def __init__(
        self,
        console: Console,
        total: int | None = None,
        target: int | None = None,
        mode: str = "mixed",
        lengths: tuple[int, ...] = (5, 6),
        min_score: int = 50,
        api_label: str = "выкл",
        use_fragment: bool = True,
        max_rows: int = 12,
    ) -> None:
        self.console = console
        self.total = total
        self.target = target
        self.mode = mode
        self.lengths = lengths
        self.min_score = min_score
        self.api_label = api_label
        self.use_fragment = use_fragment
        self.counts: Counter[Status] = Counter()
        self.rows: deque[Result] = deque(maxlen=max_rows)
        self.found: list[Result] = []
        self.recent_feed: deque[Result] = deque(maxlen=4)
        self.started = time.monotonic()
        self.checked = 0
        self._recent_times: deque[float] = deque()
        self._rate_window = 5.0
        self.api_calls = 0
        self.api_status = "ожидание кандидатов…" if api_label != "выкл" else "отключён"
        self.fragment_slow = False
        self.retry_queued = 0

    # ------------------------- учёт ------------------------- #
    def set_api_status(self, message: str) -> None:
        self.api_status = message

    def set_fragment_slow(self, is_slow: bool) -> None:
        self.fragment_slow = is_slow

    def set_retry_queued(self, count: int) -> None:
        self.retry_queued = max(0, count)

    def record_retry_queued(self, result: Result, queue_len: int) -> None:
        """Показывает временную ошибку в ленте и счётчике повторов без сохранения в итоговую статистику."""
        self.retry_queued = max(0, queue_len)
        self.recent_feed.appendleft(result)

    def add(self, result: Result) -> None:
        now = time.monotonic()
        self._recent_times.append(now)
        cutoff = now - self._rate_window
        while self._recent_times and self._recent_times[0] < cutoff:
            self._recent_times.popleft()
        self.counts[result.status] += 1
        self.checked += 1
        if result.api_checked:
            self.api_calls += 1
        self.recent_feed.appendleft(result)
        if result.status is Status.FREE:
            self.rows.appendleft(result)
            self.found.append(result)

    @property
    def done(self) -> int:
        return self.checked

    @property
    def free_count(self) -> int:
        return self.counts.get(Status.FREE, 0)

    @property
    def rate(self) -> float:
        now = time.monotonic()
        cutoff = now - self._rate_window
        while self._recent_times and self._recent_times[0] < cutoff:
            self._recent_times.popleft()
        window = min(self._rate_window, max(now - self.started, 0.2))
        return len(self._recent_times) / window

    # ------------------------- рендер ------------------------ #
    def _top_grid(self) -> Table:
        grid = Table.grid(expand=True)
        grid.add_column(ratio=1)
        grid.add_column(justify="right")

        lens_str = ",".join(str(x) for x in self.lengths)
        left1 = Text()
        left1.append("Режим: ", style="grey62")
        left1.append(self.mode, style="bold white")
        left1.append("  ·  Длина: ", style="grey62")
        left1.append(lens_str, style="bold white")
        if self.mode == "random":
            left1.append("  ·  ", style="grey62")
            left1.append("без условий", style="bold yellow")
        else:
            left1.append("  ·  Балл от ", style="grey62")
            left1.append(str(self.min_score), style="bold yellow")

        elapsed = fmt_duration(time.monotonic() - self.started)
        right1 = Text()
        right1.append("Проверено ", style="grey62")
        right1.append(fmt_num(self.done), style="bold cyan")
        right1.append("  ·  ", style="grey42")
        right1.append(f"{self.rate:0.1f}/с", style="green")
        right1.append("  ·  ", style="grey42")
        right1.append(elapsed, style="grey70")

        left2 = Text()
        left2.append("Цепочка: ", style="grey62")
        left2.append("t.me", style="cyan")
        if self.use_fragment:
            left2.append(" → ", style="grey50")
            left2.append("Fragment", style="magenta")
        left2.append(" → ", style="grey50")
        if self.api_label != "выкл":
            left2.append(f"Telethon API ({self.api_label})", style="bold bright_green")
        else:
            left2.append("Telethon API выкл", style="yellow")

        right2 = Text()
        if self.target and self.target > 0:
            right2.append("Найдено: ", style="bold white")
            right2.append(f"{fmt_num(self.free_count)} / {fmt_num(self.target)}  ", style="bold bright_green")
            right2.append_text(progress_bar(self.free_count, self.target, width=14))
        else:
            right2.append("Найдено свободных: ", style="bold white")
            right2.append(fmt_num(self.free_count), style="bold bright_green")

        grid.add_row(left1, right1)
        grid.add_row(left2, right2)
        return grid

    def _funnel_block(self) -> Group:
        grid = Table.grid(expand=True, padding=(0, 2))
        grid.add_column(ratio=1)
        grid.add_column(ratio=1)
        grid.add_column(ratio=1)

        free_c = self.counts.get(Status.FREE, 0)
        res_c = self.counts.get(Status.RESERVED, 0)
        taken_c = self.counts.get(Status.TAKEN, 0)
        onchain_c = self.counts.get(Status.ONCHAIN, 0)
        market_c = self.counts.get(Status.MARKET, 0)
        err_c = self.counts.get(Status.ERROR, 0) + self.counts.get(Status.RATE_LIMITED, 0)

        def pill(icon: str, label: str, val: int, style: str) -> Text:
            t = Text()
            t.append(f"{icon} ", style=style)
            t.append(f"{label}: ", style="grey70")
            t.append(fmt_num(val), style=style if val else "grey50")
            return t

        grid.add_row(
            pill("✓", "Свободны", free_c, "bold bright_green"),
            pill("⊘", "Некорр. имя (API)", res_c, "bold bright_red"),
            pill("✕", "Заняты (t.me)", taken_c, "red"),
        )
        grid.add_row(
            pill("◆", "Блокчейн TON", onchain_c, "magenta"),
            pill("◇", "На продаже", market_c, "cyan"),
            pill("!", "Ошибки / лимит", err_c, "yellow"),
        )

        api_line = Text()
        api_line.append("Telegram API: ", style="grey62")
        api_style = "yellow" if "FloodWait" in self.api_status or "пауза" in self.api_status else "cyan"
        api_line.append(self.api_status, style=api_style)
        if self.api_calls:
            api_line.append(f"   (проверено через API: {fmt_num(self.api_calls)})", style="grey50")

        if self.fragment_slow or self.retry_queued:
            msg = "Fragment: замедление до 1/с (ошибка — ждём восстановления)"
            if self.retry_queued:
                msg += f" · в очереди на повтор: {self.retry_queued}"
            frag_line = Text(msg, style="bold yellow")
            return Group(grid, api_line, frag_line)

        return Group(grid, api_line)

    def _table(self) -> Table:
        wide = (self.console.size.width or 100) >= 92
        table = Table(
            box=box.SIMPLE_HEAD,
            pad_edge=False,
            show_header=True,
            header_style="bold grey70",
            expand=True,
        )
        table.add_column("№", justify="right", width=3, style="grey50", no_wrap=True)
        table.add_column("Свободный ник", style="bold bright_green", no_wrap=True)
        table.add_column("Балл", justify="right", width=6, no_wrap=True)
        table.add_column("Проверка", no_wrap=True)
        if wide:
            table.add_column("Причины оценки", overflow="ellipsis", no_wrap=True, style="grey62")

        if not self.rows:
            empties = ["", "[grey50]Ищем ники, подтверждённые во всех источниках…[/]", "", ""]
            if wide:
                empties.append("")
            table.add_row(*empties)
            return table

        total_found = len(self.found)
        for idx, result in enumerate(self.rows):
            num = str(total_found - idx)
            tags = ", ".join(result.tags) if result.tags else "—"
            row: list[object] = [
                num,
                "@" + result.username,
                score_text(result.score),
                _verification_badges(result, self.use_fragment),
            ]
            if wide:
                row.append(tags)
            table.add_row(*row)
        return table

    def _feed_block(self) -> Table:
        feed = Table.grid(expand=True)
        feed.add_column(width=2)
        feed.add_column(width=18, no_wrap=True)
        feed.add_column(ratio=1, overflow="ellipsis", no_wrap=True)

        if not self.recent_feed:
            feed.add_row("·", "[grey50]ожидание…[/]", "")
            return feed

        for item in self.recent_feed:
            st = STYLE.get(item.status, "white")
            ic = ICON.get(item.status, "·")
            feed.add_row(
                Text(ic, style=st),
                Text("@" + item.username, style=st),
                Text(_describe_reason(item), style="grey70" if item.status is Status.TAKEN else st),
            )
        return feed

    def __rich__(self) -> Panel:
        inner = Group(
            self._top_grid(),
            Rule(style="grey27"),
            self._funnel_block(),
            Rule(style="grey27"),
            self._table(),
            Rule(style="grey27", title="[grey50]Последние проверки[/]"),
            self._feed_block(),
        )
        return Panel(
            inner,
            title="[bold bright_cyan]tgfree[/] [grey62]· Поиск свободных юзернеймов[/]",
            subtitle="[grey62]Остановить поиск: [bold white]Q[/] / [bold white]Esc[/] / [bold white]Ctrl+C[/][/]",
            border_style="cyan",
            box=box.ROUNDED,
            padding=(0, 1),
        )


class RecheckDashboard:
    """Живое табло перепроверки ранее найденных FREE-ников через Telegram API."""

    def __init__(self, console: Console, total: int, api_label: str) -> None:
        self.console = console
        self.total = total
        self.api_label = api_label
        self.counts: Counter[Status] = Counter()
        self.checked = 0
        self.started = time.monotonic()
        self.api_status = f"подключён ({api_label})"
        self.recent_feed: deque[Result] = deque(maxlen=8)
        self.confirmed_free: list[Result] = []
        self.rejected: list[Result] = []

    def set_api_status(self, message: str) -> None:
        self.api_status = message

    def add(self, result: Result) -> None:
        self.counts[result.status] += 1
        self.checked += 1
        self.recent_feed.appendleft(result)
        if result.status is Status.FREE:
            self.confirmed_free.append(result)
        elif result.status in (Status.RESERVED, Status.TAKEN, Status.MARKET, Status.ONCHAIN):
            self.rejected.append(result)

    def __rich__(self) -> Panel:
        header = Table.grid(expand=True)
        header.add_column(ratio=1)
        header.add_column(justify="right")

        left = Text()
        left.append("Аккаунт: ", style="grey62")
        left.append(self.api_label, style="bold bright_green")
        left.append("   Статус: ", style="grey62")
        left.append(self.api_status, style="cyan")

        elapsed = fmt_duration(time.monotonic() - self.started)
        right = Text()
        right.append(f"{fmt_num(self.checked)} / {fmt_num(self.total)}  ", style="bold cyan")
        right.append_text(progress_bar(self.checked, self.total, width=16))
        right.append(f"  · {elapsed}", style="grey70")
        header.add_row(left, right)

        stats = Table.grid(expand=True, padding=(0, 2))
        stats.add_column(ratio=1)
        stats.add_column(ratio=1)
        stats.add_column(ratio=1)
        stats.add_column(ratio=1)
        stats.add_row(
            Text(f"✓ Свободен: {self.counts[Status.FREE]}", style="bold bright_green"),
            Text(f"⊘ Некорр. имя: {self.counts[Status.RESERVED]}", style="bold bright_red"),
            Text(f"✕ Занят: {self.counts[Status.TAKEN]}", style="red"),
            Text(f"◇ Продажа/ошибка: {self.counts[Status.MARKET] + self.counts[Status.ERROR]}", style="yellow"),
        )

        feed = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True, header_style="bold grey70")
        feed.add_column("", width=2, no_wrap=True)
        feed.add_column("Юзернейм", width=20, no_wrap=True)
        feed.add_column("Статус", width=15, no_wrap=True)
        feed.add_column("Вердикт Telegram API", overflow="ellipsis", no_wrap=True)

        if not self.recent_feed:
            feed.add_row("·", "[grey50]подготовка…[/]", "", "")
        else:
            for item in self.recent_feed:
                st = STYLE.get(item.status, "white")
                feed.add_row(
                    Text(ICON.get(item.status, "·"), style=st),
                    Text("@" + item.username, style=st),
                    Text(LABEL.get(item.status, item.status.value), style=st),
                    Text(_describe_reason(item), style="grey74"),
                )

        inner = Group(header, Rule(style="grey27"), stats, Rule(style="grey27"), feed)
        return Panel(
            inner,
            title="[bold bright_cyan]tgfree[/] [grey62]· Перепроверка FREE через Telethon API[/]",
            subtitle="[grey62]Остановить: [bold white]Q[/] / [bold white]Esc[/] / [bold white]Ctrl+C[/][/]",
            border_style="cyan",
            box=box.ROUNDED,
            padding=(0, 1),
        )


def print_summary(
    console: Console,
    dashboard: Dashboard,
    storage,
    notifier,
    considered: int,
) -> None:
    counts = dashboard.counts
    console.print()

    if dashboard.found:
        table = Table(
            box=box.ROUNDED,
            border_style="green",
            title=f"[bold bright_green]Найдено свободных ников: {len(dashboard.found)}[/]",
            expand=False,
        )
        table.add_column("№", justify="right", style="grey50")
        table.add_column("Юзернейм", style="bold bright_green")
        table.add_column("Балл", justify="right")
        table.add_column("Подтверждение")
        table.add_column("Теги", style="grey70")

        for idx, result in enumerate(dashboard.found, start=1):
            table.add_row(
                str(idx),
                f"@{result.username}",
                score_text(result.score),
                _verification_badges(result, dashboard.use_fragment),
                ", ".join(result.tags) if result.tags else "—",
            )
        console.print(table)
        console.print(f"  [grey62]Сохранено в:[/] [bold]{storage.free_path}[/]")
    else:
        console.print(
            Panel(
                "[yellow]Свободных ников за этот запуск не найдено.[/]",
                border_style="yellow",
                padding=(0, 2),
            )
        )

    if notifier.enabled:
        console.print(
            f"  [grey62]Журнал оценок (балл >= {notifier.min_score}):[/] {notifier.path}"
        )

    stats = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="bold grey62")
    stats.add_column("Статус", style="grey70")
    stats.add_column("Количество", justify="right")
    for status in (
        Status.FREE,
        Status.RESERVED,
        Status.TAKEN,
        Status.ONCHAIN,
        Status.MARKET,
        Status.ERROR,
        Status.RATE_LIMITED,
    ):
        if counts.get(status):
            stats.add_row(
                f"[{STYLE[status]}]{ICON[status]} {LABEL[status]}[/]",
                f"[{STYLE[status]}]{fmt_num(counts[status])}[/]",
            )
    stats.add_row("Прошли скоринг", fmt_num(considered))
    stats.add_row("Проверено в сети", fmt_num(dashboard.done))
    stats.add_row("Затрачено времени", fmt_duration(time.monotonic() - dashboard.started))
    console.print(stats)


def print_recheck_summary(
    console: Console,
    dashboard: RecheckDashboard,
    total_free_left: int,
    storage,
) -> None:
    console.print()
    counts = dashboard.counts
    lines = [
        f"[bold bright_green]✓ Подтверждено свободными:[/] [bold]{counts[Status.FREE]}[/]",
        f"[bold bright_red]⊘ Отсеяно «Некорректное имя» (API):[/] [bold]{counts[Status.RESERVED]}[/]",
        f"[red]✕ Заняты другими (API):[/] [bold]{counts[Status.TAKEN]}[/]",
        f"[cyan]◇ Продаются на Fragment:[/] [bold]{counts[Status.MARKET]}[/]",
        f"[yellow]! Ошибки / лимит:[/] [bold]{counts[Status.ERROR] + counts[Status.RATE_LIMITED]}[/]",
        "",
        f"[grey70]Файл [bold]{storage.free_path}[/] обновлён. Осталось в списке FREE: [bold]{total_free_left}[/][/]",
    ]
    console.print(
        Panel(
            "\n".join(lines),
            title="[bold cyan]Итоги перепроверки через Telegram API[/]",
            border_style="cyan",
            box=box.ROUNDED,
            padding=(0, 2),
        )
    )


def print_manual_results(
    console: Console,
    results: list[Result],
    use_fragment: bool,
    use_api: bool,
) -> None:
    table = Table(
        box=box.ROUNDED,
        border_style="cyan",
        title="[bold cyan]Результат проверки ников[/]",
        expand=True,
    )
    table.add_column("Юзернейм", style="bold", no_wrap=True)
    table.add_column("Итог", no_wrap=True)
    table.add_column("Балл", justify="right", no_wrap=True)
    table.add_column("Источники", no_wrap=True)
    table.add_column("Детали", overflow="fold")

    for res in results:
        st = STYLE.get(res.status, "white")
        src_parts = ["t.me"]
        if use_fragment and len(res.username) >= 4:
            src_parts.append("Fragment")
        if res.api_checked and use_api:
            src_parts.append("API")
        table.add_row(
            Text("@" + res.username, style=st),
            Text(f"{ICON.get(res.status, '·')} {LABEL.get(res.status, res.status.value)}", style=st),
            score_text(res.score),
            " + ".join(src_parts),
            _describe_reason(res),
        )
    console.print(table)
