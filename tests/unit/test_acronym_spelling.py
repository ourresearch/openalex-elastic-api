"""oxjob #3640: a works search for an abbreviation typed in capitals (`US Army`) also finds it
written with periods (`U.S. Army`); see SearchOpenAlex.acronym_spelling. No ES: the keyword lookup
is stubbed.
"""
import json

import pytest

from core.search import SearchOpenAlex, full_search_query


@pytest.fixture(autouse=True)
def no_keyword_lookup(monkeypatch):
    import core.keyword_search as ks
    monkeypatch.setattr(ks, "lookup", lambda spans, *_: {s: [] for s in spans})
    ks.keyword_record.cache_clear()
    yield
    ks.keyword_record.cache_clear()


def _dump(q):
    return json.dumps(q.to_dict(), ensure_ascii=False)


def _variant(terms, **kw):
    v = SearchOpenAlex(search_terms=terms, primary_field="display_name", works_text=True, **kw).acronym_spelling()
    return None if v is None else v.search_terms


@pytest.mark.parametrize(
    "typed, other",
    [
        ("US Army", "U.S. Army"),
        ("NH", "N.H."),
        ("JA Jiménez", "J.A. Jiménez"),
        ("USA", "U.S.A."),
        ('"US Army" history', '"U.S. Army" history'),  # inside a phrase too
        ("(US OR UK) AND trade", "(U.S. OR U.K.) AND trade"),  # operators stay operators
        ("US and U.K.", "U.S. and U.K."),  # a dotted one stays as typed
        ("THE IMPACT OF AI", "THE IMPACT OF A.I."),  # stop words in capitals are words
    ],
)
def test_other_spelling(typed, other):
    assert _variant(typed) == other


@pytest.mark.parametrize(
    "terms",
    [
        "machine learning",  # no capitals
        "us army",  # lower case: the pronoun as likely as the country
        "U.S. Army",  # typed with periods: runs as typed (`us`, the pronoun)
        "D.C. schools",  # ... (`dc`, dendritic cells)
        "U.K trade",  # the last period left off
        "Climate Change",  # a capitalized word is a word
        "CRISPR",  # six letters: never written with periods
        "US-led coalition",  # glued to a hyphen
        "US's role",  # an apostrophe
        "UK*",  # a wildcard
        "DNA methyl*",  # a wildcard elsewhere: its expansion would run twice
        "US2 receptor",  # glued to a digit
        "US NOT UK",  # OR-ing spellings under NOT lets one through
        "NOT US",
    ],
)
def test_no_variant(terms):
    assert _variant(terms) is None


def test_never_over_full_text():
    s = SearchOpenAlex(search_terms="US Army", primary_field="display_name", secondary_field="abstract",
                       tertiary_field="fulltext", combine_fields=True, works_text=True)
    v = s.acronym_spelling()
    assert (v.primary_field, v.secondary_field, v.tertiary_field) == ("display_name", "abstract", None)
    assert SearchOpenAlex(search_terms="US Army", primary_field="fulltext", works_text=True).acronym_spelling() is None


def test_works_search_carries_both_spellings():
    body = _dump(full_search_query("works", "US Army"))
    assert '"dis_max"' in body and "US Army" in body and "U.S. Army" in body


def test_only_works_searches():
    assert "M.I.T." not in _dump(full_search_query("institutions", "MIT"))
    assert SearchOpenAlex(search_terms="US Army", primary_field="display_name").acronym_spelling() is None


def test_no_variant_on_semantic_author_or_affiliation_search():
    assert _variant("US Army", is_semantic_query=True) is None
    assert _variant("JA Smith", is_author_name_query=True) is None
    assert _variant("CNRS UMR") is not None
    assert SearchOpenAlex(
        search_terms="CNRS UMR", primary_field="authorships.raw_affiliation_strings", works_text=True
    ).acronym_spelling() is None
