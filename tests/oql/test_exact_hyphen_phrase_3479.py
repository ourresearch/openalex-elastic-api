"""A quoted single word the engine splits (`"post-growth"`) stays a phrase in OQL (oxjob #3479).

On `.search.exact` the engine reads bare `post-growth` as post AND growth anywhere in the text
and `"post-growth"` as the phrase: live 15 Dec 2026, title_and_abstract.search.exact
`post-growth` 310,714 works, `"post-growth"` 5,938, `post growth` = `post-growth` on every
column measured. OQL dropped the quotes of a quoted single token on exact columns (the
column suffix was thought to carry it), so `title-abstract has ("post-growth")` ran as
post AND growth with no warning (ZD 29970: systematic-review strings 10-30x too broad).

Now a quoted token the analyzer splits (hyphen, dash, slash, colon, `+`, `=`, `^`) keeps its
quotes at every door, and a BARE one is the AND of its words, split like a bare run of
words (#633). A word the analyzer keeps whole (`"don't"`, `"U.S."`, `"cat"`) and a
wildcard (`"meta-analy*"`, #2860) stay bare as before.

    PYTHONPATH=. pytest tests/oql/test_exact_hyphen_phrase_3479.py -q
"""
import pytest

from query_translation import oql_lang as L
from query_translation.oqo_canonicalizer import canonicalize_oqo
from query_translation.oql_parser import parse_oql_to_oqo
from query_translation.url_parser import parse_url_to_oqo
from query_translation.url_renderer import render_oqo_to_url
from query_translation.x_query import build_x_query

TA = "title_and_abstract.search.exact"
TAK = "title_abstract_keywords.search.exact"
TERMS = ["post-growth", "more-than-human", "well-being", "co-management", "APP/PS1", "COVID-19"]


def _rows(oqo):
    return oqo.to_dict()["filter_rows"]


def _same(a, b):
    """The same query, leaf order aside (the OQL parse orders leaves canonically)."""
    return canonicalize_oqo(a).to_dict() == canonicalize_oqo(b).to_dict()


# --- the analyzer's words ---------------------------------------------------------

@pytest.mark.parametrize("value,words", [
    ("post-growth", ["post", "growth"]),
    ("more-than-human", ["more", "than", "human"]),
    ("post–growth", ["post", "growth"]),      # en dash
    ("APP/PS1", ["APP", "PS1"]),
    ("a:b", ["a", "b"]),
    ("x+y", ["x", "y"]),
    ("covid-19's", ["covid", "19's"]),
    ("machine^3", ["machine", "3"]),
])
def test_split_tokens(value, words):
    assert L.exact_token_words(value) == words


@pytest.mark.parametrize("value", [
    "cat", "don't", "U.S.", "E.coli", "3.5", "5,000", "x_y", "C++", "learning:", "-treatment",
    "meta-analy*", "post-gr?wth", '"post-growth"', "post growth", "", None,
])
def test_one_word_or_not_a_token(value):
    assert L.exact_token_words(value) is None


# --- the OQL door -------------------------------------------------------------------

@pytest.mark.parametrize("term", TERMS)
@pytest.mark.parametrize("column,word", [(TA, "title-abstract"), (TAK, "title-abstract-keywords"),
                                         ("display_name.search.exact", "title")])
def test_quoted_split_token_keeps_its_quotes(term, column, word):
    oqo = parse_oql_to_oqo(f'get works where {word} has ("{term}")')
    assert _rows(oqo) == [{"column_id": column, "value": f'"{term}"', "operator": "has"}]
    assert render_oqo_to_url(oqo)["filter"] == f'{column}:"{term}"'


@pytest.mark.parametrize("term", ["cat", "don't", "U.S."])
def test_quoted_single_word_stays_bare(term):
    oqo = parse_oql_to_oqo(f'get works where title-abstract has ("{term}")')
    assert _rows(oqo) == [{"column_id": TA, "value": term, "operator": "has"}]


def test_quoted_hyphenated_wildcard_is_unchanged():
    oqo = parse_oql_to_oqo('get works where title-abstract has ("meta-analy*")')
    assert _rows(oqo) == [{"column_id": TA, "value": "meta-analy*", "operator": "has"}]


def test_stemmed_and_phrase_forms_are_unchanged():
    assert _rows(parse_oql_to_oqo('get works where title-abstract has (stemmed "post-growth")')) == [
        {"column_id": "title_and_abstract.search", "value": '"post-growth"', "operator": "has"}]
    assert _rows(parse_oql_to_oqo('get works where title-abstract has ("post growth")')) == [
        {"column_id": TA, "value": '"post growth"', "operator": "has"}]


def test_negated_and_in_a_boolean():
    oqo = parse_oql_to_oqo('get works where title-abstract has (not "post-growth" and ("well-being" or degrowth))')
    rows = _rows(oqo)
    leaves = [rows[0]] + rows[1]["filters"]
    assert leaves[0] == {"column_id": TA, "value": '"post-growth"', "operator": "has", "is_negated": True}
    assert leaves[1] == {"column_id": TA, "value": '"well-being"', "operator": "has"}


# --- the URL door and the echo -------------------------------------------------------

@pytest.mark.parametrize("term", TERMS)
def test_url_quoted_token_keeps_its_quotes_and_round_trips(term):
    oqo = parse_url_to_oqo("works", filter_string=f'{TA}:"{term}"')
    assert _rows(oqo) == [{"column_id": TA, "value": f'"{term}"', "operator": "has"}]
    assert _rows(canonicalize_oqo(oqo)) == _rows(oqo)
    xq = build_x_query(oqo)
    assert f'"{term}"' in xq["oql"]
    assert _same(parse_oql_to_oqo(xq["oql"]), oqo)


def test_url_bare_token_is_the_and_of_its_words():
    oqo = parse_url_to_oqo("works", filter_string=f"{TA}:post-growth")
    assert _rows(oqo) == [{"column_id": TA, "value": "post", "operator": "has"},
                          {"column_id": TA, "value": "growth", "operator": "has"}]
    xq = build_x_query(oqo)
    assert '"post-growth"' not in xq["oql"]
    assert _same(parse_oql_to_oqo(xq["oql"]), oqo)


def test_url_bare_token_in_a_run_splits_into_all_its_words():
    oqo = parse_url_to_oqo("works", filter_string=f"{TA}:post-growth economy")
    assert [r["value"] for r in _rows(oqo)] == ["post", "growth", "economy"]


def test_url_negated_bare_token_is_de_morgan():
    oqo = parse_url_to_oqo("works", filter_string=f"{TA}:!post-growth")
    assert _rows(oqo) == [{"join": "or", "filters": [
        {"column_id": TA, "value": "post", "operator": "has", "is_negated": True},
        {"column_id": TA, "value": "growth", "operator": "has", "is_negated": True}]}]
    xq = build_x_query(oqo)
    assert _same(parse_oql_to_oqo(xq["oql"]), oqo)


def test_url_bare_token_on_a_keyword_column_stays_one_leaf_with_no_oql():
    # there the token as typed also finds a keyword it names (oxjob #3110)
    oqo = parse_url_to_oqo("works", filter_string=f"{TAK}:post-growth")
    assert _rows(oqo) == [{"column_id": TAK, "value": "post-growth", "operator": "has"}]
    xq = build_x_query(oqo)
    assert xq["oql"] is None and "post-growth" in xq["oql_unavailable"]


def test_direct_oqo_bare_leaf_renders_as_its_words():
    # a direct OQO leaf that skipped canonicalization renders faithfully too
    from query_translation.oqo import LeafFilter, OQO
    oqo = OQO(get_rows="works", filter_rows=[LeafFilter(column_id=TA, value="post-growth", operator="has")])
    oql = L.render(oqo)
    assert '("post" and "growth")' in oql
    neg = OQO(get_rows="works", filter_rows=[LeafFilter(column_id=TA, value="post-growth", operator="has",
                                                        is_negated=True)])
    assert '(not "post" or not "growth")' in L.render(neg)


# --- the `about` door (ZD 30216) -----------------------------------------------------

def test_about_quoted_split_token_keeps_its_quotes():
    oqo = parse_oql_to_oqo('get works about ("eco-therapy")')
    assert _rows(oqo) == [{"column_id": TAK, "value": '"eco-therapy"', "operator": "has"}]
    assert render_oqo_to_url(oqo)["filter"] == f'{TAK}:"eco-therapy"'


def test_about_quoted_split_token_inside_a_boolean_zd30216():
    oqo = parse_oql_to_oqo('get reviews about ((stemmed "mental health" OR depression OR anxiety OR PTSD OR trauma)'
                           ' AND (stemmed "nature-based" OR "eco-therapy") AND student)')
    branch = next(r for r in _rows(oqo) if r.get("join") == "or" and any("nature" in str(f.get("value"))
                                                                        for f in r["filters"]))
    assert branch["filters"] == [
        {"column_id": "title_abstract_keywords.search", "value": '"nature-based"', "operator": "has"},
        {"column_id": TAK, "value": '"eco-therapy"', "operator": "has"}]
