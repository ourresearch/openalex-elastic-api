"""oxjob #3430: institutions, sources, publishers and funders are found with or without small words.

`The University of Oxford` found nothing (the index keeps small words and every typed word had to
match), and `Economic and Political Weekly` is stored with `&`. No ES here.
"""
import json

import pytest

from autocomplete.full import build_full_search_query
from autocomplete.shared import exact_match_query, name_prefix_query
from core.name_search import full_name_query, is_name_search_index, looser_names, name_spellings
from core.search import full_search_query
from elasticsearch_dsl import Search
from institutions.fields import fields_dict as institution_fields
from topics.fields import fields_dict as topic_fields


@pytest.mark.parametrize(
    "typed, looser",
    [
        ("The University of Oxford", [("University of Oxford", 1), ("University Oxford", 0.1)]),
        ("Economic and Political Weekly", [("Economic Political Weekly", 1)]),
        ("Texas A and M University", [("Texas A M University", 1)]),  # `A` is a label here
        ("Physical Review A", []),
        ("University of York", [("University York", 0.1)]),
        ("British journal of psychiatry. Supplement, The",
         [("British journal of psychiatry. Supplement,", 1), ("British journal psychiatry. Supplement,", 0.1)]),
        ("University of", []),  # not every university
        ("The", []),
        ("Nature", []),
    ],
)
def test_looser_names(typed, looser):
    assert looser_names(typed) == looser


def test_name_spellings():
    assert name_spellings("The Science  and Nature") == ["Science and Nature", "Science & Nature"]
    assert name_spellings("Economic & Political Weekly") == ["Economic & Political Weekly", "Economic and Political Weekly"]
    assert name_spellings("the") == ["the"]
    assert name_spellings("The &") == ["The &"]
    assert name_spellings("A & M") == ["A & M", "A and M"]
    assert name_spellings("An International Journal") == ["An International Journal"]


def test_full_name_with_or_without_the():
    terms = [c["term"]["display_name.keyword"]["value"] for c in full_name_query("the lancet").to_dict()["bool"]["should"]]
    assert terms == ["lancet", "The lancet"]


def test_text_too_long_for_a_case_blind_term_matches_no_whole_name():
    # Elasticsearch answers 400 past 1,000 characters; here that was an HTTP 500.
    assert "case_insensitive" not in _dump(full_name_query("The " + "x" * 3500))
    assert "case_insensitive" not in _dump(exact_match_query(["display_name.keyword"], "x" * 3500))


def _dump(query):
    return json.dumps(query.to_dict())


@pytest.mark.parametrize("index", ["institutions", "sources", "publishers-v6", "funders-v3"])
def test_name_search_has_the_looser_name(index):
    body = _dump(full_search_query(index, "The University of Oxford"))
    assert '"query": "The University of Oxford"' in body
    assert '"query": "University of Oxford"' in body
    assert '"display_name.keyword"' in body


@pytest.mark.parametrize("index", ["authors-v23", "topics-v5", "keywords-v1", "works", "awards-v4", "source-types-v3"])
def test_other_searches_unchanged(index):
    assert not is_name_search_index(index)
    assert '"display_name.keyword"' not in _dump(full_search_query(index, "The University of Oxford"))


@pytest.mark.parametrize("typed", ['"The Lancet"', "The Lancet OR The BMJ", "The Lance*"])
def test_phrases_booleans_and_wildcards_unchanged(typed):
    body = _dump(full_search_query("sources", typed))
    assert "query_string" in body and '"display_name.keyword"' not in body


def test_display_name_search_filter():
    field = institution_fields["display_name.search"]
    field.value = "The University of Oxford"
    assert '"query": "University of Oxford"' in _dump(field.build_query())
    field = topic_fields["display_name.search"]
    field.value = "The Oceans"
    assert '"query": "Oceans"' not in _dump(field.build_query())


def test_full_autocomplete_loosens_names_only():
    body = json.dumps(build_full_search_query("The University of Ox", Search(), "-works_count").to_dict())
    assert '"University of Ox"' in body and '"_index"' in body
    plain = json.dumps(build_full_search_query("University of Ox", Search(), "-works_count").to_dict())
    assert '"_index"' not in plain


def test_name_prefix_query_tries_each_spelling_on_each_field():
    assert len(name_prefix_query(["display_name", "alternate_titles"], ["a b", "a & b"]).to_dict()["bool"]["should"]) == 4
