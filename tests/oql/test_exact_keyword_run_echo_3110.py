"""An exact search of several words that also finds keywords echoes no OQL rather than a
different query (oxjob #3110).

On `title_abstract_keywords.search.exact` and the broad `fulltext.search.exact` (search.exact=),
the words as typed also find the works carrying a keyword that a phrase of them names
(core/keyword_search.py, oxjob #1521). The echo split them into one search per word, which
finds only the keywords each single word names: live 10 Dec,
`title_abstract_keywords.search.exact:climate change adaptation` (2015-2019) 56,758 works,
its OQL echo `about ("adaptation" AND "change" AND "climate")` 25,935. OQL has no words for
the search as typed, so the value stays one leaf, the url leg carries it, and `oql` is null
with a reason (the #865 pattern). Other exact columns still split: there the words are the
same search one by one.

    PYTHONPATH=. pytest tests/oql/test_exact_keyword_run_echo_3110.py -q
"""
import pytest

from query_translation import oql_lang as L
from query_translation.oqo import LeafFilter, OQO
from query_translation.oqo_canonicalizer import canonicalize_oqo
from query_translation.url_parser import parse_url_to_oqo
from query_translation.x_query import build_x_query

KEYWORD_COLUMNS = ["title_abstract_keywords.search.exact", "fulltext.search.exact"]


def _rows(oqo):
    return oqo.to_dict()["filter_rows"]


@pytest.mark.parametrize("column", KEYWORD_COLUMNS)
def test_the_words_as_typed_stay_one_leaf(column):
    oqo = parse_url_to_oqo("works", filter_string=f"{column}:climate change adaptation")
    assert _rows(oqo) == [{"column_id": column, "value": "climate change adaptation", "operator": "has"}]
    assert _rows(canonicalize_oqo(oqo)) == _rows(oqo)


def test_search_exact_param_stays_one_leaf():
    oqo = parse_url_to_oqo("works", scoped_searches={"search.exact": "bone density"})
    assert _rows(oqo) == [{"column_id": "fulltext.search.exact", "value": "bone density", "operator": "has"}]


@pytest.mark.parametrize("column", KEYWORD_COLUMNS)
def test_echo_is_the_url_with_no_oql(column):
    oqo = parse_url_to_oqo("works", filter_string=f"{column}:climate change adaptation,publication_year:2015-2019")
    xq = build_x_query(oqo)
    assert xq["oql"] is None and xq["x_new_oql"] is None
    assert "climate change adaptation" in xq["oql_unavailable"]
    assert f"{column}:climate change adaptation" in xq["url"]
    # the url leg parses back to the same query
    back = parse_url_to_oqo("works", filter_string=xq["url"].split("filter=")[1])
    assert canonicalize_oqo(back).to_dict() == canonicalize_oqo(oqo).to_dict()


def test_negated_words_stay_one_negated_leaf():
    column = "title_abstract_keywords.search.exact"
    oqo = parse_url_to_oqo("works", filter_string=f"{column}:!climate change adaptation")
    assert _rows(oqo) == [{"column_id": column, "value": "climate change adaptation", "operator": "has",
                           "is_negated": True}]
    xq = build_x_query(oqo)
    assert xq["oql"] is None and xq["url"] == f"/works?filter={column}:%21climate change adaptation"


def test_a_direct_oqo_leaf_stays_one_leaf_and_says_why():
    oqo = OQO(get_rows="works", filter_rows=[
        LeafFilter(column_id="title_abstract_keywords.search.exact", value="climate change", operator="has")])
    canonical = canonicalize_oqo(oqo)
    assert len(canonical.filter_rows) == 1
    with pytest.raises(L.OQLError) as err:
        L.render(canonical)
    assert err.value.code == "OQL_NO_EXACT_KEYWORD_RUN"


def test_oql_words_one_by_one_keep_their_url_form():
    """`("climate" AND "change")` is one search per word: its url leg is one clause per word,
    never the joined value, which is the other search there."""
    oqo = L.parse('works where title-abstract-keywords has ("climate" AND "change")')
    xq = build_x_query(oqo, sort_operands=False)
    assert xq["url"] == ("/works?filter=title_abstract_keywords.search.exact:climate,"
                         "title_abstract_keywords.search.exact:change")


def test_oql_negated_words_have_no_url_form():
    """`(NOT "a" OR NOT "b")` used to compact to `field:!a b`, which now reads as NOT of the words
    as typed (a different search on this column); the OR of negated words has no url form."""
    oqo = L.parse('works where title-abstract-keywords has (NOT "climate" OR NOT "change")')
    assert build_x_query(oqo)["url"] is None


@pytest.mark.parametrize("column, words", [
    ("display_name.search.exact", ["breast", "cancer"]),
    ("title_and_abstract.search.exact", ["breast", "cancer"]),
    ("abstract.search.exact", ["breast", "cancer"]),
])
def test_other_exact_columns_still_split(column, words):
    oqo = parse_url_to_oqo("works", filter_string=f"{column}:breast cancer")
    assert [r["value"] for r in _rows(oqo)] == words
    assert build_x_query(oqo)["oql"] is not None


def test_one_word_and_a_quoted_phrase_echo_as_before():
    column = "title_abstract_keywords.search.exact"
    one = build_x_query(parse_url_to_oqo("works", filter_string=f"{column}:adaptation"))
    assert one["x_new_oql"] == 'get works about "adaptation"'
    phrase = build_x_query(parse_url_to_oqo("works", filter_string=f'{column}:"climate change adaptation"'))
    assert phrase["x_new_oql"] == 'get works about "climate change adaptation"'
