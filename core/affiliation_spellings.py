"""One spelling finds the others in raw affiliation strings (oxjob #3396).

The index keeps `U.M.R.` as one token (`u.m.r`) and `UMR5635` as one
token (`umr5635`), so a search for `UMR 5635` found neither, and `CNRS` missed the 44K works
whose address says only `C.N.R.S.` (13 Dec 2026). affiliation_spellings() writes each word of a
search as an OR of its spellings, so either one finds both:

- an abbreviation with and without periods: `UMR` <-> `U.M.R.`, `US` <-> `U.S.`
- a word and the number after it, apart or joined: `UMR 5635` <-> `UMR5635`, `U 1234` <-> `U1234`

`CNRS UMR 5635` -> `(CNRS OR C.N.R.S) (((UMR OR U.M.R) AND 5635) OR UMR5635)`. Each word is
spelled on its own, so an address that writes one word one way and the next another way is
found, and NOT excludes every spelling. `cnrs` gets the same spellings as `CNRS`; a capitalized word
(`Paris`, `Lab`) is a name, never an abbreviation. Only for affiliation strings: in titles and abstracts `U.S.` without its
periods is the word "us". An abbreviation whose letters spell a stop word (`O.R.`) has no other
spelling, for the same reason.

A search for words near each other (`"UMR"~3~"Lyon"`) runs as typed.

shortcut: done in the query because the index can't change today. When the works index is next
rebuilt, an analyzer that drops an abbreviation's periods and splits letters from digits
replaces this file.
"""
import re
from itertools import product

from core.keyword_search import STOP_EN

_LETTER = "A-Za-zÀ-ÖØ-öø-ɏЀ-ӿ"
_WITH_PERIODS_RE = re.compile(rf"[{_LETTER}](?:\.[{_LETTER}]){{1,6}}\.?")
_SHORT_WORD_RE = re.compile(rf"[{_LETTER}]{{2,7}}")
_WORD_RE = re.compile(rf"[{_LETTER}]{{1,12}}")
_NUMBER_RE = re.compile(r"\d{1,6}")
_JOINED_RE = re.compile(rf"([{_LETTER}]{{1,12}})(\d{{1,6}})")

# A quoted phrase with whatever is glued after it (`~3`, `~3~"Lyon"`), a parenthesis, or a run
# of other text.
_UNIT_RE = re.compile(r'(?:"[^"]*"[^\s()"]*)+|[()]|[^\s()"]+')
_PHRASE_RE = re.compile(r'"([^"]*)"(~\d+)?')
# Punctuation the tokenizer splits at: `CNRS-UMR`, `Lyon,France`, but not the comma of `1,234`.
_SPLIT_RE = re.compile(r"[-\u2010-\u2015&|+]|(?<!\d)[,;]|[,;](?!\d)")
_OPERATORS = ("AND", "OR", "NOT")
# Little words of the other languages addresses are written in: `de` is not `D.E.`
_LITTLE_WORDS = STOP_EN | set("al am au aux da das de degli dei del della den der des di die do dos du e el en et "
                              "for für il im la las le les lo los och og per por sur um und une van von y zu zur".split())

# A run of words longer than this is a pasted address: it already says how it is written.
MAX_WORDS = 12
MAX_PHRASE_FORMS = 16
# A list this long (about 300 quoted lab codes) runs as typed.
MAX_QUERY_LENGTH = 20_000


def _words(text, in_phrase=False):
    """The words of `text`, or None when it holds anything but plain words and numbers
    (a wildcard, an apostrophe, `1,234`): that text keeps its typed form. So does `Eugene,OR,USA`,
    whose state would become an operator."""
    words = []
    for word in _SPLIT_RE.sub(" ", text).split():
        if not _WITH_PERIODS_RE.fullmatch(word):
            word = word.strip(".")
        if not word:
            continue
        if not all(ch.isalnum() or ch == "." for ch in word):
            return None
        if word in _OPERATORS and not in_phrase:
            return None
        words.append(word)
    return words


def _periods(word):
    """[word, its other spelling with or without periods], or [word] when it has none."""
    if _WITH_PERIODS_RE.fullmatch(word):
        word, joined = word.rstrip("."), word.replace(".", "")
        return [word] if joined.lower() in STOP_EN else [word, joined]
    if _SHORT_WORD_RE.fullmatch(word) and not word.istitle() and word.lower() not in _LITTLE_WORDS:
        return [word, ".".join(word)]
    return [word]


def _takes_number(word, following):
    """True when `word` and the number after it are also written as one word."""
    joined = word.replace(".", "")
    return bool(_WORD_RE.fullmatch(joined)) and joined.lower() not in STOP_EN and bool(_NUMBER_RE.fullmatch(following))


def _any_of(forms):
    return forms[0] if len(forms) == 1 else "(" + " OR ".join(forms) + ")"


def _spell_words(words):
    """Words side by side (all must match) -> their query text, and whether any was spelled."""
    out, i, spelled = [], 0, False
    while i < len(words):
        word = words[i]
        forms = _periods(word)
        joined = _JOINED_RE.fullmatch(word)
        if i + 1 < len(words) and _takes_number(word, words[i + 1]):
            number = words[i + 1]
            out.append(f"(({_any_of(forms)} AND {number}) OR {word.replace('.', '')}{number})")
            spelled = True
            i += 2
            continue
        if joined and joined.group(1).lower() not in STOP_EN:
            forms = [word] + [f'"{form} {joined.group(2)}"' for form in _periods(joined.group(1))]
        spelled = spelled or len(forms) > 1
        out.append(_any_of(forms))
        i += 1
    return out, spelled


def _spell_phrase(words):
    """Every spelling of a quoted phrase, the typed one first."""
    slots, i = [], 0
    while i < len(words):
        word = words[i]
        joined = _JOINED_RE.fullmatch(word)
        if i + 1 < len(words) and _takes_number(word, words[i + 1]):
            number = words[i + 1]
            slots.append([f"{form} {number}" for form in _periods(word)] + [f"{word.replace('.', '')}{number}"])
            i += 2
            continue
        if joined and joined.group(1).lower() not in STOP_EN:
            slots.append([word] + [f"{form} {joined.group(2)}" for form in _periods(joined.group(1))])
        else:
            slots.append(_periods(word))
        i += 1
    size = 1
    for slot in slots:
        size *= len(slot)
    if size <= MAX_PHRASE_FORMS:
        forms = product(*slots)
    else:
        # shortcut: too many mixes to list, so one word at a time, then every word's other
        # spelling at once; an address that mixes two of them differently is missed.
        typed = [slot[0] for slot in slots]
        forms = [typed]
        for at, slot in enumerate(slots):
            forms += [typed[:at] + [form] + typed[at + 1:] for form in slot[1:]]
        forms.append([slot[-1] for slot in slots])
    return list(dict.fromkeys(" ".join(form) for form in forms))[:MAX_PHRASE_FORMS]


def affiliation_spellings(text):
    """`text`, a search whose quotes are already paired, with each word written as an OR of its
    spellings; None when no word has another one."""
    if not text or "\\" in text:
        return None
    out, run, spelled = [], [], False

    def end_run():
        nonlocal spelled
        if not run:
            return
        words = [word for _, unit_words in run for word in unit_words]
        if len(words) <= MAX_WORDS:
            parts, changed = _spell_words(words)
        else:
            changed = False
        out.extend(parts if changed else [typed for typed, _ in run])
        spelled = spelled or changed
        run.clear()

    after_not = False
    for unit in _UNIT_RE.findall(text):
        phrase = _PHRASE_RE.fullmatch(unit)
        if unit in _OPERATORS or unit in "()":
            end_run()
            out.append(unit)
            after_not = unit == "NOT"
            continue
        words = _words(phrase.group(1), in_phrase=True) if phrase else _words(unit)
        if not words or (unit.startswith('"') and phrase is None) or len(words) > MAX_WORDS:
            end_run()
            out.append(unit)
        elif phrase:
            end_run()
            forms = _spell_phrase(words)
            if len(forms) > 1:
                slop = phrase.group(2) or ""
                out.append(_any_of([f'"{form}"{slop}' for form in forms]))
                spelled = True
            else:
                out.append(unit)
        elif after_not:
            # NOT takes the one word beside it: `NOT UMR 5635` still asks for 5635.
            parts, changed = _spell_words(words)
            out.append("(" + " ".join(parts) + ")" if changed else unit)
            spelled = spelled or changed
        else:
            run.append((unit, words))
        after_not = False
    end_run()
    query = " ".join(out)
    return query if spelled and len(query) <= MAX_QUERY_LENGTH else None
