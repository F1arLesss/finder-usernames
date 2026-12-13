"""Скоринг юзернеймов: баллы и теги-причины оценки.

Правила (ровно как в задаче):
  длина 5 (или 4 для Fragment)                     +30
  длина 6                                          +15
  нет цифр и подчёркиваний                         +20
  словарное слово / слово + трендовый аффикс       +40
  палиндром, ритмичная маска или <=3 уникальных    +25
  идеальное чередование CVCVC / VCVCV              +15
  нечитаемые сочетания                             -50

Уведомление отправляется только если score >= MIN_SCORE (config).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .beauty import (
    NATURAL_CONSONANT_RUNS,
    has_perfect_alternation,
    is_palindrome,
    is_structured,
    letter_runs,
    rhythmic_shape,
    unique_letter_count,
)

NATURAL_RUNS = NATURAL_CONSONANT_RUNS

__all__ = [
    "Score",
    "Scorer",
    "is_palindrome",
    "rhythmic_shape",
    "unique_letter_count",
    "has_perfect_alternation",
]


@dataclass(slots=True)
class Score:
    value: int
    tags: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:  # удобно для условий
        return self.value > 0


def is_unreadable(name: str) -> bool:
    for kind, run in letter_runs(name):
        if kind == "c" and len(run) > 2 and run not in NATURAL_RUNS:
            return True
        if kind == "v" and len(run) > 2:
            return True
    # Повтор символа считаем мусором только для букв:
    # повторяющиеся цифры (x0000, a7777) — это намеренный цифровой паттерн.
    for i in range(len(name) - 3):
        chunk = name[i : i + 4]
        if len(set(chunk)) == 1 and chunk[0].isalpha():
            return True
    return False


class Scorer:
    """Считает балл. Словарь и аффиксы загружаются один раз."""

    def __init__(
        self,
        words: list[str] | tuple[str, ...] = (),
        prefixes: list[str] | tuple[str, ...] = (),
        suffixes: list[str] | tuple[str, ...] = (),
        min_score: int = 50,
    ) -> None:
        self.words = {w.lower() for w in words}
        self.prefixes = tuple(sorted({p.lower() for p in prefixes}, key=len, reverse=True))
        self.suffixes = tuple(sorted({s.lower() for s in suffixes}, key=len, reverse=True))
        self.min_score = min_score

    # --------------------- словарные проверки --------------------- #
    def dictionary_hit(self, name: str) -> str | None:
        """Возвращает описание совпадения со словарём либо None."""
        if not self.words:
            return None
        if name in self.words:
            return "словарное слово"

        for prefix in self.prefixes:
            if not name.startswith(prefix):
                continue
            rest = name[len(prefix) :]
            if rest in self.words:
                return "слово + трендовая приставка"
            for suffix in self.suffixes:
                if rest.endswith(suffix) and rest[: -len(suffix)] in self.words:
                    return "слово + приставка и суффикс"

        for suffix in self.suffixes:
            if not name.endswith(suffix):
                continue
            stem = name[: -len(suffix)]
            if stem in self.words:
                return "слово + трендовый суффикс"
        return None

    # --------------------------- подсчёт --------------------------- #
    def score(self, name: str) -> Score:
        name = name.lower()
        tags: list[str] = []
        value = 0

        length = len(name)
        if length == 5:
            value += 30
            tags.append("длина 5")
        elif length == 4:
            value += 30
            tags.append("длина 4 (Fragment)")
        elif length == 6:
            value += 15
            tags.append("длина 6")

        has_noise = any(ch.isdigit() for ch in name) or "_" in name
        if not has_noise:
            value += 20
            tags.append("без цифр и _")

        dictionary = self.dictionary_hit(name)
        if dictionary:
            value += 40
            tags.append(dictionary)

        rhythm_tag = None
        if is_palindrome(name):
            rhythm_tag = "палиндром"
        elif rhythmic_shape(name):
            rhythm_tag = f"ритм {rhythmic_shape(name)}"
        elif unique_letter_count(name) <= 3:
            rhythm_tag = "≤3 уникальных букв"
        if rhythm_tag:
            value += 25
            tags.append(rhythm_tag)

        if has_perfect_alternation(name):
            value += 15
            tags.append("чередование CVCVC/VCVCV")

        if is_unreadable(name):
            value -= 50
            tags.append("нечитаемое сочетание")

        return Score(value=value, tags=tags)

    @property
    def threshold(self) -> int:
        return self.min_score

    def passes(self, name: str) -> bool:
        return self.score(name).value >= self.min_score
