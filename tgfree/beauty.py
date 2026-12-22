"""Генерация «красивых» ников и фильтры чистоты (до сетевых запросов).

Режимы:
  phonetic   — фонетические «брендовые» слова по маскам CVCVC / VCVCV / CVCCV
  patterns   — палиндромы, ритмичные маски (ABABA, AABAA, ABBBA, ABCAB),
               цифровые паттерны (x0000, a7777, v1000)
  dictionary — слова из words.txt со «трендовыми» суффиксами и приставками
  mixed      — случайно чередует все три вида
"""

from __future__ import annotations

import random
import re
import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

VOWELS = "aeiouy"

# «Тяжёлые» буквы, которые портят фонетику бренда.
HEAVY_CONSONANTS = set("qxzjw")

PHONETIC_CONSONANTS = "".join(
    ch for ch in string.ascii_lowercase if ch not in VOWELS and ch not in HEAVY_CONSONANTS
)

PHONETIC_MASKS = ("CVCVC", "VCVCV", "CVCCV")
RHYTHMIC_MASKS = ("ABABA", "AABAA", "ABBBA", "ABCAB")

# Естественные сочетания согласных, которые не считаются «нечитаемыми».
NATURAL_CONSONANT_RUNS = frozenset(
    {
        "str", "sch", "chr", "thr", "spr", "shr", "scr", "spl", "squ", "phr",
        "nth", "rst", "sts", "tch", "dge", "ght", "sph", "cks", "mpt", "nds",
        "ngs", "rds", "rks", "rts", "lms", "lps", "lts", "nks", "nts", "ps",
        "ts", "ds", "ks", "ls", "ms", "ns", "rs",
    }
)


def is_vowel(ch: str) -> bool:
    return ch in VOWELS


def is_consonant(ch: str) -> bool:
    return ch.isalpha() and ch not in VOWELS


# --------------------------------------------------------------------------- #
# структура ника: палиндромы, ритмичные маски, чередование
# --------------------------------------------------------------------------- #
RHYTHMIC_SHAPES = ("ABABA", "AABAA", "ABBBA", "ABCAB")

_RE_CVCVC = re.compile(r"^[bcdfghklmnprstv][aeiou][bcdfghklmnprstv][aeiou][bcdfghklmnprstv]$")
_RE_VCVCV = re.compile(r"^[aeiou][bcdfghklmnprstv][aeiou][bcdfghklmnprstv][aeiou]$")


def is_palindrome(name: str) -> bool:
    return len(name) >= 3 and name == name[::-1]


def rhythmic_shape(name: str) -> str | None:
    """Определяет ритмичную маску: ABABA, AABAA, ABBBA, ABCAB."""
    if not name.isalpha():
        return None
    # Больше 10 разных букв маску не описать — такие ники ритмичными не являются.
    if len(set(name)) > 10:
        return None
    mapping: dict[str, str] = {}
    alphabet = "ABCDEFGHIJ"
    labels = []
    for ch in name:
        if ch not in mapping:
            mapping[ch] = alphabet[len(mapping)]
        labels.append(mapping[ch])
    shape = "".join(labels)
    return shape if shape in RHYTHMIC_SHAPES else None


def unique_letter_count(name: str) -> int:
    return len({ch for ch in name if ch.isalpha()})


def has_perfect_alternation(name: str) -> bool:
    return bool(_RE_CVCVC.match(name) or _RE_VCVCV.match(name))


def is_structured(name: str) -> bool:
    """Ник с осмысленной структурой — для таких не действует правило доли гласных.

    Иначе палиндромы вроде «aboba» (3 гласных из 5 = 60%) отсеивались бы
    правилом 35–55%, хотя сами по себе они как раз «красивые».
    """
    return bool(
        is_palindrome(name) or rhythmic_shape(name) or has_perfect_alternation(name)
    )


def count_vowel_ratio(name: str) -> float:
    letters = [ch for ch in name if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for ch in letters if ch in VOWELS) / len(letters)


def letter_runs(name: str) -> list[tuple[str, str]]:
    """Максимальные серии гласных/согласных: [('c','str'), ('v','ee'), ...]."""
    runs: list[tuple[str, str]] = []
    i = 0
    while i < len(name):
        if not name[i].isalpha():
            i += 1
            continue
        kind = "v" if name[i] in VOWELS else "c"
        j = i
        while j < len(name) and name[j].isalpha() and ("v" if name[j] in VOWELS else "c") == kind:
            j += 1
        runs.append((kind, name[i:j]))
        i = j
    return runs


# --------------------------------------------------------------------------- #
# фильтры чистоты
# --------------------------------------------------------------------------- #
@dataclass
class Filters:
    """Ограничения на форму ника (задаются флагами CLI)."""

    lengths: tuple[int, ...] = (5, 6)
    allow_digits: bool = False
    allow_underscore: bool = False
    no_trailing_underscore: bool = True
    starts_with: str | None = None
    ends_with: str | None = None
    contains: str | None = None
    exclude_bot_suffix: bool = True

    def accepts(self, name: str) -> tuple[bool, str]:
        """Фильтры по форме. Длину проверяет PurityRules — там режимные исключения."""
        if not name:
            return False, "пусто"
        if name[-1] == "_" and self.no_trailing_underscore:
            return False, "подчёркивание в конце"
        if self.starts_with and not name.startswith(self.starts_with):
            return False, "приставка"
        if self.ends_with and not name.endswith(self.ends_with):
            return False, "суффикс"
        if self.contains and self.contains not in name:
            return False, "подстрока"
        if self.exclude_bot_suffix and name.endswith("bot") and len(name) > 3:
            return False, "bot-суффикс"
        return True, ""


@dataclass
class PurityRules:
    lengths: tuple[int, ...]
    # Длины, разрешённые только для словарных вариантов (7-8+).
    long_lengths: tuple[int, ...] = ()
    # Длины, которые проверяются исключительно через Fragment (4 символа).
    fragment_lengths: tuple[int, ...] = (4,)
    allow_digits: bool = False
    allow_underscore: bool = False
    vowel_ratio: tuple[float, float] = (0.35, 0.55)
    max_consonant_run: int = 2
    max_vowel_run: int = 2
    natural_runs: frozenset[str] = field(default_factory=lambda: NATURAL_CONSONANT_RUNS)
    # Цифровые паттерны не подчиняются правилу доли гласных.
    check_vowel_ratio: bool = True

    def check(self, name: str) -> tuple[bool, str]:
        """(проходит ли фильтр, причина отказа)."""
        if not name:
            return False, "пусто"

        length = len(name)
        if length not in self.lengths:
            if length in self.fragment_lengths:
                pass  # короткие ники проверяются только через Fragment
            elif length in self.long_lengths:
                pass  # длинные ники допустимы для словарных вариантов
            else:
                return False, "длина"

        has_digit = any(ch.isdigit() for ch in name)
        if has_digit and not self.allow_digits:
            return False, "цифры"
        if "_" in name and not self.allow_underscore:
            return False, "подчёркивание"
        if not any(ch.isalpha() for ch in name):
            return False, "нет букв"

        if not has_digit:
            # Для структурных ников (палиндром, ритм-маска, чередование)
            # правило доли гласных не применяется.
            if not is_structured(name):
                if length == 4:
                    # В 4 символах доли кратны 25% — общее правило 35–55%
                    # слишком строгое (0% и 25% отсекали бы половину).
                    # Требуем ровно 2 гласных из 4.
                    if sum(1 for ch in name if ch in VOWELS) != 2:
                        return False, "доля гласных"
                else:
                    ratio = count_vowel_ratio(name)
                    lo, hi = self.vowel_ratio
                    if not (lo <= ratio <= hi):
                        return False, "доля гласных"

        # В 4 символах места мало: 3 согласных подряд — это почти весь ник,
        # поэтому для коротких ников допускаем на одну серию длиннее.
        max_c = self.max_consonant_run + 1 if length <= 4 else self.max_consonant_run
        max_v = self.max_vowel_run + 1 if length <= 4 else self.max_vowel_run
        for kind, run in letter_runs(name):
            if kind == "c" and len(run) > max_c:
                if run not in self.natural_runs:
                    return False, "3+ согласных подряд"
            if kind == "v" and len(run) > max_v:
                return False, "3+ гласных подряд"
        return True, ""


def purity_for_mode(mode: str, lengths: tuple[int, ...]) -> PurityRules:
    """Правила чистоты под конкретный режим генерации.

    Длины:
      5-6     — основные, работают во всех режимах;
      4       — только проверка через Fragment (в Telegram таких ников нет);
      7-9     — только словарные варианты (слово + приставка/суффикс),
                и только если пользователь сам запросил такую длину.

    В режимах patterns/mixed бывают цифровые варианты (x0000, a7777) — для них
    разрешаем цифры. Правило доли гласных при этом не применяется к никам
    с цифрами (см. PurityRules.check), но работает для чисто буквенных.
    """
    allow_digits = mode in ("patterns", "mixed")
    wants_long = any(7 <= n <= 9 for n in lengths)
    long_lengths = tuple(range(7, 10)) if (mode in ("dictionary", "mixed") and wants_long) else ()
    return PurityRules(
        lengths=lengths,
        long_lengths=long_lengths,
        fragment_lengths=(4,),
        allow_digits=allow_digits,
        allow_underscore=False,
        check_vowel_ratio=True,
    )


# --------------------------------------------------------------------------- #
# генераторы
# --------------------------------------------------------------------------- #
def phonetic_names(lengths: tuple[int, ...], rng: random.Random) -> Iterator[str]:
    """Брендовые слова по маскам CVCVC / VCVCV / CVCCV без q, x, z, j, w."""
    masks = [m for m in PHONETIC_MASKS if len(m) in lengths] or list(PHONETIC_MASKS)
    while True:
        mask = rng.choice(masks)
        name = "".join(
            rng.choice(PHONETIC_CONSONANTS) if ch == "C" else rng.choice(VOWELS)
            for ch in mask
        )
        yield name


def palindrome_names(lengths: tuple[int, ...], rng: random.Random) -> Iterator[str]:
    """Палиндромы: aboba, rotar (для длины 4 — abba)."""
    allowed = [n for n in lengths if n in (4, 5, 6)] or [5, 6]
    alphabet = "".join(ch for ch in string.ascii_lowercase if ch not in HEAVY_CONSONANTS)
    while True:
        n = rng.choice(allowed)
        if n == 4:
            # 4-символьный палиндром: гласная + согласная (иначе 4 согласных).
            first = rng.choice(VOWELS)
            second = rng.choice(PHONETIC_CONSONANTS)
            yield first + second + second + first
            continue
        core = [rng.choice(alphabet) for _ in range((n + 1) // 2)]
        tail = core[: n // 2][::-1]
        yield "".join(core + tail)


def rhythmic_names(lengths: tuple[int, ...], rng: random.Random) -> Iterator[str]:
    """Ритмичные маски: ABABA, AABAA, ABBBA, ABCAB (для длины 4 — ABAB, AABB)."""
    masks = [m for m in RHYTHMIC_MASKS if len(m) in lengths]
    if 4 in lengths:
        # AABB дал бы 4 согласных подряд — такие отсеиваются фильтром.
        masks += ["ABAB"]
    masks = masks or list(RHYTHMIC_MASKS)
    alphabet = "".join(ch for ch in string.ascii_lowercase if ch not in HEAVY_CONSONANTS)
    while True:
        mask = rng.choice(masks)
        mapping: dict[str, str] = {}
        chars = []
        for tag in mask:
            if tag not in mapping:
                if len(mask) == 4 and tag == "A":
                    # ABAB: первая буква — гласная, иначе получим 4 согласных.
                    mapping[tag] = rng.choice(VOWELS)
                elif len(mask) == 4 and tag == "B":
                    mapping[tag] = rng.choice(PHONETIC_CONSONANTS)
                else:
                    mapping[tag] = rng.choice(alphabet)
            chars.append(mapping[tag])
        yield "".join(chars)


def digit_pattern_names(lengths: tuple[int, ...], rng: random.Random) -> Iterator[str]:
    """Редкие цифровые комбинации: 1 буква + повторяющиеся или круглые цифры."""
    digit_lengths = [n - 1 for n in lengths if n in (4, 5, 6)] or [4, 5]
    while True:
        letter = rng.choice(PHONETIC_CONSONANTS)
        size = rng.choice(digit_lengths)
        if rng.random() < 0.6:
            digits = rng.choice("0123456789") * size          # a7777, x0000
        else:
            digits = rng.choice("12357") + "0" * (size - 1)   # v1000, v2000
        yield letter + digits


def pattern_names(lengths: tuple[int, ...], rng: random.Random) -> Iterator[str]:
    """Смесь палиндромов, ритмичных масок и цифровых паттернов."""
    caches = {
        "p": palindrome_names(lengths, rng),
        "r": rhythmic_names(lengths, rng),
        "d": digit_pattern_names(lengths, rng),
    }
    while True:
        yield next(caches[rng.choice("prd")])


def dictionary_names(
    words: list[str],
    prefixes: list[str],
    suffixes: list[str],
    rng: random.Random,
) -> Iterator[str]:
    """Слова из словаря + трендовые приставки и суффиксы."""
    while True:
        word = rng.choice(words)
        roll = rng.random()
        if roll < 0.32:
            yield word
        elif roll < 0.62:
            yield word + rng.choice(suffixes)
        elif roll < 0.84:
            yield rng.choice(prefixes) + word
        else:
            yield rng.choice(prefixes) + word + rng.choice(suffixes)


def mixed_names(
    lengths: tuple[int, ...],
    words: list[str],
    prefixes: list[str],
    suffixes: list[str],
    rng: random.Random,
) -> Iterator[str]:
    """Смешанный режим: каждый раз случайно выбирает один из трёх видов."""
    sources = {
        "phonetic": phonetic_names(lengths, rng),
        "patterns": pattern_names(lengths, rng),
        "dictionary": dictionary_names(words, prefixes, suffixes, rng),
    }
    while True:
        yield next(sources[rng.choice(list(sources))])


def random_names(
    lengths: tuple[int, ...],
    rng: random.Random,
    allow_digits: bool = True,
    allow_underscore: bool = False,
) -> Iterator[str]:
    """Полный рандом: случайные валидные ники Telegram без масок и словарей."""
    allowed = list(lengths) or [5, 6]
    first_pool = string.ascii_lowercase
    base_pool = string.ascii_lowercase + (string.digits if allow_digits else "")
    full_pool = base_pool + ("_" if allow_underscore else "")
    while True:
        n = rng.choice(allowed)
        chars = [rng.choice(first_pool)]
        for idx in range(1, n):
            is_last = idx == n - 1
            pool = base_pool if (not allow_underscore or is_last or chars[-1] == "_") else full_pool
            chars.append(rng.choice(pool))
        yield "".join(chars)


# --------------------------------------------------------------------------- #
# данные для словарного режима
# --------------------------------------------------------------------------- #
DEFAULT_PREFIXES = ["the", "my", "im", "real", "get", "go", "mr", "dr", "meta"]
DEFAULT_SUFFIXES = [
    "ai", "ton", "bot", "dev", "pay", "app", "gg", "hq", "io",
    "pro", "vip", "hub", "lab", "x",
]


def load_words(path: Path, fallback: Path | None = None) -> list[str]:
    """Читает словарь. Если файла нет — берёт встроенный минимум."""
    candidates = [path]
    if fallback is not None:
        candidates.append(fallback)
    for candidate in candidates:
        if candidate.exists():
            words = [
                line.strip().lower()
                for line in candidate.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            cleaned = [w for w in words if w.isalpha()]
            if cleaned:
                return cleaned
    return BUILTIN_WORDS


BUILTIN_WORDS = [
    "amber", "atlas", "aurora", "blaze", "breeze", "cedar", "coral", "crystal",
    "dash", "dawn", "drift", "echo", "ember", "falcon", "flame", "flint",
    "forge", "frost", "glow", "hazel", "ivory", "jade", "lumen", "lunar",
    "maple", "mist", "nova", "onyx", "opal", "orbit", "pearl", "pine",
    "pixel", "prism", "pulse", "quartz", "raven", "reef", "ridge", "river",
    "ruby", "sage", "silk", "slate", "solar", "spark", "star", "stone",
    "storm", "summit", "swift", "tide", "topaz", "trace", "vale", "vapor",
    "vivid", "wave", "willow", "zephyr", "zenith", "bloom", "canyon", "clover",
]
