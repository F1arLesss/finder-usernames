"""CLI: поиск «красивых» свободных ников с проверкой t.me, Fragment и Telegram API (Telethon)."""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import tomllib
from collections import Counter, deque
from pathlib import Path

from rich.console import Console
from rich.live import Live
from rich.panel import Panel

from . import beauty
from .beauty import Filters
from .checker import Checker, Result, Status, normalize
from .fragment import CATEGORY_FREE, CATEGORY_MARKET, CATEGORY_OWNED, FragmentChecker, FragmentResult
from .logger import get_logger, setup_logger
from .net import AdaptiveLimiter, ProxyError, format_proxy_summary, make_client_pool, preflight, preflight_fragment
from .notify import Notifier
from .pacer import AdaptivePacer
from .scoring import Scorer
from .storage import Storage
from .telegram_api import (
    ApiCheckResult,
    ConnectedAccount,
    TelethonChecker,
    TelethonFatalError,
    connect_session_interactive,
    load_telethon_settings,
    try_load_existing_account,
)
from .ui import (
    Dashboard,
    RecheckDashboard,
    print_manual_results,
    print_recheck_summary,
    print_summary,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = {
    "proxy": "direct",
    "fragment_proxy": "direct",
    "concurrency": 20,
    "fragment_concurrency": 4,
    "timeout": 15.0,
    "delay_ms": 15,
    "fragment_delay_ms": 220,
    "retries": 3,
    "default_len": "5-6",
    "check_fragment": True,
    "target": 10,
    "generation_mode": "mixed",
    "min_score": 50,
    "words_file": "words.txt",
    "notify": True,
    "notify_toast": True,
    "fragment_available_is_free": False,
    "telethon_enabled": True,
    "api_id": 0,
    "api_hash": "",
    "phone": "",
    "sessions_dir": "sessions",
    "telethon_proxy": "same",
    "telethon_delay_ms": 1500,
    "telethon_max_flood_wait": 60,
}

MODES = ("phonetic", "patterns", "dictionary", "mixed", "random")
MODE_TITLES = {
    "phonetic": "фонетический (CVCVC/VCVCV/CVCCV)",
    "patterns": "паттерны (палиндромы, ритм-маски, цифры)",
    "dictionary": "словарь + тренды (words.txt)",
    "mixed": "смешанный (все виды случайно)",
    "random": "полный рандом (без условий и порога балла)",
}


def _enable_utf8() -> None:
    """Windows-консоль по умолчанию cp1251 — переключаем на UTF-8, иначе рамки падают."""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_enable_utf8()

console = Console(highlight=False)
log = get_logger("cli")


# --------------------------------------------------------------------------- #
# конфиг и аргументы
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    path = ROOT / "config.toml"
    example = ROOT / "config.example.toml"
    if not path.exists() and example.exists():
        try:
            path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass
    config = dict(DEFAULT_CONFIG)
    if path.exists():
        try:
            with path.open("rb") as handle:
                config.update(tomllib.load(handle))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            console.print(f"[yellow]! Не удалось прочитать config.toml: {exc}[/]")
    return config


def parse_lengths(spec: str) -> tuple[int, ...]:
    """'5' | '10' | '5-6' | '5,7,9' -> кортеж длин (4 разрешена только для Fragment)."""
    spec = str(spec).strip()
    lengths: set[int] = set()
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            low, high = chunk.split("-", 1)
            lengths.update(range(int(low), int(high) + 1))
        else:
            lengths.add(int(chunk))
    filtered = tuple(sorted(n for n in lengths if 4 <= n <= 32))
    if not filtered:
        raise argparse.ArgumentTypeError("длины должны быть в диапазоне 4..32")
    return filtered


def build_scorer(config: dict) -> tuple[Scorer, list[str]]:
    """Готовит скоринг и словарь — их использует и фильтр, и уведомления."""
    words_path = Path(config.get("words_file", "words.txt"))
    if not words_path.is_absolute():
        words_path = ROOT / words_path
    words = beauty.load_words(words_path, ROOT / "words.txt")
    prefixes = config.get("trend_prefixes") or beauty.DEFAULT_PREFIXES
    suffixes = config.get("trend_suffixes") or beauty.DEFAULT_SUFFIXES
    scorer = Scorer(
        words=words,
        prefixes=prefixes,
        suffixes=suffixes,
        min_score=int(config.get("min_score", 50)),
    )
    return scorer, words


def build_source(mode: str, filters: Filters, words: list[str], seed: int | None):
    """Возвращает генератор кандидатов под выбранный режим."""
    rng = random.Random(seed)
    prefixes = beauty.DEFAULT_PREFIXES
    suffixes = beauty.DEFAULT_SUFFIXES
    if mode == "phonetic":
        return beauty.phonetic_names(filters.lengths, rng)
    if mode == "patterns":
        return beauty.pattern_names(filters.lengths, rng)
    if mode == "dictionary":
        return beauty.dictionary_names(words, prefixes, suffixes, rng)
    if mode == "random":
        return beauty.random_names(
            filters.lengths,
            rng,
            allow_digits=filters.allow_digits,
            allow_underscore=filters.allow_underscore,
        )
    return beauty.mixed_names(filters.lengths, words, prefixes, suffixes, rng)


def _apply_fragment_result(result: Result, frag: FragmentResult, extra_note: str = "") -> None:
    if frag.status is None and frag.error:
        result.status = Status.ERROR
        result.error = f"Fragment: {frag.error}"
    elif frag.category == CATEGORY_FREE:
        result.status = Status.FREE
        result.error = None
        note = f"Fragment: {frag.status}"
        if extra_note:
            note = f"{note} · {extra_note}"
        result.extra = note
    elif frag.category == CATEGORY_MARKET:
        result.status = Status.MARKET
        result.error = None
        result.kind = frag.status
        result.title = "на площадке Fragment"
    else:
        result.status = Status.ONCHAIN
        result.error = None
        result.kind = frag.status
        result.title = "принадлежит в блокчейне Fragment"


def _apply_api_result(result: Result, api_res: ApiCheckResult) -> None:
    if api_res.status is Status.FREE:
        result.status = Status.FREE
        result.api_checked = True
        if api_res.extra:
            result.extra = f"{result.extra} · {api_res.extra}" if result.extra else api_res.extra
    elif api_res.status in (Status.RESERVED, Status.TAKEN, Status.MARKET):
        result.status = api_res.status
        result.api_checked = True
        result.kind = api_res.kind
        result.extra = api_res.extra
        result.title = api_res.title
    else:
        result.status = api_res.status
        result.api_checked = False
        result.error = api_res.error


def _resolve_account(
    args,
    config: dict,
    account: ConnectedAccount | None,
    require_telethon: bool = False,
) -> ConnectedAccount | None:
    """Подбирает или подключает сессию Telethon перед запуском сетевых команд."""
    if getattr(args, "no_telethon", False):
        if require_telethon:
            console.print("[red]✗ Для перепроверки нужен Telegram API (уберите --no-telethon).[/]")
        return None
    if not config.get("telethon_enabled", True) and not getattr(args, "phone", None):
        if require_telethon:
            return connect_session_interactive(
                console, config, ROOT / "config.toml", ROOT, args=args, ask_phone_always=True
            )
        return None
    if account is not None:
        return account

    # Если передан --phone в CLI и сессия уже есть — берём её без повторного запроса.
    if getattr(args, "phone", None):
        existing = try_load_existing_account(config, ROOT, args=args)
        if existing is not None:
            return existing
        return connect_session_interactive(
            console, config, ROOT / "config.toml", ROOT, args=args, ask_phone_always=False
        )

    return connect_session_interactive(
        console, config, ROOT / "config.toml", ROOT, args=args, ask_phone_always=True
    )


async def _watch_stop_key(stop_event: asyncio.Event, on_stop=None) -> None:
    """Следит за нажатием Q / Й / Esc в консоли Windows для мягкой остановки поиска."""
    if sys.platform != "win32":
        return
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
        import msvcrt
    except Exception:
        return

    while not stop_event.is_set():
        try:
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("q", "Q", "й", "Й", "\x1b", "\x03"):
                    if on_stop is not None:
                        on_stop()
                    stop_event.set()
                    return
        except Exception:
            return
        await asyncio.sleep(0.1)


# --------------------------------------------------------------------------- #
# основной конвейер поиска
# --------------------------------------------------------------------------- #
async def run_pipeline(
    source,
    args,
    storage: Storage,
    scorer: Scorer,
    notifier: Notifier,
    account: ConnectedAccount | None = None,
    telethon_delay_ms: int = 1200,
    telethon_max_flood_wait: int = 60,
) -> int:
    tme_pool = None
    try:
        tme_pool = make_client_pool(args.proxy, args.timeout)
        with console.status("[cyan]Проверяю прокси и доступность t.me…"):
            warnings = await preflight(tme_pool)
        for warn in warnings or ():
            console.print(f"[yellow]! Прокси пропущен ({warn})[/]")
    except ProxyError as exc:
        console.print(f"[bold red]✗ {exc}[/]")
        console.print(
            "[yellow]Подсказка: проверьте proxy в config.toml (direct для VPN или список HTTP-прокси через запятую) "
            "либо флаг --proxy.[/]"
        )
        if tme_pool is not None:
            await tme_pool.aclose()
        return 2

    fr_pool = None
    if not args.skip_fragment:
        try:
            fr_pool = make_client_pool(args.fragment_proxy, args.timeout, follow_redirects=False)
            with console.status("[cyan]Проверяю прокси и доступность fragment.com…"):
                fr_warnings = await preflight_fragment(fr_pool)
            for warn in fr_warnings or ():
                console.print(f"[yellow]! Прокси Fragment пропущен ({warn})[/]")
        except ProxyError as exc:
            console.print(f"[bold red]✗ {exc}[/]")
            console.print(
                "[yellow]Подсказка: проверьте fragment_proxy в config.toml "
                "(или поставьте \"direct\", если fragment.com доступен напрямую).[/]"
            )
            await tme_pool.aclose()
            if fr_pool is not None:
                await fr_pool.aclose()
            return 2
    else:
        fr_pool = make_client_pool(args.fragment_proxy, args.timeout, follow_redirects=False)

    tme_conc = min(args.concurrency * len(tme_pool), 600)
    tme_max = min(tme_conc * 2, 1000)
    worker_count = min(max(tme_max, 24), 600)
    limiter = AdaptiveLimiter(start=tme_conc, maximum=tme_max)
    checker = Checker(client=tme_pool, limiter=limiter, retries=args.retries, delay=args.delay)

    # Масштабируем воркеры Fragment под любой размер пула (до ~200+ прокси, безопасно для Windows):
    # реальную скорость по каждому IP всё равно строго держит AdaptivePacer.
    per_proxy_fr = max(args.fragment_concurrency, 10) if len(fr_pool) <= 10 else max(args.fragment_concurrency, 5)
    fr_conc = min(per_proxy_fr * len(fr_pool), 1000)
    fr_limiter = AdaptiveLimiter(start=fr_conc, maximum=fr_conc)
    tme_labels = tme_pool.labels()
    fr_labels = fr_pool.labels() if not args.skip_fragment else []
    extra_proxy_lines = (min(len(tme_labels), 9) if len(tme_labels) > 12 else (len(tme_labels) if len(tme_labels) > 1 else 0)) + (
        min(len(fr_labels), 9) if len(fr_labels) > 12 else (len(fr_labels) if len(fr_labels) > 1 else 0)
    )
    height = console.size.height or 40
    visible_rows = max(3, min(args.rows, height - 18 - extra_proxy_lines))
    api_label = account.short_label if account is not None else "выкл"
    fr_pacer = AdaptivePacer(
        state_path=ROOT / "results" / "proxy_rates.json",
        default_rps=3.0,
    )
    dashboard = Dashboard(
        console,
        total=None,
        target=args.target,
        mode=args.mode,
        lengths=args.filters.lengths,
        min_score=args.min_score,
        api_label=api_label,
        use_fragment=not args.skip_fragment,
        max_rows=visible_rows,
        tme_proxies=tme_labels,
        frag_proxies=fr_labels,
        frag_status_fn=(lambda: fr_pacer.proxy_statuses(fr_labels)) if len(fr_labels) > 1 else None,
        frag_summary_fn=(lambda: fr_pacer.summary(fr_labels)) if not args.skip_fragment else None,
        tme_status_fn=(lambda: checker.proxy_statuses(tme_labels)) if len(tme_labels) > 1 else None,
    )
    checker.status_cb = dashboard.set_net_status
    checker.proxy_cb = dashboard.record_tme_proxy_hit

    def _on_fragment_slow(is_slow: bool) -> None:
        dashboard.set_fragment_slow(is_slow)
        limiter.limit = max(2, tme_conc // 2) if is_slow else tme_conc

    fr_pacer.status_cb = dashboard.set_fragment_status
    fr_pacer.on_slow_change = _on_fragment_slow
    fragment = FragmentChecker(
        client=fr_pool,
        limiter=fr_limiter,
        retries=args.retries,
        delay=args.fragment_delay,
        available_is_free=args.fragment_available_is_free,
        pacer=fr_pacer,
        proxy_cb=dashboard.record_frag_proxy_hit,
    )
    if not args.skip_fragment:
        dashboard.set_fragment_status(fr_pacer.summary(fr_labels))

    telethon_checker: TelethonChecker | None = None
    if account is not None:
        telethon_checker = TelethonChecker(
            account=account,
            delay_ms=telethon_delay_ms,
            max_flood_wait=telethon_max_flood_wait,
            status_cb=dashboard.set_api_status,
        )
        try:
            with console.status(f"[cyan]Открываю сессию Telethon ({account.label})…"):
                await telethon_checker.__aenter__()
        except (TelethonFatalError, OSError, TimeoutError, ConnectionError, Exception) as exc:
            console.print(f"[bold red]✗ Не удалось подключиться к Telethon API:[/] {exc}")
            await tme_pool.aclose()
            await fr_pool.aclose()
            return 2

    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=max(worker_count * 4, 64))
    frag_worker_count = fr_conc if not args.skip_fragment else (1 if telethon_checker is not None else 0)
    frag_queue: asyncio.Queue[tuple[str, Result] | None] = asyncio.Queue(
        maxsize=min(max(fr_conc * 4, 64), 1000)
    )
    stop = asyncio.Event()
    requeues: Counter[str] = Counter()
    rate_retry_buffer: deque[str] = deque()
    frag_retries: Counter[str] = Counter()
    frag_retry_buffer: deque[tuple[str, Result]] = deque()
    active_tme_workers = worker_count
    tme_done_lock = asyncio.Lock()
    emitted = 0
    considered = 0
    saved = 0
    accept_lock = asyncio.Lock()
    stopped_by_user = False

    def _on_user_stop() -> None:
        nonlocal stopped_by_user
        stopped_by_user = True

    async def _put_queue(item: str | None) -> bool:
        while not stop.is_set() or item is None:
            try:
                queue.put_nowait(item)
                return True
            except asyncio.QueueFull:
                if stop.is_set() and item is not None:
                    return False
                await asyncio.sleep(0.02)
        return False

    async def _put_frag(item: tuple[str, Result] | None) -> bool:
        while not stop.is_set() or item is None:
            try:
                frag_queue.put_nowait(item)
                return True
            except asyncio.QueueFull:
                if stop.is_set() and item is not None:
                    return False
                await asyncio.sleep(0.05)
        return False

    async def _commit_result(result: Result) -> None:
        nonlocal saved
        if args.target and result.status is Status.FREE:
            async with accept_lock:
                if dashboard.free_count >= args.target:
                    stop.set()
                    return
                storage.save(result)
                dashboard.add(result)
                notifier.notify(result)
                saved += 1
                if dashboard.free_count >= args.target:
                    stop.set()
        else:
            storage.save(result)
            dashboard.add(result)
            notifier.notify(result)
            saved += 1

        if saved % 50 == 0:
            storage.commit()

        if telethon_checker is not None and telethon_checker.fatal_error:
            stop.set()

    async def producer() -> None:
        nonlocal emitted, considered
        iterator = iter(source)
        skipped = 0
        repeats = 0
        repeat_limit = 10_000
        seen: set[str] = set()
        while not stop.is_set():
            if args.target and dashboard.free_count >= args.target:
                break
            if args.limit and emitted >= args.limit:
                break
            try:
                name = next(iterator)
            except StopIteration:
                break

            skipped += 1
            if skipped % 1_000 == 0:
                await asyncio.sleep(0)

            ok, _reason = args.filters.accepts(name)
            if not ok:
                continue
            if args.mode != "random":
                ok, _reason = args.purity.check(name)
                if not ok:
                    continue

                score = scorer.score(name)
                if score.value < scorer.threshold:
                    continue

            if name in seen:
                repeats += 1
                if repeats >= repeat_limit:
                    known_hits = sum(1 for item in seen if storage.knows(item))
                    if known_hits:
                        console.print(
                            f"[yellow]! Все подходящие ники ({known_hits:,}) уже проверены "
                            "ранее — новых кандидатов нет.[/]\n"
                            "[grey50]Посмотрите статистику или запустите поиск с "
                            "другим --mode / --len.[/]\n"
                        )
                    else:
                        console.print(
                            "[yellow]! Пространство имён исчерпано "
                            f"({len(seen):,} уникальных кандидатов) — проверка остановлена.[/]\n"
                        )
                    break
                continue
            repeats = 0
            seen.add(name)

            if storage.knows(name):
                continue

            skipped = 0
            considered += 1
            emitted += 1
            if not await _put_queue(name):
                break
        for _ in range(worker_count):
            await _put_queue(None)

    async def tme_worker() -> None:
        nonlocal active_tme_workers
        try:
            while True:
                if not stop.is_set() and rate_retry_buffer:
                    name = rate_retry_buffer.popleft()
                else:
                    name = await queue.get()
                    if name is None:
                        if not stop.is_set() and rate_retry_buffer:
                            name = rate_retry_buffer.popleft()
                        else:
                            return
                if stop.is_set():
                    continue

                score = scorer.score(name)
                result = Result(name, Status.ERROR, score=score.value, tags=list(score.tags))

                if len(name) == 4:
                    if args.skip_fragment:
                        result.status = Status.INVALID
                        result.error = "4 символа: нужен Fragment, а он отключён"
                        await _commit_result(result)
                    else:
                        result.status = Status.FREE
                        await _put_frag((name, result))
                    continue

                try:
                    tg = await checker.check(name)
                except Exception as exc:
                    log.exception("unexpected error in checker.check(@%s)", name)
                    tg = Result(name, Status.ERROR, error=exc.__class__.__name__)
                result.status = tg.status
                result.kind = tg.kind
                result.extra = tg.extra
                result.title = tg.title
                result.http_status = tg.http_status
                result.error = tg.error

                if tg.status is Status.RATE_LIMITED and requeues[name] < 3:
                    requeues[name] += 1
                    log.debug("@%s t.me rate-limited, queued retry %d/3", name, requeues[name])
                    rate_retry_buffer.append(name)
                    continue

                if tg.status is Status.FREE and frag_worker_count > 0:
                    await _put_frag((name, result))
                    continue

                if result.status in (Status.ERROR, Status.RATE_LIMITED):
                    log.warning("@%s saved final %s: %s", name, result.status.value, result.error or result.extra)
                await _commit_result(result)
        finally:
            async with tme_done_lock:
                active_tme_workers -= 1
                if active_tme_workers == 0:
                    for _ in range(frag_worker_count):
                        await _put_frag(None)

    async def frag_worker() -> None:
        while True:
            if not stop.is_set() and frag_retry_buffer and not fragment.slow_mode:
                name, result = frag_retry_buffer.popleft()
                dashboard.set_retry_queued(len(frag_retry_buffer))
            else:
                item = await frag_queue.get()
                if item is None:
                    if not stop.is_set() and frag_retry_buffer:
                        name, result = frag_retry_buffer.popleft()
                        dashboard.set_retry_queued(len(frag_retry_buffer))
                    else:
                        return
                else:
                    name, result = item
            if stop.is_set():
                continue

            if len(name) == 4:
                frag = await _fragment_check(fragment, name, stop_event=stop)
                if stop.is_set() and frag.error == "остановлено":
                    continue
                _apply_fragment_result(result, frag, extra_note="только Fragment")
            else:
                if not args.skip_fragment:
                    frag = await _fragment_check(fragment, name, stop_event=stop)
                    if stop.is_set() and frag.error == "остановлено":
                        continue
                    _apply_fragment_result(result, frag)

                if result.status is Status.FREE and telethon_checker is not None:
                    api_res = await telethon_checker.check(name, stop_event=stop)
                    if api_res is None:
                        continue
                    _apply_api_result(result, api_res)

            if (
                result.status is Status.ERROR
                and (result.error or "").startswith("Fragment:")
                and frag_retries[name] < 3
            ):
                frag_retries[name] += 1
                log.debug("@%s fragment error (%s), queued retry %d/3", name, result.error, frag_retries[name])
                frag_retry_buffer.append((name, result))
                dashboard.record_retry_queued(result, len(frag_retry_buffer))
                continue

            if result.status is Status.RATE_LIMITED and requeues[name] < 3 and not (
                telethon_checker is not None and telethon_checker.fatal_error
            ):
                requeues[name] += 1
                log.debug("@%s api rate-limited, queued retry %d/3", name, requeues[name])
                frag_retry_buffer.append((name, result))
                continue

            if result.status in (Status.ERROR, Status.RATE_LIMITED):
                log.warning("@%s saved final %s: %s", name, result.status.value, result.error or result.extra)
            await _commit_result(result)

    tasks = [asyncio.create_task(producer())]
    tasks += [asyncio.create_task(tme_worker()) for _ in range(worker_count)]
    tasks += [asyncio.create_task(frag_worker()) for _ in range(frag_worker_count)]
    key_task = asyncio.create_task(_watch_stop_key(stop, on_stop=_on_user_stop))

    log.info(
        "search start: mode=%s lengths=%s target=%s min_score=%s tme_proxy=%s (%d) "
        "frag_proxy=%s (%d) tme_conc=%d fr_conc=%d api=%s",
        args.mode,
        args.filters.lengths,
        args.target,
        args.min_score,
        format_proxy_summary(args.proxy),
        len(tme_pool),
        format_proxy_summary(args.fragment_proxy),
        len(fr_pool),
        tme_conc,
        fr_conc,
        api_label,
    )

    try:
        with Live(dashboard, console=console, refresh_per_second=8, transient=False):
            await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        stopped_by_user = True
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        stop.set()
        key_task.cancel()
        await asyncio.gather(key_task, return_exceptions=True)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if telethon_checker is not None:
            await telethon_checker.__aexit__(None, None, None)

    storage.commit()
    fr_pacer.save(force=True)
    await tme_pool.aclose()
    await fr_pool.aclose()

    log.info(
        "search end: checked=%d free=%d reserved=%d taken=%d onchain=%d market=%d errors=%d user_stop=%s fatal_api=%s",
        dashboard.done,
        dashboard.counts.get(Status.FREE, 0),
        dashboard.counts.get(Status.RESERVED, 0),
        dashboard.counts.get(Status.TAKEN, 0),
        dashboard.counts.get(Status.ONCHAIN, 0),
        dashboard.counts.get(Status.MARKET, 0),
        dashboard.counts.get(Status.ERROR, 0) + dashboard.counts.get(Status.RATE_LIMITED, 0),
        stopped_by_user,
        telethon_checker.fatal_error if telethon_checker else None,
    )

    if stopped_by_user:
        console.print("\n[yellow]Поиск остановлен пользователем. Найденное сохранено.[/]")

    if telethon_checker is not None and telethon_checker.fatal_error:
        console.print(f"\n[bold red]✗ Остановка API:[/] {telethon_checker.fatal_error}")

    print_summary(console, dashboard, storage, notifier, considered)
    return 0


async def _fragment_check(
    fragment: FragmentChecker,
    name: str,
    stop_event: asyncio.Event | None = None,
) -> FragmentResult:
    try:
        return await fragment.check(name, stop_event=stop_event)
    except Exception as exc:
        log.exception("unexpected error in fragment.check(@%s)", name)
        return FragmentResult(name, error=exc.__class__.__name__)


# --------------------------------------------------------------------------- #
# перепроверка уже найденных FREE и ручная проверка
# --------------------------------------------------------------------------- #
async def run_recheck(
    args,
    storage: Storage,
    account: ConnectedAccount,
    telethon_delay_ms: int,
    telethon_max_flood_wait: int,
) -> int:
    items = storage.get_free_for_recheck(include_verified=args.all, limit=args.limit)
    if not items:
        console.print(
            Panel(
                "[green]Все FREE-ники (от 5 символов) уже подтверждены через Telegram API.[/]\n"
                "[grey62]Используйте флаг --all, чтобы перепроверить их повторно.[/]",
                border_style="green",
                padding=(1, 2),
            )
        )
        return 0

    fr_pool = None
    fragment = None
    if args.with_fragment:
        fr_pool = make_client_pool(args.fragment_proxy, args.timeout, follow_redirects=False)
        fr_conc = min(args.fragment_concurrency * len(fr_pool), 200)
        fr_limiter = AdaptiveLimiter(start=fr_conc, maximum=fr_conc)
        fragment = FragmentChecker(
            client=fr_pool,
            limiter=fr_limiter,
            retries=args.retries,
            delay=args.fragment_delay,
            available_is_free=args.fragment_available_is_free,
            pacer=AdaptivePacer(state_path=ROOT / "results" / "proxy_rates.json", default_rps=3.0),
        )

    dashboard = RecheckDashboard(console, total=len(items), api_label=account.short_label)
    stop = asyncio.Event()
    recheck_user_stop = False

    def _on_recheck_stop() -> None:
        nonlocal recheck_user_stop
        recheck_user_stop = True

    telethon_checker = TelethonChecker(
        account=account,
        delay_ms=telethon_delay_ms,
        max_flood_wait=telethon_max_flood_wait,
        status_cb=dashboard.set_api_status,
    )

    try:
        with console.status(f"[cyan]Открываю сессию Telethon ({account.label})…"):
            await telethon_checker.__aenter__()
    except (TelethonFatalError, OSError, TimeoutError, ConnectionError, Exception) as exc:
        console.print(f"[bold red]✗ Не удалось подключиться к Telethon API:[/] {exc}")
        if fr_pool is not None:
            await fr_pool.aclose()
        return 2

    key_task = asyncio.create_task(_watch_stop_key(stop, on_stop=_on_recheck_stop))
    log.info("recheck start: items=%d with_fragment=%s api=%s", len(items), args.with_fragment, account.short_label)
    try:
        with Live(dashboard, console=console, refresh_per_second=6, transient=False):
            for idx, item in enumerate(items, start=1):
                if stop.is_set():
                    break
                if fragment is not None:
                    frag = await _fragment_check(fragment, item.username, stop_event=stop)
                    if stop.is_set() and frag.error == "остановлено":
                        break
                    if frag.status is None and frag.error:
                        item.status = Status.ERROR
                        item.error = f"Fragment: {frag.error}"
                        item.api_checked = False
                        storage.save(item)
                        dashboard.add(item)
                        continue
                    if frag.category != CATEGORY_FREE:
                        _apply_fragment_result(item, frag)
                        item.api_checked = False
                        storage.save(item)
                        dashboard.add(item)
                        continue

                api_res = await telethon_checker.check(item.username, stop_event=stop)
                if api_res is None:
                    break
                _apply_api_result(item, api_res)
                storage.save(item)
                dashboard.add(item)
                if idx % 20 == 0:
                    storage.commit()
                if telethon_checker.fatal_error:
                    break
    except KeyboardInterrupt:
        recheck_user_stop = True
        stop.set()
    finally:
        stop.set()
        key_task.cancel()
        await asyncio.gather(key_task, return_exceptions=True)
        await telethon_checker.__aexit__(None, None, None)
        if fragment is not None:
            fragment.pacer.save(force=True)
        if fr_pool is not None:
            await fr_pool.aclose()
        total_free_left = storage.sync_output_files()
        log.info(
            "recheck end: checked=%d free=%d reserved=%d taken=%d market=%d errors=%d left=%d",
            dashboard.checked,
            dashboard.counts.get(Status.FREE, 0),
            dashboard.counts.get(Status.RESERVED, 0),
            dashboard.counts.get(Status.TAKEN, 0),
            dashboard.counts.get(Status.MARKET, 0),
            dashboard.counts.get(Status.ERROR, 0) + dashboard.counts.get(Status.RATE_LIMITED, 0),
            total_free_left,
        )

    if recheck_user_stop:
        console.print("\n[yellow]Перепроверка прервана пользователем. Проверенные записи сохранены.[/]")

    if telethon_checker.fatal_error:
        console.print(f"\n[bold red]✗ Остановка API:[/] {telethon_checker.fatal_error}")

    print_recheck_summary(console, dashboard, total_free_left, storage)
    return 0


async def run_check_manual(
    usernames: list[str],
    args,
    storage: Storage,
    scorer: Scorer,
    account: ConnectedAccount | None,
    telethon_delay_ms: int,
    telethon_max_flood_wait: int,
) -> int:
    tme_pool = None
    try:
        tme_pool = make_client_pool(args.proxy, args.timeout)
        with console.status("[cyan]Проверяю прокси и доступность t.me…"):
            warnings = await preflight(tme_pool)
        for warn in warnings or ():
            console.print(f"[yellow]! Прокси пропущен ({warn})[/]")
    except ProxyError as exc:
        console.print(f"[bold red]✗ {exc}[/]")
        if tme_pool is not None:
            await tme_pool.aclose()
        return 2

    limiter = AdaptiveLimiter(start=min(args.concurrency * len(tme_pool), len(usernames) or 1))
    checker = Checker(client=tme_pool, limiter=limiter, retries=args.retries, delay=args.delay)

    fr_pool = make_client_pool(args.fragment_proxy, args.timeout, follow_redirects=False)
    fr_conc = min(args.fragment_concurrency * len(fr_pool), 200)
    fr_limiter = AdaptiveLimiter(start=fr_conc, maximum=fr_conc)
    fragment = FragmentChecker(
        client=fr_pool,
        limiter=fr_limiter,
        retries=args.retries,
        delay=args.fragment_delay,
        available_is_free=args.fragment_available_is_free,
        pacer=AdaptivePacer(state_path=ROOT / "results" / "proxy_rates.json", default_rps=3.0),
    )

    telethon_checker: TelethonChecker | None = None
    if account is not None:
        telethon_checker = TelethonChecker(
            account=account,
            delay_ms=telethon_delay_ms,
            max_flood_wait=telethon_max_flood_wait,
        )
        try:
            with console.status(f"[cyan]Открываю сессию Telethon ({account.label})…"):
                await telethon_checker.__aenter__()
        except Exception as exc:
            console.print(f"[bold red]✗ Не удалось подключиться к Telethon API:[/] {exc}")
            await tme_pool.aclose()
            await fr_pool.aclose()
            return 2

    results: list[Result] = []
    try:
        with console.status("[cyan]Проверяю юзернеймы…") as status_bar:
            for raw_name in usernames:
                name = normalize(raw_name)
                if not name:
                    continue
                status_bar.update(f"[cyan]Проверяю @{name}…[/]")
                sc = scorer.score(name)
                res = Result(name, Status.ERROR, score=sc.value, tags=list(sc.tags))

                if len(name) == 4:
                    if args.skip_fragment:
                        res.status = Status.INVALID
                        res.error = "4 символа: нужен Fragment"
                    else:
                        frag = await _fragment_check(fragment, name)
                        res.status = Status.FREE
                        _apply_fragment_result(res, frag, extra_note="только Fragment")
                    results.append(res)
                    storage.save(res)
                    continue

                tg = await checker.check(name)
                res.status = tg.status
                res.kind = tg.kind
                res.extra = tg.extra
                res.title = tg.title
                res.http_status = tg.http_status
                res.error = tg.error

                if res.status is Status.FREE and not args.skip_fragment:
                    frag = await _fragment_check(fragment, name)
                    _apply_fragment_result(res, frag)

                if res.status is Status.FREE and telethon_checker is not None:
                    api_res = await telethon_checker.check(name)
                    if api_res is not None:
                        _apply_api_result(res, api_res)

                results.append(res)
                storage.save(res)
    finally:
        if telethon_checker is not None:
            await telethon_checker.__aexit__(None, None, None)
        fragment.pacer.save(force=True)
        await tme_pool.aclose()
        await fr_pool.aclose()
        storage.sync_output_files()

    console.print()
    print_manual_results(console, results, not args.skip_fragment, account is not None)
    return 0


# --------------------------------------------------------------------------- #
# команды
# --------------------------------------------------------------------------- #
def cmd_search(
    args,
    storage: Storage,
    config: dict,
    account: ConnectedAccount | None = None,
) -> int:
    lengths = parse_lengths(args.len)
    scorer, words = build_scorer({**config, "min_score": args.min_score})

    filters = Filters(
        lengths=lengths,
        allow_digits=args.digits,
        allow_underscore=args.underscore,
        no_trailing_underscore=not args.allow_trailing_underscore,
        starts_with=args.starts_with.lower() if args.starts_with else None,
        ends_with=args.ends_with.lower() if args.ends_with else None,
        contains=args.contains.lower() if args.contains else None,
        exclude_bot_suffix=False if args.mode == "random" else (not args.keep_bot_suffix),
    )
    purity = beauty.purity_for_mode(args.mode, lengths)
    purity.allow_digits = args.digits
    purity.allow_underscore = args.underscore
    args.purity = purity
    args.filters = filters

    active_account = _resolve_account(args, config, account, require_telethon=False)
    settings = load_telethon_settings(config, ROOT, args=args)

    source = build_source(args.mode, filters, words, args.seed)
    notifier = Notifier(
        results_dir=ROOT / "results",
        min_score=args.min_score,
        enabled=args.notify,
        toast=args.toast,
    )
    try:
        return asyncio.run(
            run_pipeline(
                source,
                args,
                storage,
                scorer,
                notifier,
                account=active_account,
                telethon_delay_ms=settings.delay_ms,
                telethon_max_flood_wait=settings.max_flood_wait,
            )
        )
    finally:
        notifier.close()


def cmd_recheck(
    args,
    storage: Storage,
    config: dict,
    account: ConnectedAccount | None = None,
) -> int:
    active_account = _resolve_account(args, config, account, require_telethon=True)
    if active_account is None:
        return 2
    settings = load_telethon_settings(config, ROOT, args=args)
    return asyncio.run(
        run_recheck(
            args,
            storage,
            active_account,
            telethon_delay_ms=settings.delay_ms,
            telethon_max_flood_wait=settings.max_flood_wait,
        )
    )


def cmd_check(
    args,
    storage: Storage,
    config: dict,
    account: ConnectedAccount | None = None,
) -> int:
    raw_names: list[str] = list(args.usernames or [])
    if args.file:
        file_path = Path(args.file)
        if not file_path.exists():
            console.print(f"[red]✗ Файл не найден: {file_path}[/]")
            return 2
        for line in file_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                raw_names.append(line)

    if not raw_names:
        console.print("[yellow]Не указаны ники для проверки.[/]")
        return 1

    scorer, _words = build_scorer(config)
    active_account = _resolve_account(args, config, account, require_telethon=False)
    settings = load_telethon_settings(config, ROOT, args=args)
    return asyncio.run(
        run_check_manual(
            raw_names,
            args,
            storage,
            scorer,
            active_account,
            telethon_delay_ms=settings.delay_ms,
            telethon_max_flood_wait=settings.max_flood_wait,
        )
    )


# --------------------------------------------------------------------------- #
# меню и запуск
# --------------------------------------------------------------------------- #
def run_menu(config: dict, parser: argparse.ArgumentParser) -> int:
    """Интерактивное меню — режим по умолчанию при запуске без аргументов."""
    from . import menu as menu_mod

    console.print()
    console.print("[bold bright_cyan]tgfree[/] [grey62]— запуск парсера юзернеймов Telegram[/]")

    account: ConnectedAccount | None = None
    if config.get("telethon_enabled", True):
        account = connect_session_interactive(
            console,
            config,
            ROOT / "config.toml",
            ROOT,
            ask_phone_always=True,
        )

    storage = Storage(ROOT / "results")
    try:
        while True:
            choice = menu_mod.show_menu(storage=storage, account=account, config=config)

            if choice == "0":
                console.print("\n[cyan]До встречи! Результаты сохранены в results/.[/]\n")
                return 0
            if choice == "1":
                argv = menu_mod.menu_search(config)
                if account is None:
                    argv.append("--no-telethon")
            elif choice == "2":
                if account is None:
                    console.print(
                        "\n[yellow]Для перепроверки сначала подключите сессию Telethon.[/]"
                    )
                    account = connect_session_interactive(
                        console,
                        config,
                        ROOT / "config.toml",
                        ROOT,
                        ask_phone_always=True,
                    )
                    if account is None:
                        continue
                argv = menu_mod.menu_recheck(storage)
                if not argv:
                    continue
            elif choice == "3":
                argv = menu_mod.menu_check_manual()
                if not argv:
                    continue
                if account is None:
                    argv.append("--no-telethon")
            elif choice == "4":
                menu_mod.menu_show(storage)
                continue
            elif choice == "5":
                argv = menu_mod.menu_export(storage)
            elif choice == "6":
                new_acc = connect_session_interactive(
                    console,
                    config,
                    ROOT / "config.toml",
                    ROOT,
                    ask_phone_always=True,
                )
                account = new_acc
                continue
            else:
                console.print("[yellow]Нет такого пункта.[/]")
                continue

            console.print()
            try:
                main(argv, config=config, parser=parser, storage=storage, account=account)
            except KeyboardInterrupt:
                console.print("\n[yellow]Прервано.[/]")
            console.print()
    finally:
        storage.close()


def _add_network_args(subparser: argparse.ArgumentParser, config: dict) -> None:
    subparser.add_argument("--proxy", default=None, help=f"прокси, по умолчанию {config['proxy']}")
    subparser.add_argument(
        "--fragment-proxy",
        default=None,
        help="прокси для fragment.com, по умолчанию напрямую",
    )
    subparser.add_argument("--concurrency", type=int, default=None, help="параллельных запросов")
    subparser.add_argument(
        "--fragment-concurrency",
        type=int,
        default=None,
        help="параллельных запросов к fragment.com",
    )
    subparser.add_argument("--timeout", type=float, default=None, help="таймаут запроса, сек")
    subparser.add_argument("--delay", type=float, default=None, help="пауза между запросами, сек")
    subparser.add_argument(
        "--fragment-delay",
        type=float,
        default=None,
        help="пауза между запросами к fragment.com, сек",
    )
    subparser.add_argument("--retries", type=int, default=None, help="повторов на ошибку сети")


def _add_telethon_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--phone", default=None, help="номер телефона для сессии Telethon")
    subparser.add_argument("--api-id", type=int, default=None, help="Telegram api_id")
    subparser.add_argument("--api-hash", default=None, help="Telegram api_hash")
    subparser.add_argument(
        "--telethon-proxy",
        default=None,
        help="прокси для Telethon ('same' | 'direct' | URL)",
    )
    subparser.add_argument(
        "--telethon-delay",
        type=float,
        default=None,
        help="пауза между запросами Telegram API, сек",
    )
    subparser.add_argument(
        "--no-telethon",
        action="store_true",
        default=False,
        help="отключить проверку через Telegram API (Telethon)",
    )


def build_parser(config: dict) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgfree",
        description="Поиск красивых свободных юзернеймов Telegram, Fragment и Telethon API.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", help="найти красивые свободные ники")
    search.add_argument("--mode", choices=MODES, default=None,
                        help="режим генерации: " + " | ".join(MODES))
    search.add_argument("--min-score", type=int, default=None,
                        help=f"порог уведомления и фильтра, по умолчанию {config['min_score']}")
    search.add_argument("--len", dest="len", default=None,
                        help="длина: 5 | 6 | 5-6 | 5,7,9 (4 — только Fragment)")
    search.add_argument("--digits", dest="digits", action="store_true", default=None,
                        help="разрешить цифры (обычно цифры только в режиме patterns)")
    search.add_argument("--no-digits", dest="digits", action="store_false",
                        help="запретить цифры даже в режиме patterns")
    search.add_argument("--underscore", dest="underscore", action="store_true", default=None)
    search.add_argument("--no-underscore", dest="underscore", action="store_false")
    search.add_argument("--allow-trailing-underscore", action="store_true", default=False)
    search.add_argument("--keep-bot-suffix", action="store_true", default=False,
                        help="не отбрасывать ники на 'bot'")
    search.add_argument("--starts-with", default=None)
    search.add_argument("--ends-with", default=None)
    search.add_argument("--contains", default=None)
    search.add_argument("--target", type=int, default=None, help="сколько свободных ников найти")
    search.add_argument("--limit", type=int, default=None, help="проверить не больше N кандидатов")
    search.add_argument("--rows", type=int, default=12, help="сколько находок показывать в таблице")
    search.add_argument("--seed", type=int, default=None, help="seed для воспроизводимости")
    _add_network_args(search, config)
    _add_telethon_args(search)
    search.add_argument("--check-fragment", dest="check_fragment", action="store_true", default=True)
    search.add_argument("--no-check-fragment", dest="check_fragment", action="store_false",
                        help="не проверять блокчейн Fragment — только t.me и API")
    search.add_argument("--notify", dest="notify", action="store_true", default=True,
                        help="уведомления о находках с баллом >= min-score")
    search.add_argument("--no-notify", dest="notify", action="store_false")
    search.add_argument("--toast", dest="toast", action="store_true", default=True,
                        help="показывать Windows-уведомления")
    search.add_argument("--no-toast", dest="toast", action="store_false")

    recheck = sub.add_parser("recheck", help="перепроверить найденные FREE-ники через Telegram API")
    recheck.add_argument("--all", action="store_true", default=False,
                         help="перепроверить все FREE, включая уже проверенные API")
    recheck.add_argument("--limit", type=int, default=None, help="проверить не больше N ников")
    recheck.add_argument("--with-fragment", action="store_true", default=False,
                         help="также перепроверить блокчейн Fragment")
    _add_network_args(recheck, config)
    _add_telethon_args(recheck)

    check = sub.add_parser("check", help="проверить конкретные ники вручную")
    check.add_argument("usernames", nargs="*", help="ники или ссылки t.me/...")
    check.add_argument("--file", default=None, help="текстовый файл со списком ников")
    check.add_argument("--check-fragment", dest="check_fragment", action="store_true", default=True)
    check.add_argument("--no-check-fragment", dest="check_fragment", action="store_false")
    _add_network_args(check, config)
    _add_telethon_args(check)

    export = sub.add_parser("export", help="выгрузить сохранённые результаты")
    export.add_argument("--status", default=None,
                        help="FREE / RESERVED / MARKET / TAKEN / ONCHAIN / ERROR")
    export.add_argument("--format", choices=("txt", "csv"), default="txt")
    export.add_argument("--output", default=None, help="путь к файлу")

    sub.add_parser("help", help="показать эту справку")

    return parser


def cmd_help(parser: argparse.ArgumentParser) -> int:
    console.print()
    console.print("[bold cyan]tgfree[/] — поиск свободных юзернеймов Telegram (t.me + Fragment + Telethon API)\n")
    console.print("[bold]Команды:[/]")
    console.print("  search      поиск красивых свободных ников")
    console.print("  recheck     перепроверить найденные FREE через Telethon API (отсев «Некорректное имя»)")
    console.print("  check       ручная проверка одного или нескольких ников")
    console.print("  export      экспорт результатов в TXT или CSV\n")
    console.print("[bold]Режимы генерации (--mode):[/]")
    console.print("  phonetic    фонетика CVCVC/VCVCV/CVCCV без q,x,z,j,w")
    console.print("  patterns    палиндромы, ритм-маски ABABA/AABAA/ABBBA/ABCAB, цифры x0000")
    console.print("  dictionary  словарь words.txt + суффиксы (ai, ton, dev…) и приставки")
    console.print("  mixed       смешанный — все виды случайно (по умолчанию)")
    console.print("  random      полный рандом — без фильтров чистоты и порога балла\n")
    console.print("[bold]Примеры:[/]")
    console.print("  tgfree.cmd search --mode mixed --len 5-6 --target 10")
    console.print("  tgfree.cmd search --mode random --len 5-6 --target 0")
    console.print("  tgfree.cmd recheck")
    console.print("  tgfree.cmd check @osama @rocco")
    console.print("  tgfree.cmd search --no-telethon --target 10\n")
    console.print("[grey50]Результаты: results/free.txt, results/beautiful.txt, results/all.csv[/]")
    console.print("[grey50]Сессии Telethon: sessions/   Подробности: README.md[/]\n")
    return 0


def cmd_export(args, storage: Storage) -> int:
    destination = Path(args.output) if args.output else ROOT / "results" / f"export.{args.format}"
    count = storage.export(destination, args.status, args.format)
    console.print(f"[green]✓[/] Выгружено строк: [bold]{count}[/] -> {destination}")
    return 0


def apply_config(args, config: dict) -> None:
    """Подставляет значения из config.toml туда, где флаг не задан."""
    if args.command not in ("search", "recheck", "check"):
        return

    args.proxy = args.proxy or config["proxy"]
    if str(args.proxy).lower() in ("", "none", "direct", "off"):
        args.proxy = None
    args.fragment_proxy = args.fragment_proxy or config.get("fragment_proxy", "direct")
    if str(args.fragment_proxy).lower() in ("", "none", "direct", "off"):
        args.fragment_proxy = None
    args.concurrency = args.concurrency or int(config["concurrency"])
    args.fragment_concurrency = (
        args.fragment_concurrency or int(config.get("fragment_concurrency", 4))
    )
    args.timeout = args.timeout or float(config["timeout"])
    args.delay = args.delay if args.delay is not None else float(config["delay_ms"]) / 1000.0
    args.fragment_delay = (
        args.fragment_delay
        if args.fragment_delay is not None
        else float(config.get("fragment_delay_ms", 220)) / 1000.0
    )
    args.retries = args.retries or int(config["retries"])
    args.fragment_available_is_free = bool(config.get("fragment_available_is_free", False))

    if args.command in ("search", "check"):
        args.skip_fragment = not (args.check_fragment and config.get("check_fragment", True))

    if args.command != "search":
        return

    args.len = args.len or config["default_len"]
    args.target = args.target if args.target is not None else int(config.get("target", 10))
    args.mode = args.mode or config.get("generation_mode", "mixed")
    if args.digits is None:
        args.digits = args.mode in ("patterns", "mixed", "random")
    if args.underscore is None:
        args.underscore = False
    args.min_score = args.min_score if args.min_score is not None else int(config.get("min_score", 50))


def main(
    argv: list[str] | None = None,
    config: dict | None = None,
    parser: argparse.ArgumentParser | None = None,
    storage: Storage | None = None,
    account: ConnectedAccount | None = None,
) -> int:
    setup_logger(ROOT / "results" / "tgfree.log")
    config = config if config is not None else load_config()
    parser = parser if parser is not None else build_parser(config)

    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        return run_menu(config, parser)

    if argv[0] in ("help", "-h", "--help"):
        return cmd_help(parser)

    args = parser.parse_args(argv)
    apply_config(args, config)

    own_storage = storage is None
    storage = storage if storage is not None else Storage(ROOT / "results")
    try:
        if args.command == "search":
            return cmd_search(args, storage, config, account=account)
        if args.command == "recheck":
            return cmd_recheck(args, storage, config, account=account)
        if args.command == "check":
            return cmd_check(args, storage, config, account=account)
        if args.command == "export":
            return cmd_export(args, storage)
        parser.error("неизвестная команда")
    except KeyboardInterrupt:
        console.print("\n[yellow]Прервано.[/]")
        return 130
    finally:
        if own_storage:
            storage.close()
    return 0
