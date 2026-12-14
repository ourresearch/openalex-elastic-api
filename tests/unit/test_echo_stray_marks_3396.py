"""The echo (`meta.x_query`), which openalex.org runs, reads a search with a lone mark the way
the engine does (oxjob #3396).

Live on 14 Dec 2026, before this fix: `policy OR law) AND climate` found 5.9M works and echoed
`law OR policy` (9.5M); `climate change" AND policy` found 214K and echoed a query for 0.
"""
import pytest

from core.search import repair_structure
from query_translation.oqo_canonicalizer import canonicalize_oqo
from query_translation.url_parser import parse_url_to_oqo

DOORS = ["title_and_abstract.search", "title_and_abstract.search.exact", "raw_affiliation_strings.search"]


def _echo(text, door="title_and_abstract.search"):
    return canonicalize_oqo(parse_url_to_oqo("works", filter_string=f"{door}:{text}")).to_dict()["filter_rows"]


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("typed, runs_as", [
    ("policy OR law) AND climate", "policy OR (law AND climate)"),
    ("policy AND (challenge OR barrier", "(policy AND challenge) OR barrier"),
    ("(policy OR law)) AND (climate", "(policy OR law) AND climate"),
    ("NOT (policy OR law", "(NOT policy) OR law"),
    ('"climate change AND policy', "climate change AND policy"),
    ('climate change" AND policy', "climate change AND policy"),
    ('"climate change" policy"', '"climate change" policy'),
    ('"lab (A" AND policy) OR law', '("lab (A" AND policy) OR law'),
    ("policy AND (law OR", "policy AND law"),
    ("AND policy AND law", "policy AND law"),
    ("(quaternary OR 1,1-disubstituted) AND policy", '(quaternary OR "1,1-disubstituted") AND policy'),
])
def test_echo_of_a_lone_mark_is_the_query_the_engine_runs(typed, runs_as, door):
    assert _echo(typed, door) == _echo(runs_as, door)


@pytest.mark.parametrize("typed, runs_as", [
    ('"climate AND health, policy', "climate AND health policy"),
    ('"climate AND 3,4-dimethyl', 'climate AND "3,4-dimethyl"'),
])
def test_a_comma_after_a_lone_quote_is_still_read(typed, runs_as):
    # openalex.org sends the whole text as one parameter, so its commas reach the parser
    rows = [canonicalize_oqo(parse_url_to_oqo("works", scoped_searches={"search.title_and_abstract": t}))
            .to_dict()["filter_rows"] for t in (typed, runs_as)]
    assert rows[0] == rows[1]


def test_plain_words_with_a_digit_comma_keep_their_last_word():
    door = "title_and_abstract.search.exact"
    assert "not" in [row["value"] for row in _echo("1,000 patients not", door)]


@pytest.mark.parametrize("text", [
    "(policy OR law) AND climate",
    '"climate change" AND (policy OR law) NOT "a (b"',
    '"deep learning"~3 AND x',
    '"a"~3~"b"',
    "policy AND (law OR (climate AND energy))",
])
def test_a_search_whose_marks_pair_up_is_read_as_typed(text):
    assert repair_structure(text) == text


@pytest.mark.parametrize("text", ["climate (change", "climate AND", "breast cancer)"])
def test_a_search_the_engine_runs_as_plain_words_stays_one_leaf(text):
    assert [row["value"] for row in _echo(text)] == [text]
