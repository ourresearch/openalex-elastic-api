"""oxjob #2753: a search holding a half-space (ZWNJ, U+200C) finds the word however it is written.

Persian writes a half-space inside many words. The index keeps it inside the token, but a
search deleted it, so a word written with one was found by no spelling (249,599 works'
abstracts, 20,329 titles). build_query now runs such a search with each word or phrase that
holds a joiner spelled three ways, ORed: joiners deleted (what it ran before), kept, and the
half-space as a space (a phrase of the parts). A search typed without a joiner is unchanged.
Live match / no-match checks on a scratch index: oxjobs #2753 work/half_space_fixtures.py.
No ES here: the keyword lookup is stubbed.
"""
import json

import pytest

from core.search import (
    SearchOpenAlex, full_search_query, half_space_spellings, normalize_search_input,
    scoped_search_query, works_keyword_search_query,
)

ZWNJ = chr(0x200C)


def z(text):
    """`|` written as the half-space: z("سرمایه|گذاری") is the word with its ZWNJ."""
    return text.replace("|", ZWNJ)


WORD = z("سرمایه|گذاری")  # investment
JOINED = "سرمایهگذاری"
SPACED = "سرمایه گذاری"
GROUP = f'({JOINED} OR {WORD} OR "{SPACED}")'


@pytest.fixture(autouse=True)
def no_keyword_lookup(monkeypatch):
    import core.keyword_search as ks
    monkeypatch.setattr(ks, "lookup", lambda spans, *_: {s: [] for s in spans})
    ks.keyword_record.cache_clear()
    yield
    ks.keyword_record.cache_clear()


def _dump(q):
    return json.dumps(q.to_dict(), ensure_ascii=False)


def test_normalize_deletes_joiners_unless_asked():
    assert normalize_search_input(WORD) == JOINED
    assert normalize_search_input(WORD, keep_joiners=True) == WORD


@pytest.mark.parametrize(
    "typed, spelled",
    [
        (WORD, GROUP),
        (f"{WORD} بانک", f"{GROUP} بانک"),  # other words stay as typed
        (f"بانک NOT {WORD}", f"بانک NOT {GROUP}"),  # NOT applies to every spelling
        (f"بانک AND NOT({WORD})", f"بانک AND NOT({GROUP})"),
        (f"NOT {WORD}", f"NOT {GROUP}"),
        (f"{WORD} {z('داده|ها')}", f'{GROUP} (دادهها OR {z("داده|ها")} OR "داده ها")'),  # each word on its own
        (f'"{WORD} خارجی"', f'("{JOINED} خارجی" OR "{WORD} خارجی" OR "{SPACED} خارجی")'),  # a phrase whole
        (f'"{WORD} خارجی"~3', f'("{JOINED} خارجی"~3 OR "{WORD} خارجی"~3 OR "{SPACED} خارجی"~3)'),
        (f"{WORD}(بانک)", f"{GROUP}(بانک)"),  # parentheses glued on
        (z("گونه||های"), f'(گونههای OR {z("گونه||های")} OR "گونه های")'),  # a doubled half-space is one space
        (f"{WORD}*", f"({JOINED}* OR {WORD}* OR (سرمایه AND گذاری*))"),  # a wildcard: parts ANDed, no phrase
        (z("می|شو*"), z("(میشو* OR می|شو*)")),  # the wildcard part keeps under 3 letters: no parts
        (f"{WORD}:بانک", f"{GROUP} بانک"),  # the cleaner's `:` is a space first
        # None: nothing to spell, so the search runs as typed with its joiners deleted, as before #2753
        (z("بانک | مالی"), None),  # a lone half-space
        (z("بانک OR| مالی"), None),  # an operator with a joiner stays an operator
        (z("بانک |*"), None),  # no letter left
        (f'"{WORD} خارجی"*', None),  # anything but ~N glued after a phrase
        (f'"{WORD} خارج*"', None),  # a wildcard phrase keeps the typed spelling
        (f"{WORD}~1", None),
        (z("expres|sion"), z("(expression OR expres|sion)")),  # no Arabic-script half-space: no spaced form
        (f'"{WORD}', f" {GROUP}"),  # a stray quote becomes a space (pair_quotes)
    ],
)
def test_half_space_spellings(typed, spelled):
    assert half_space_spellings(typed) == spelled


@pytest.mark.parametrize("terms", ["machine learning", JOINED, SPACED, "", z(" | ")])
def test_no_joiner_no_spelling(terms):
    assert half_space_spellings(terms) is None


def test_search_runs_the_spelled_terms():
    s = SearchOpenAlex(search_terms=WORD, primary_field="display_name", secondary_field="abstract")
    assert s.search_terms == JOINED and s.typed_with_joiners == WORD
    spelled = s.half_space_search()
    assert spelled.search_terms == GROUP and spelled.keep_joiners
    assert spelled.half_space_search() is None
    # copies keep the joiners (nested builders, alternate titles)
    assert spelled._copy(primary_field="abstract").search_terms == GROUP
    body = _dump(s.build_query(skip_citation_boost=True))
    assert JOINED in body and WORD in body and SPACED in body


def test_whole_query_not_excludes_every_spelling():
    s = SearchOpenAlex(search_terms=f"NOT {WORD}", primary_field="display_name")
    must_not = s.build_query(skip_citation_boost=True).to_dict()["bool"]["must_not"]
    body = json.dumps(must_not, ensure_ascii=False)
    assert JOINED in body and WORD in body and SPACED in body


@pytest.mark.parametrize(
    "build",
    [
        lambda t: full_search_query("works", t),
        lambda t: full_search_query("sources", t),
        lambda t: full_search_query("authors", t),
        # the abstract.search filter door (core/fields.py SearchField builds this)
        lambda t: SearchOpenAlex(search_terms=t, primary_field="abstract", works_text=True,
                                 alternate_titles=True).build_query(),
        lambda t: scoped_search_query(t, "title", "exact"),
        lambda t: scoped_search_query(t, "title_and_abstract", "default"),
        lambda t: works_keyword_search_query(t, "default", with_fulltext=True),
    ],
)
def test_every_door_carries_the_spellings(build):
    body = _dump(build(WORD))
    assert JOINED in body and WORD in body and SPACED in body


def test_keyword_hit_beside_a_half_space_word(monkeypatch):
    # A keyword the search names still joins the query; the half-space word keeps its spellings.
    import core.keyword_search as ks
    monkeypatch.setattr(ks, "lookup", lambda spans, *_: {
        s: ([{"id": "https://openalex.org/keywords/machine-learning", "display_name": "Machine learning"}]
            if s == "machine learning" else []) for s in spans})
    ks.keyword_record.cache_clear()
    body = _dump(works_keyword_search_query(f"{WORD} machine learning", "default", with_fulltext=True))
    assert JOINED in body and WORD in body and SPACED in body
    assert "keywords/machine-learning" in body


def test_semantic_search_is_unchanged():
    s = SearchOpenAlex(search_terms=WORD, is_semantic_query=True)
    assert s.half_space_search() is None
    assert s.search_terms == JOINED
