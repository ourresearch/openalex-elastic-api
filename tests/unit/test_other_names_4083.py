"""oxjob #4083: a publisher, funder, institution or journal is found first by another name of its own, typed in full.

`IEEE` listed IEEE Computer Society first (the Institute of Electrical and Electronics Engineers 10th), and the
publisher and funder autocompletes read display names only, so `NSF` and `BMC` found nobody. No ES here.
"""
import json

import pytest

import autocomplete.shared as shared
from core.name_search import ALTERNATE_NAME_SCORE, alternate_name_fields, other_name_query
from core.search import full_search_query
from publishers.fields import fields_dict as publisher_fields

FIELDS = [
    ("publishers-v6", ["alternate_titles"]),
    ("funders-v3", ["alternate_titles"]),
    ("institutions", ["display_name_acronyms", "display_name_alternatives"]),
    ("sources", ["abbreviated_title", "alternate_titles"]),
]


def _terms(query):
    return [next(iter(c["term"])) for c in query["bool"]["should"]]


def _names_clause(body):
    """The name search inside the citation boost."""
    while "function_score" in body:
        body = body["function_score"]["query"]
    return body


@pytest.mark.parametrize("index, fields", FIELDS)
def test_a_whole_other_name_has_a_floor_score(index, fields):
    names, other = _names_clause(full_search_query(index, "IEEE").to_dict())["dis_max"]["queries"]
    assert names["function_score"]["functions"][0]["weight"] == 20
    assert other["constant_score"]["boost"] == ALTERNATE_NAME_SCORE
    assert list(dict.fromkeys(_terms(other["constant_score"]["filter"]))) == [f"{f}.keyword" for f in fields]


@pytest.mark.parametrize("index", ["authors-v23", "topics-v5", "keywords-v1", "works", "awards-v4", "funder-search-v1"])
def test_other_searches_unchanged(index):
    assert alternate_name_fields(index) == ()
    assert "constant_score" not in json.dumps(full_search_query(index, "IEEE").to_dict())


@pytest.mark.parametrize("typed", ['"IEEE"', "IEEE OR ACM", "IEE*"])
def test_phrases_booleans_and_wildcards_unchanged(typed):
    assert "constant_score" not in json.dumps(full_search_query("publishers-v6", typed).to_dict())


def test_display_name_search_reads_display_names_only():
    field = publisher_fields["display_name.search"]
    field.value = "IEEE"
    assert "alternate_titles" not in json.dumps(field.build_query().to_dict())


def test_a_whole_other_name_in_any_field_and_spelling():
    query = other_name_query("the A & M", ("abbreviated_title", "alternate_titles")).to_dict()
    terms = [(field, c["term"][field]["value"]) for c in query["bool"]["should"] for field in c["term"]]
    assert terms == [(f"{f}.keyword", name) for f in ("abbreviated_title", "alternate_titles") for name in ("A & M", "A and M")]


class _Response:
    took = 1

    class hits:
        class total:
            value = 0

    def __iter__(self):
        return iter(())


def _autocomplete_body(monkeypatch, index, q):
    sent = {}

    def execute(self, *args, **kwargs):
        sent.update(self.to_dict())
        return _Response()

    class Request:
        args = {"q": q}

    monkeypatch.setattr(shared.Search, "execute", execute)
    shared.single_entity_autocomplete({}, index, Request())
    return sent["query"]["function_score"]


@pytest.mark.parametrize("index, fields", FIELDS)
def test_autocomplete_counts_a_whole_other_name_as_a_name_match(monkeypatch, index, fields):
    body = _autocomplete_body(monkeypatch, index, "NSF")
    selected, name, other = [tier["constant_score"] for tier in body["query"]["dis_max"]["queries"]]
    assert [selected["boost"], name["boost"], other["boost"]] == [0, 1000000, 1000000 + shared.OTHER_NAME_BONUS]
    assert all(f'"{f}.autocomplete"' in json.dumps(selected) for f in ["display_name", *fields])
    assert list(dict.fromkeys(_terms(other["filter"]))) == [f"{f}.keyword" for f in fields]
    assert [f.get("weight") for f in body["functions"]] == [2000000, None]
    assert set(_terms(body["functions"][0]["filter"])) == {"display_name.keyword"}
    assert body["boost_mode"] == body["score_mode"] == "sum"


@pytest.mark.parametrize("index", ["institutions", "sources"])
def test_autocomplete_looks_each_whole_name_up_once(monkeypatch, index):
    # repeated in the tier filters, these lookups took autocomplete's p95 from 60 to 170 ms (2 Jan 2027)
    body = json.dumps(_autocomplete_body(monkeypatch, index, "Basic and Applied Sociology for Nurses"))
    assert body.count('"case_insensitive": true') == 4 + 2 * len(alternate_name_fields(index))


def test_autocomplete_of_other_entities_and_the_typed_spelling_bonus(monkeypatch):
    weights = [f.get("weight") for f in _autocomplete_body(monkeypatch, "sources", "the lan")["functions"]]
    assert weights == [2000000, shared.TYPED_SPELLING_BONUS, None]
    topics = _autocomplete_body(monkeypatch, "topics-v5", "Nsf")
    assert [f.get("weight") for f in topics["functions"]] == [2000000, 1000000, None]
    assert topics["boost_mode"] == "replace"
