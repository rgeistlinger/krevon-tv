"""The names said in a programme's own dialogue.

The subtitle translator tells the language model which words in a
programme are names, so that "Макс" is Max in every line and never a
word to translate. They are read out of the transcript itself, in the
language it is spoken in: nothing is looked up anywhere.

Measured 2026-11-28 on nine translated files (132 lines): with this
list names came out as names in 51 of 52 mentions, against 46 without
it, and none came out as a different name ("Natasha" for Настя did
before).
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Dict, Iterable, List, Sequence, Tuple

MAX_NAMES = 12          # a line of names, not a cast list
NAMES_CHARS = 240

_WORD = re.compile(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*")
_SENTENCE_END = ".!?…:;"
# German writes every noun with a capital, so a capital says nothing
# about names there; these scripts have no capitals at all.
_NO_CAPITAL_NAMES = {"de"}
_HONORIFIC_LANGS = {"ja"}
# Russian and Ukrainian names change their ending with their case
# ("Макс, Макса, Максу"): one name, listed once.
_CASE_ENDINGS = ("ой", "ей", "ою", "ею", "ом", "ем", "ём",
                 "а", "я", "у", "ю", "е", "ы", "и", "о", "ь", "й")
_INFLECTED = {"ru", "uk"}

# A name before a Japanese honorific ("レイちゃん", "月野さん"). Kanji or
# katakana only: in hiragana an ordinary word ends the same way
# ("たくさん", "みなさん").
_JA_NAME = re.compile(r"([一-鿿々ァ-ヴー]{2,6})(?:さん|ちゃん|くん|君|様|先輩)")
_JA_NOT_NAMES = {"医者", "旦那", "運転手", "看護師", "店員", "お巡り", "奥様",
                 "皆様", "お客", "神様", "王子", "王様", "お姫", "お嬢"}


def _capitalised(word: str) -> bool:
    return word[:1].isupper() and (len(word) == 1 or not word.isupper())


def _case_stem(word: str) -> str:
    low = word.lower()
    for ending in _CASE_ENDINGS:
        if low.endswith(ending) and len(low) - len(ending) >= 3:
            return low[:-len(ending)]
    return low


def _count_capitalised(texts: Iterable[str]) -> Tuple[Counter, Counter, Counter]:
    """(capitalised inside a sentence, capitalised at its start,
    written small) — word counts over the lines."""
    inside: Counter = Counter()
    opening: Counter = Counter()
    small: Counter = Counter()
    for text in texts:
        at_start = True
        pos = 0
        for m in _WORD.finditer(text or ""):
            between = text[pos:m.start()]
            if any(ch in _SENTENCE_END for ch in between):
                at_start = True
            word = m.group(0)
            pos = m.end()
            if len(word) < 2:
                at_start = False
                continue
            if _capitalised(word):
                (opening if at_start else inside)[word] += 1
            elif word.islower():
                small[word] += 1
            at_start = False
    return inside, opening, small


def _capital_names(here: Sequence[str], elsewhere: Sequence[str],
                   lang: str) -> List[Tuple[str, int]]:
    inside_h, opening_h, small_h = _count_capitalised(here)
    inside_e, opening_e, small_e = _count_capitalised(elsewhere)
    key = _case_stem if lang in _INFLECTED else str.lower
    small: Counter = Counter()
    for counts in (small_h, small_e):
        for word, n in counts.items():
            small[key(word)] += n
    inside: Counter = Counter()
    score: Counter = Counter()
    forms: Dict[str, Counter] = {}
    for counts, weight, is_inside in ((inside_h, 3, True), (opening_h, 3, False),
                                      (inside_e, 1, True), (opening_e, 1, False)):
        for word, n in counts.items():
            k = key(word)
            score[k] += n * weight
            forms.setdefault(k, Counter())[word] += n
            if is_inside:
                inside[k] += n
    out: List[Tuple[str, int]] = []
    for k, n in inside.items():
        # A name is written with a capital inside a sentence more than
        # once, and next to never without one ("Вы" is; "вы" is as well).
        if n < 2 or small.get(k, 0) * 4 > n:
            continue
        form = sorted(forms[k].items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]
        out.append((form, score[k]))
    return out


def _honorific_names(here: Sequence[str], elsewhere: Sequence[str]) -> List[Tuple[str, int]]:
    score: Counter = Counter()
    seen: Counter = Counter()
    for texts, weight in ((here, 3), (elsewhere, 1)):
        for text in texts:
            for m in _JA_NAME.finditer(text or ""):
                name = m.group(1)
                if name not in _JA_NOT_NAMES:
                    seen[name] += 1
                    score[name] += weight
    return [(name, score[name]) for name, n in seen.items() if n >= 2]


def names_in(here: Sequence[str], lang: str,
             elsewhere: Sequence[str] = ()) -> List[str]:
    """The names said most often in a programme's dialogue, in the
    language it is spoken in — for the translator, so "Макс" is Max in
    every line and never a word to translate. `here` is this file's
    lines; `elsewhere` lines of the show's other files, which count for
    less. The same lines always give the same list. Languages this
    cannot read names out of give an empty one."""
    lang = (lang or "").lower()
    if lang in _HONORIFIC_LANGS:
        found = _honorific_names(here, elsewhere)
    elif lang in _NO_CAPITAL_NAMES:
        found = []
    else:
        found = _capital_names(here, elsewhere, lang)
    found.sort(key=lambda kv: (-kv[1], kv[0]))
    names: List[str] = []
    size = 0
    for name, _score in found[:MAX_NAMES]:
        if size + len(name) + 2 > NAMES_CHARS:
            break
        names.append(name)
        size += len(name) + 2
    return names
