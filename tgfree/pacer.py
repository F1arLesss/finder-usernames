"""Адаптивный AIMD-регулятор скорости на каждый прокси/IP с сохранением обученных лимитов.

Автоматически подстраивает темп запросов к fragment.com под любой тип IP:
  - датацентровый/общий прокси: быстро находит низкий порог и держится под ним
  - чистый VPN: работает на своём устойчивом максимуме без 45-секундных волн 302 -> /
  - резидентский/мобильный прокси: плавно разгоняется выше, если сайт не режет

Заученные безопасные скорости сохраняются в results/proxy_rates.json
(только по маскированным именам прокси, без логинов и паролей).
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .logger import get_logger

log = get_logger("pacer")


@dataclass
class ProxyPacerState:
    label: str
    rate_rps: float
    ceiling_rps: float | None = None
    last_good_rps: float = 0.0
    cooldown_until: float = 0.0
    soft_ban_streak: int = 0
    ban_set_at: float = 0.0
    last_slot_at: float = 0.0
    next_slot_at: float = 0.0
    first_sent_at: float = 0.0
    last_adjust_at: float = field(default_factory=time.monotonic)
    last_error_at: float = 0.0
    ok_since_adjust: int = 0
    sent_times: deque[float] = field(default_factory=deque)


class AdaptivePacer:
    """Пер-прокси AIMD rate limiter со скользящим 60-секундным окном."""

    def __init__(
        self,
        state_path: Path | None = None,
        default_rps: float = 3.0,
        min_rps: float = 0.4,
        max_rps: float = 20.0,
        window_s: float = 60.0,
        status_cb: Callable[[str | None], None] | None = None,
        on_slow_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.state_path = state_path
        self.default_rps = max(min_rps, min(max_rps, default_rps))
        self.min_rps = min_rps
        self.max_rps = max_rps
        self.window_s = window_s
        self.status_cb = status_cb
        self.on_slow_change = on_slow_change

        self._states: dict[str, ProxyPacerState] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._saved: dict[str, dict[str, float | None]] = {}
        self._dirty = False
        self._was_all_slow = False
        self._last_save_at = 0.0

        self._load()

    def _load(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._saved = data
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("failed to load proxy_rates.json: %s", exc)
            self._saved = {}

    def save(self, force: bool = False) -> None:
        if not self.state_path:
            return
        now = time.monotonic()
        if not force and (not self._dirty or now - self._last_save_at < 5.0):
            return
        payload = dict(self._saved)
        for label, st in self._states.items():
            payload[label] = {
                "endpoint": "query_v2",
                "rate_rps": round(st.rate_rps, 3),
                "ceiling_rps": round(st.ceiling_rps, 3) if st.ceiling_rps is not None else None,
            }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._saved = payload
            self._dirty = False
            self._last_save_at = now
        except OSError as exc:
            log.warning("failed to save proxy_rates.json: %s", exc)

    def _state(self, label: str) -> ProxyPacerState:
        st = self._states.get(label)
        if st is not None:
            return st

        saved = self._saved.get(label)
        rate = self.default_rps
        ceiling: float | None = None
        if isinstance(saved, dict) and saved.get("endpoint") == "query_v2":
            raw_rate = saved.get("rate_rps")
            raw_ceil = saved.get("ceiling_rps")
            if isinstance(raw_rate, (int, float)) and raw_rate > 0:
                # Стартуем чуть ниже прошлой заученной скорости для мягкого прогрева.
                rate = max(self.min_rps, min(self.max_rps, float(raw_rate) * 0.95))
            if isinstance(raw_ceil, (int, float)) and raw_ceil > 0:
                ceiling = max(self.min_rps, min(self.max_rps, float(raw_ceil)))
            log.info("pacer loaded [%s]: start=%.2f/s ceiling=%s", label, rate, f"{ceiling:.2f}/s" if ceiling else "none")
        elif isinstance(saved, dict):
            log.info("pacer reset legacy [%s]: -> query_v2, start=%.2f/s", label, rate)
        else:
            log.info("pacer init [%s]: start=%.2f/s (new ip)", label, rate)

        st = ProxyPacerState(label=label, rate_rps=rate, ceiling_rps=ceiling)
        self._states[label] = st
        self._locks[label] = asyncio.Lock()
        return st

    def _prune_window(self, st: ProxyPacerState, now: float) -> None:
        cutoff = now - self.window_s
        while st.sent_times and st.sent_times[0] < cutoff:
            st.sent_times.popleft()

    def is_ready(self, label: str, now: float | None = None) -> bool:
        st = self._states.get(label)
        if st is None:
            return True
        cur = now if now is not None else time.monotonic()
        return st.cooldown_until <= cur

    def earliest_ready_at(self, label: str) -> float:
        st = self._states.get(label)
        if st is None:
            return 0.0
        return st.cooldown_until

    def is_all_cooling_down(self, labels: list[str] | None = None) -> bool:
        target = labels if labels else list(self._states.keys())
        if not target:
            return False
        now = time.monotonic()
        return all(not self.is_ready(lbl, now) for lbl in target)

    def _sync_slow_flag(self, labels: list[str] | None = None) -> None:
        all_slow = self.is_all_cooling_down(labels)
        if all_slow != self._was_all_slow:
            self._was_all_slow = all_slow
            if self.on_slow_change is not None:
                self.on_slow_change(all_slow)

    def _next_step_hint(self, st: ProxyPacerState, now: float) -> str:
        if st.rate_rps >= self.max_rps - 1e-6:
            return ", макс."
        if st.ceiling_rps is None:
            wait_s = 8.0 - (now - st.last_adjust_at)
            need_ok = 10 - st.ok_since_adjust
            step_val = min(self.max_rps - st.rate_rps, max(0.5, st.rate_rps * 0.35))
            step = f"+{step_val:.2f}".rstrip("0").rstrip(".")
        elif st.rate_rps < st.ceiling_rps * 0.90:
            wait_s = 15.0 - (now - st.last_adjust_at)
            need_ok = 10 - st.ok_since_adjust
            target = st.ceiling_rps * 0.92
            step_val = min(target - st.rate_rps, max(0.15, (target - st.rate_rps) * 0.45))
            step = f"+{step_val:.2f}".rstrip("0").rstrip(".")
        else:
            wait_err = (300.0 - (now - st.last_error_at)) if st.last_error_at > 0 else 0.0
            wait_adj = 300.0 - (now - st.last_adjust_at)
            wait_s = max(wait_err, wait_adj)
            need_ok = 30 - st.ok_since_adjust
            step_val = min(self.max_rps - st.rate_rps, max(0.10, st.rate_rps * 0.03))
            step = f"+{step_val:.2f}".rstrip("0").rstrip(".")

        if wait_s > 0.2:
            return f", ↑{step} через {int(wait_s + 0.99)}с"
        if need_ok > 0:
            return f", ↑{step} (ост. {need_ok} ок)"
        return f", ↑{step}…"

    def _observed_rps(self, st: ProxyPacerState, now: float) -> float:
        self._prune_window(st, now)
        if not st.sent_times or st.first_sent_at <= 0.0:
            return 0.0
        win = min(self.window_s, max(now - st.first_sent_at, 1.0))
        return len(st.sent_times) / win

    def _format_proxy_status(self, st: ProxyPacerState, now: float, include_fact: bool = False) -> tuple[str, bool]:
        rem = st.cooldown_until - now
        ceil_str = f", потолок ~{st.ceiling_rps:.1f}/с" if st.ceiling_rps else ""
        if rem > 0.2:
            return f"кулдаун {int(rem + 0.99)}с → лимит {st.rate_rps:.1f}/с{ceil_str}", True
        if st.soft_ban_streak > 0:
            return f"проба восстановления → лимит {st.rate_rps:.1f}/с{ceil_str}", True
        step_str = self._next_step_hint(st, now)
        if include_fact:
            obs = self._observed_rps(st, now)
            return f"лимит {st.rate_rps:.1f}/с (факт {obs:.1f}/с{ceil_str}{step_str})", False
        return f"лимит {st.rate_rps:.1f}/с{ceil_str}{step_str}", False

    def proxy_statuses(self, labels: list[str] | None = None) -> list[tuple[str, str, bool]]:
        """Возвращает живой статус каждого прокси: (метка, текст, предупреждение)."""
        target = labels if labels else list(self._states.keys())
        now = time.monotonic()
        return [(lbl, *self._format_proxy_status(self._state(lbl), now, include_fact=False)) for lbl in target]

    def summary(self, labels: list[str] | None = None) -> str:
        target = labels if labels else list(self._states.keys())
        if not target:
            return f"лимит {self.default_rps:.1f}/с (прогрев)"

        now = time.monotonic()
        states = [self._state(lbl) for lbl in target]
        if len(states) == 1:
            text, _ = self._format_proxy_status(states[0], now, include_fact=True)
            return text

        total_rate = sum(s.rate_rps for s in states if s.cooldown_until <= now)
        cooling = sum(1 for s in states if s.cooldown_until > now)
        if cooling == len(states):
            soonest = min(s.cooldown_until for s in states) - now
            return f"кулдаун {max(1, int(soonest + 0.99))}с (все {len(states)} прокси)"
        if cooling:
            return f"лимит {total_rate:.1f}/с ({len(states) - cooling}/{len(states)} прокси активно)"
        return f"лимит {total_rate:.1f}/с ({len(states)} прокси)"

    def _emit_status(self, labels: list[str] | None = None) -> None:
        if self.status_cb is not None:
            self.status_cb(self.summary(labels))

    def next_ready_at(self, label: str) -> float:
        st = self._states.get(label)
        if st is None:
            return 0.0
        return max(st.cooldown_until, st.next_slot_at)

    def _reserve_slot(self, st: ProxyPacerState, now: float) -> float:
        interval = (1.0 / max(self.min_rps, st.rate_rps)) * random.uniform(0.94, 1.06)
        st.next_slot_at = now + interval
        st.last_slot_at = now
        if st.first_sent_at == 0.0:
            st.first_sent_at = now
        st.sent_times.append(now)
        self._prune_window(st, now)
        return now

    async def acquire_best(
        self,
        labels: list[str],
        exclude: set[str] | None = None,
        in_flight: dict[str, int] | None = None,
        max_in_flight: int | None = None,
        stop_event: asyncio.Event | None = None,
        all_labels: list[str] | None = None,
    ) -> tuple[str | None, float]:
        """Атомарно резервирует слот у прокси с самым ранним свободным окном.

        Медленный прокси или прокси в кулдауне никогда не тормозит быстрый:
        каждый получает долю запросов строго пропорционально своей скорости.
        """
        if not labels:
            return None, 0.0
        while True:
            if stop_event is not None and stop_event.is_set():
                return None, 0.0

            now = time.monotonic()
            candidates = [lbl for lbl in labels if not exclude or lbl not in exclude] or list(labels)
            if in_flight is not None and max_in_flight is not None and max_in_flight > 0:
                free_cap = [lbl for lbl in candidates if in_flight.get(lbl, 0) < max_in_flight]
                if not free_cap:
                    await asyncio.sleep(0.03)
                    continue
                candidates = free_cap

            best_lbl: str | None = None
            best_at = float("inf")
            for lbl in candidates:
                st = self._state(lbl)
                ready_at = max(st.cooldown_until, st.next_slot_at)
                if ready_at < best_at:
                    best_at = ready_at
                    best_lbl = lbl

            assert best_lbl is not None
            wait_rem = best_at - now
            if wait_rem <= 0.005:
                st = self._state(best_lbl)
                return best_lbl, self._reserve_slot(st, now)

            if self.is_all_cooling_down(all_labels or labels):
                self._emit_status(all_labels or labels)
            await asyncio.sleep(min(0.15, wait_rem))

    async def acquire(
        self,
        label: str,
        stop_event: asyncio.Event | None = None,
        all_labels: list[str] | None = None,
    ) -> tuple[bool, float]:
        """Резервирует слот для указанного прокси с учётом кулдауна и плавного шага 1/rate_rps."""
        st = self._state(label)
        lock = self._locks[label]
        async with lock:
            while True:
                if stop_event is not None and stop_event.is_set():
                    return False, 0.0
                now = time.monotonic()
                cd_rem = st.cooldown_until - now
                if cd_rem > 0:
                    self._emit_status(all_labels)
                    await asyncio.sleep(min(0.25, cd_rem))
                    continue

                wait_rem = st.next_slot_at - now
                if wait_rem > 0.005:
                    await asyncio.sleep(min(0.25, wait_rem))
                    continue

                return True, self._reserve_slot(st, time.monotonic())

    def record_success(
        self,
        label: str,
        started_at: float,
        all_labels: list[str] | None = None,
    ) -> None:
        st = self._state(label)
        now = time.monotonic()
        self._prune_window(st, now)

        # Устаревший запрос, стартовавший до софт-бана, не должен сбрасывать кулдаун.
        if started_at < st.ban_set_at:
            return

        if st.soft_ban_streak > 0 or st.cooldown_until > 0.0:
            st.soft_ban_streak = 0
            st.cooldown_until = 0.0
            log.info("pacer recovered [%s]: rate=%.2f/s", label, st.rate_rps)

        st.ok_since_adjust += 1
        dt_adj = now - st.last_adjust_at
        old_rate = st.rate_rps

        if st.ceiling_rps is None:
            # Фаза 1 (Slow Start): быстро находим потолок любого IP (×1.35 каждые 8с).
            if dt_adj >= 8.0 and st.ok_since_adjust >= 10:
                st.last_good_rps = st.rate_rps
                step = max(0.5, st.rate_rps * 0.35)
                st.rate_rps = min(self.max_rps, st.rate_rps + step)
        elif st.rate_rps < st.ceiling_rps * 0.90:
            # Фаза 2 (Бисекция): быстро возвращаемся к ~92% от известного потолка.
            if dt_adj >= 15.0 and st.ok_since_adjust >= 10:
                target = st.ceiling_rps * 0.92
                step = max(0.15, (target - st.rate_rps) * 0.45)
                st.rate_rps = min(target, st.rate_rps + step)
        else:
            # Фаза 3 (Стабильный режим): пробуем +3% после 5 минут без ошибок.
            if (now - st.last_error_at) >= 300.0 and dt_adj >= 300.0 and st.ok_since_adjust >= 30:
                step = max(0.10, st.rate_rps * 0.03)
                st.rate_rps = min(self.max_rps, st.rate_rps + step)

        if abs(st.rate_rps - old_rate) > 1e-6:
            st.last_adjust_at = now
            st.ok_since_adjust = 0
            self._dirty = True
            log.info(
                "pacer speed up [%s]: %.2f -> %.2f/s (ceiling=%s)",
                label,
                old_rate,
                st.rate_rps,
                f"{st.ceiling_rps:.2f}/s" if st.ceiling_rps else "none",
            )
            self.save()

        self._sync_slow_flag(all_labels)
        self._emit_status(all_labels)

    def record_error(
        self,
        label: str,
        reason: str,
        started_at: float,
        is_rate_limit: bool = True,
        all_labels: list[str] | None = None,
    ) -> float:
        """Фиксирует ошибку прокси. Возвращает длительность кулдауна (сек)."""
        st = self._state(label)
        now = time.monotonic()
        self._prune_window(st, now)

        # Запросы из той же самой волны, улетевшие ДО начала кулдауна,
        # не должны повторно резать скорость и раздувать streak.
        if started_at < st.ban_set_at:
            return max(0.0, st.cooldown_until - now)

        old_rate = st.rate_rps
        win_elapsed = min(self.window_s, max(now - st.first_sent_at, 5.0)) if st.first_sent_at else 5.0
        obs_rps = len(st.sent_times) / win_elapsed if st.sent_times else old_rate
        # Если с запуска прокси прошло >= 30с и есть >= 10 запросов, 60с окно точно отражает
        # реальную скорость, на которой Fragment сработал.
        has_window = (now - st.first_sent_at) >= 30.0 and len(st.sent_times) >= 10
        obs_clamped = max(self.min_rps, min(self.max_rps, obs_rps))

        if is_rate_limit:
            if st.soft_ban_streak >= 1 and has_window:
                # Повторный 302 во время слива того же 60с окна: НЕ занижаем потолок ниже obs_rps.
                if st.ceiling_rps is None:
                    st.ceiling_rps = obs_clamped
                else:
                    st.ceiling_rps = min(st.ceiling_rps, obs_clamped)
                st.rate_rps = max(self.min_rps, min(old_rate, obs_clamped * 0.90))
            elif st.ceiling_rps is None:
                if has_window:
                    st.ceiling_rps = obs_clamped
                    st.rate_rps = max(self.min_rps, obs_clamped * 0.90)
                else:
                    # Холодный старт (< 30с): делим интервал между чистым шагом и скоростью бана.
                    st.ceiling_rps = max(self.min_rps, min(self.max_rps, old_rate))
                    if 0.0 < st.last_good_rps < old_rate:
                        st.rate_rps = max(self.min_rps, (st.last_good_rps + old_rate) * 0.48)
                    else:
                        st.rate_rps = max(self.min_rps, old_rate * 0.70)
            else:
                hit_rps = obs_clamped if has_window else max(self.min_rps, min(self.max_rps, old_rate))
                st.ceiling_rps = min(st.ceiling_rps, hit_rps)
                st.rate_rps = max(self.min_rps, min(old_rate, hit_rps) * 0.88)
            st.soft_ban_streak += 1
            cooldown = min(6.0 * st.soft_ban_streak, 24.0)
        else:
            # Сетевой таймаут / обрыв сокета — мягкий откат без жёсткого снижения потолка.
            st.soft_ban_streak += 1
            cooldown = min(3.0 * st.soft_ban_streak, 12.0)

        st.ban_set_at = now
        st.last_error_at = now
        st.last_adjust_at = now
        st.ok_since_adjust = 0
        st.cooldown_until = max(st.cooldown_until, now + cooldown)
        st.next_slot_at = max(st.next_slot_at, st.cooldown_until)
        self._dirty = True
        self.save(force=True)

        log.warning(
            "pacer backoff [%s]: reason=%s obs=%.2f/s rate %.2f->%.2f/s ceiling=%s streak=%d cooldown=%.1fs",
            label,
            reason,
            obs_rps,
            old_rate,
            st.rate_rps,
            f"{st.ceiling_rps:.2f}/s" if st.ceiling_rps else "none",
            st.soft_ban_streak,
            cooldown,
        )
        self._sync_slow_flag(all_labels)
        self._emit_status(all_labels)
        return cooldown
