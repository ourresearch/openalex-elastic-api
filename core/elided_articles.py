"""The elided forms of a French, Italian or Catalan word (oxjob #3960): `éducation` -> `l'éducation`, `d'éducation`...

The works index keeps a word glued to its elided article as one token, so the bare word never finds it. Until an
index rebuild takes the articles off, a search whose request filters language to these languages alone ORs the forms
in (settings.WORKS_ELIDED_ARTICLES; core/search.py writes them)."""
import contextlib
import contextvars
import functools
import re
import unicodedata

from core.keyword_search import STOP_EN, strip_accents

# shortcut: the articles that find nearly all: of the works Lucene's full elision lists add for 40 words of real titles,
# these add 99% (French), 99.9% (Catalan) and 94% (Italian). `qu'`, `s'`, `sull'`, `un'`... cost as much per search for
# little: real searches took 14% more Elasticsearch time with eight Italian articles and full text (29 Dec 2026).
ARTICLES = {
    "fr": "l d".split(),
    "it": "l dell nell d all".split(),
    "ca": "l d".split(),
}
# shortcut: a text that would gain more forms than this (a pasted title, a long review strategy) gets none; taking
# the articles off in the index is the fix.
MAX_FORMS = 160
WORD_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
LANGUAGE_PREFIX_RE = re.compile(r"^(?:https://openalex\.org/)?languages/")

_languages = contextvars.ContextVar("elided_article_languages", default=())


def languages():
    return _languages.get()


@contextlib.contextmanager
def within(languages):
    """Queries built inside are for works in these languages alone; () for any language."""
    token = _languages.set(tuple(languages))
    try:
        yield
    finally:
        _languages.reset(token)


def built_within(read):
    """Decorator: the function builds its queries within the languages `read` finds in its arguments."""
    def decorate(build):
        @functools.wraps(build)
        def wrapped(*args, **kwargs):
            with within(read(*args, **kwargs)):
                return build(*args, **kwargs)
        return wrapped
    return decorate


def _all_eliding(values):
    """The languages named, in ARTICLES order so every door writes one query; () if any other value is among them."""
    named = {LANGUAGE_PREFIX_RE.sub("", str(v).strip(" \"'").lower()) for v in values}
    return tuple(lang for lang in ARTICLES if lang in named) if named <= set(ARTICLES) else ()


def filter_languages(filter_params):
    """The languages a request's filter= narrows to, from its [{key: value}]; () unless all of them elide."""
    # A negated value keeps its `!`, so it names no language here.
    found = (_all_eliding(str(f["language"]).split("|")) for f in filter_params or () if "language" in f)
    return next(filter(None, found), ())


def row_languages(rows):
    """filter_languages, from an OQO's filter_rows."""
    def values(row):
        """The languages a leaf or an "or" of leaves names; [None] (no language) for any other row."""
        if getattr(row, "is_negated", False):
            return [None]
        if getattr(row, "join", None) == "or":
            return [v for child in row.filters for v in values(child)] or [None]
        is_language = getattr(row, "column_id", None) == "language" and getattr(row, "operator", None) in ("is", None)
        return [row.value] if is_language else [None]

    for row in rows or ():
        if getattr(row, "join", None) == "and" and not row.is_negated:
            found = row_languages(row.filters)
        else:
            found = _all_eliding(values(row))
        if found:
            return found
    return ()


def forms(word):
    """`word` behind each article of the current languages, or [] when it takes none: `éducation` -> `l'éducation`..."""
    if not languages():
        return []
    word = unicodedata.normalize("NFC", word).strip(",;.:!")
    folded = strip_accents(word).lower()  # as the index reads it, before it drops English stop words
    if (
        not WORD_RE.fullmatch(word) or len(word) < 2 or word in ("AND", "OR", "NOT")
        or folded[0] not in "aeiouyh" or not STOP_EN.isdisjoint((folded, folded.split("-")[0]))
    ):
        return []
    return [f"{article}'{word}" for article in dict.fromkeys(a for lang in languages() for a in ARTICLES[lang])]
