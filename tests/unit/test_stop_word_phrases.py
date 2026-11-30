"""Stop words inside quotes count (oxjob #1883).

The stemmed works text fields drop Lucene's English stop words, so a quoted phrase of
stop words matched nothing ("To be or not to be": 0 titles vs 3,844 exact) and a stop
word inside a phrase matched any word ("vitamin A deficiency" 23,738 vs 3,142). Such
phrases now run on the title/abstract `.no_stem` subfields, each phrase on its own so the
search's other terms stay stemmed (oxjob #2302), and a plain search of only stop words
("It") runs on those fields.
Searches that read fulltext (search=, fulltext.search) are left as they were (cost).

Shape tests only (no ES): `.to_dict()` of the emitted query.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

try:  # the real settings when they load; a stub only for the ES URL otherwise
    import settings  # noqa: F401
except Exception:
    sys.modules["settings"] = type(sys)("settings")
    sys.modules["settings"].ES_URL_WALDEN = "http://localhost:9200"

from core.keyword_search import STOP_EN
from core.search import SearchOpenAlex, only_stop_words, stop_word_phrases_on_exact_fields


def needs_exact_phrase(terms):
    """True when the search sends a phrase to the exact twin."""
    return stop_word_phrases_on_exact_fields(terms, ["display_name"], ".no_stem") != terms


def _q(terms, primary="display_name", secondary=None, tertiary=None, combine=False, works=True):
    s = SearchOpenAlex(
        search_terms=terms,
        primary_field=primary,
        secondary_field=secondary,
        tertiary_field=tertiary,
        combine_fields=combine,
        works_text=works,
    )
    return s.build_query(skip_citation_boost=True).to_dict()


def _query_strings(node):
    out = []
    if isinstance(node, dict):
        if "query_string" in node:
            out.append(node["query_string"])
        for v in node.values():
            out += _query_strings(v)
    elif isinstance(node, list):
        for v in node:
            out += _query_strings(v)
    return out


def _fields(node):
    """Every field name a match / match_phrase / multi_match clause reads."""
    out = set()
    if isinstance(node, dict):
        for kind in ("match", "match_phrase"):
            if kind in node:
                out |= set(node[kind].keys())
        if "multi_match" in node:
            out |= {f.split("^")[0] for f in node["multi_match"]["fields"]}
        for v in node.values():
            out |= _fields(v)
    elif isinstance(node, list):
        for v in node:
            out |= _fields(v)
    return out


def test_stop_list_is_lucenes_english_set():
    assert len(STOP_EN) == 33
    assert {"a", "to", "be", "or", "not", "such", "as", "it", "is", "there", "no"} <= STOP_EN


class TestDetection:
    def test_short_phrase_with_stop_word(self):
        assert needs_exact_phrase('"To be or not to be"')
        assert needs_exact_phrase('"vitamin A deficiency"')
        assert needs_exact_phrase('cancer AND "quality of life"')
        assert needs_exact_phrase('"the effect of exercise on the quality of life"')  # 4 content words

    def test_long_phrase_keeps_stemmed_field(self):
        # a pasted title is pinned down by its own words
        assert not needs_exact_phrase('"IL-38 reprograms macrophage metabolism to restrain NLRP3"')
        assert not needs_exact_phrase('"quality of life of patients with chronic kidney disease"')

    def test_phrase_without_stop_word(self):
        assert not needs_exact_phrase('"machine learning"')
        assert not needs_exact_phrase("to be or not to be")  # not quoted
        assert not needs_exact_phrase('"it\'s complicated"')  # it's is one token

    def test_phrase_already_on_a_field_is_left_alone(self):
        # the keyword rule's own clauses (core/keyword_search.py with_keywords)
        assert not needs_exact_phrase('keywords.id:"https://openalex.org/keywords/a"')

    def test_only_stop_words(self):
        assert only_stop_words("It")
        assert only_stop_words("To be")
        assert not only_stop_words("To be continued")
        assert not only_stop_words("")


def _as_typed(terms, **kwargs):
    """True when every query_string of the search runs the terms as typed."""
    qs = _query_strings(_q(terms, **kwargs))
    return bool(qs) and all(q["query"] == terms for q in qs)


class TestQuotedPhrases:
    def test_title_phrase_with_stop_words_uses_no_stem(self):
        qs = _query_strings(_q('"To be or not to be"'))
        assert qs and qs[0]["query"] == 'display_name.no_stem:"To be or not to be"'

    def test_title_phrase_without_stop_words_unchanged(self):
        assert _as_typed('"machine learning"')

    def test_title_and_abstract_phrase(self):
        qs = _query_strings(_q('"not at all"', secondary="abstract", combine=True))
        assert len(qs) == 1
        assert qs[0]["fields"] == ["display_name", "abstract^0.1"]
        assert qs[0]["query"] == '(display_name.no_stem:"not at all" OR abstract.no_stem:"not at all"^0.1)'

    def test_fulltext_search_unchanged(self):
        # search= / fulltext.search read fulltext, whose .no_stem phrases cost 5x the ES time
        for combine in (True, False):
            assert _as_typed('"vitamin A deficiency"', secondary="abstract", tertiary="fulltext", combine=combine)

    def test_abstract_phrase(self):
        qs = _query_strings(_q('"not at all"', primary="abstract"))
        assert qs and all(q["query"] == 'abstract.no_stem:"not at all"' for q in qs)

    def test_boolean_with_stop_word_phrase(self):
        qs = _query_strings(_q('"quality of life" AND cancer'))
        assert qs and qs[0]["query"] == 'display_name.no_stem:"quality of life" AND cancer'

    def test_non_works_index_unchanged(self):
        assert _as_typed('"journal of the"', works=False)

    def test_other_fields_unchanged(self):
        # raw affiliation strings, entity alternates: no .no_stem sibling to fall back to
        # (works' own alternate_titles has one since oxjob #1610, so the stand-in is another name field)
        assert _as_typed('"University of Oxford"', primary="display_name", secondary="display_name_alternatives")

    def test_exact_search_unchanged(self):
        assert _as_typed('"To be or not to be"', primary="display_name.no_stem")


class TestStopWordsOnly:
    def test_plain_stop_words_run_on_no_stem(self):
        assert _fields(_q("To be")) == {"display_name.no_stem"}

    def test_plain_stop_words_title_and_abstract(self):
        f = _fields(_q("It", secondary="abstract", combine=True))
        assert f == {"display_name.no_stem", "abstract.no_stem"}

    def test_plain_stop_words_with_fulltext_unchanged(self):
        f = _fields(_q("It", secondary="abstract", tertiary="fulltext", combine=True))
        assert f == {"display_name", "abstract", "fulltext"}

    def test_plain_with_a_content_word_unchanged(self):
        assert _fields(_q("To be continued")) == {"display_name"}

    def test_negated_stop_words(self):
        q = _q("NOT it")
        assert "display_name.no_stem" in json.dumps(q)

    def test_non_works_unchanged(self):
        assert _fields(_q("The", works=False)) == {"display_name"}


class TestPerPhrase:
    """Only the phrases that need their stop words run on the `.no_stem` fields; the other
    quoted terms of the same search keep stemming (oxjob #2302). Live 29 Nov 2026,
    title_and_abstract.search: "unconsciousness" alone found 126,827 works and OR "loss of
    consciousness" 33,305, because the stop-word phrase turned stemming off for both."""

    def test_or_with_a_stop_word_phrase_keeps_the_other_term_stemmed(self):
        qs = _query_strings(_q('"unconsciousness" OR "loss of consciousness"', secondary="abstract", combine=True))
        assert len(qs) == 1
        assert qs[0]["fields"] == ["display_name", "abstract^0.1"]
        assert qs[0]["query"] == (
            '"unconsciousness" OR '
            '(display_name.no_stem:"loss of consciousness" OR abstract.no_stem:"loss of consciousness"^0.1)'
        )

    def test_title_or_keeps_the_other_term_stemmed(self):
        qs = _query_strings(_q('"unconsciousness" OR "loss of consciousness"'))
        assert qs[0]["query"] == '"unconsciousness" OR display_name.no_stem:"loss of consciousness"'

    def test_alternate_titles_use_their_own_twin(self):
        s = SearchOpenAlex('"coma" OR "loss of consciousness"', primary_field="display_name",
                           works_text=True, alternate_titles=True)
        by_field = {q["default_field"]: q["query"] for q in _query_strings(s.build_query(skip_citation_boost=True).to_dict())}
        assert by_field["alternate_titles"] == '"coma" OR alternate_titles.no_stem:"loss of consciousness"'

    def test_proximity_slop_stays_with_its_phrase(self):
        qs = _query_strings(_q('"coma" AND "loss of consciousness"~3', secondary="abstract", combine=True))
        assert qs[0]["query"] == (
            '"coma" AND (display_name.no_stem:"loss of consciousness"~3'
            ' OR abstract.no_stem:"loss of consciousness"~3^0.1)'
        )

    def test_long_phrase_beside_a_short_one_keeps_stemming(self):
        long_title = '"quality of life of patients with chronic kidney disease"'
        qs = _query_strings(_q(f'{long_title} OR "vitamin A deficiency"'))
        assert qs[0]["query"] == f'{long_title} OR display_name.no_stem:"vitamin A deficiency"'
