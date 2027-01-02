"""The other ways an author's name is written (oxjob #4051): `Montine TJ` finds Thomas Jude Montine.

PubMed and most reference lists write a surname and joined initials. An author search needs every
typed word in the profile's names, and those hold `T. J. Montine`, never the word `TJ`: 83 of 200
real searches written so found nobody, or only a stray profile. A degree or a title did the same
(`Carlos L. Arteaga, MD`, `Dr. Ingrid Vos`). Read at query time, so no index changes.
"""
import re

# Compared without dots, in lower case. Not `MA`, `MS`, `DO` or `BA`: in `García López, MA` they are initials.
DEGREES = set(
    "md phd mph msc bsc mba dphil dsc scd pharmd bpharm dds dmd mbbs mbchb dnp drph edd psyd"
    " facs facc facp frcp frcs frcr mrcp".split()
)
DEGREES_AFTER_COMMA = DEGREES | set("dr prof professor rn msn mse meng jd llm dvm esq n/a".split())
TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms"}
# A pasted author list or sentence is no name to respell.
MAX_WORDS = 12

# `T`, `T.`, `TJ`, `T.J.`, `J.-P.`
_INITIALS_RE = re.compile(r"[^\W\d_](?:[.\-\u2010]{0,2}[^\W\d_]){0,2}\.?")
MAX_INITIALS = 3


def _initials(word):
    """The letters of a word of initials: `T.J.` -> `TJ`; "" for any other word."""
    letters = "".join(c for c in word if c.isalpha())
    return letters if letters.isupper() and _INITIALS_RE.fullmatch(word) else ""


def ends_with_initials(text):
    """True when what stands before the last word (`Montine TJ`, `Montine T J`) is typed to its end."""
    words = text.split()
    return bool(words) and bool(_initials(words[-1].strip(",;")))


def _is_title(word):
    """`Dr`, `Dr.` and `DR.`; not `MS` or `D.R.`, which are initials."""
    return word.rstrip(".").lower() in TITLES and (word.endswith(".") or not word.isupper())


def _is_degree(word, after_comma):
    """`MD`, `M.D.,PhD`; `Md` only after a comma: it is short for Mohammed too."""
    known = DEGREES_AFTER_COMMA if after_comma else DEGREES
    return all(
        part.replace(".", "").lower() in known and (after_comma or part != "Md") for part in word.strip(",;").split(",")
    )


def without_titles(text):
    """The name without the titles before it and the degrees after it; as typed if that leaves under two words."""
    words = text.split()
    while words and _is_title(words[0]):
        words = words[1:]
    while len(words) > 1 and _is_degree(words[-1], after_comma=words[-2].endswith(",")):
        words = words[:-1]
    name = " ".join(words).strip(" ,;")
    return name if len(name.split()) > 1 else " ".join(text.split())


def initials_spellings(text):
    """A surname with two or three initials, before or after it, the other ways profiles write it; [] for any
    other name. `Montine TJ` -> T J Montine, Montine T J, T.J. Montine, Montine T.J."""
    words = [word.strip(",;") for word in text.split()]
    words = [word for word in words if word]
    for backwards in (True, False):
        letters, rest = "", list(words)
        while len(rest) > 1:
            found = _initials(rest[-1] if backwards else rest[0])
            if not found or len(letters + found) > MAX_INITIALS:
                break
            letters = found + letters if backwards else letters + found
            rest = rest[:-1] if backwards else rest[1:]
        surname = " ".join(rest)
        if len(letters) < 2 or len(rest) > 3 or not re.search(r"[^\W\d_]{2}", surname):
            continue
        # `LI XU` is a whole name in capitals, not a surname and initials; `MONTINE TJ` and `LI X U` are.
        joined = len(words) - len(rest) < len(letters)
        if surname.isupper() and joined and re.search("[AEIOUY]", letters):
            continue
        spaced, dotted = " ".join(letters), ".".join(letters) + "."
        spellings = [f"{spaced} {surname}", f"{surname} {spaced}", f"{dotted} {surname}", f"{surname} {dotted}"]
        return [spelling for spelling in spellings if spelling != text]
    return []


def author_name_spellings(text):
    """(the name without its titles and degrees, the other ways its initials are written)."""
    if len(text.split()) > MAX_WORDS:
        return " ".join(text.split()), []
    name = without_titles(text)
    spellings = initials_spellings(name)
    if not spellings and len(name.split()) == 2:
        spellings = initials_spellings(text)  # the MD of `de Vries MD` may be initials
    return name, spellings
