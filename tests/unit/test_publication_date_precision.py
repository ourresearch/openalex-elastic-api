"""Works `publication_date_precision` (oxjob #1709, policy ruling D19): how much of publication_date the work's record
states, day, month or year; null when we can't tell. No ES, no app: these assert on the queries the code builds and on
the work object.

ES holds the value on the house keyword + `.lower` mapping, so filters read `.lower` (its normalizer makes values
case-insensitive) and group_by reads the keyword itself, with records that lack it in the "unknown" bucket.

    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_publication_date_precision.py --noconftest -q
"""
import pytest
from elasticsearch_dsl import AttrDict, Search

from core.filter import filter_records
from core.group_by.buckets import create_group_by_buckets
from core.group_by.display_names import get_key_display_name
from core.validate import group_by_rejection
from works.fields import fields_dict as works_fields
from works.schemas import WorksSchema

PARAM = "publication_date_precision"
ES = "publication_date_precision.lower"


def _q(value):
    """The one filter clause `filter=publication_date_precision:<value>` adds."""
    (clause,) = filter_records(works_fields, [{PARAM: value}], Search()).to_dict()["query"]["bool"]["filter"]
    return clause


@pytest.mark.parametrize("value", ["day", "month", "year"])
def test_value_is_a_term_on_the_lower_subfield(value):
    assert _q(value) == {"term": {ES: value}}


def test_case_rides_the_lower_normalizer():
    # ES applies the `lower` normalizer to term queries on the subfield, so Day finds what day finds
    assert _q("Day") == {"term": {ES: "Day"}}


def test_or_list_is_one_terms_query():
    assert _q("day|month") == {"terms": {ES: ["day", "month"]}}


def test_negation():
    assert _q("!year") == {"bool": {"must_not": [{"term": {ES: "year"}}]}}


def test_null_is_the_records_that_cant_tell():
    assert _q("null") == {"bool": {"must_not": [{"exists": {"field": ES}}]}}
    assert _q("!null") == {"exists": {"field": ES}}


def test_null_in_an_or_list():
    assert _q("year|null") == {"bool": {"should": [
        {"terms": {ES: ["year"]}},
        {"bool": {"must_not": [{"exists": {"field": ES}}]}},
    ], "minimum_should_match": 1}}


def test_an_unknown_value_is_a_plain_term_like_its_siblings():
    # no vocabulary check (as indexed_in, fulltext_origin): it matches nothing
    assert _q("week") == {"term": {ES: "week"}}


def test_group_by_aggregates_the_keyword_with_an_unknown_bucket():
    f = works_fields[PARAM]
    assert group_by_rejection(f) is None
    params = {"per_page": 200, "cursor": None, "q": None, "sort": None}
    aggs = create_group_by_buckets(works_fields, PARAM, True, Search(), params).to_dict()["aggs"]
    terms = aggs["groupby_publication_date_precision"]["terms"]
    assert terms["field"] == PARAM  # the keyword itself, as indexed_in
    assert terms["missing"] == "unknown"


@pytest.mark.parametrize("key, name", [("day", "Day"), ("month", "Month"), ("year", "Year"), ("unknown", "unknown")])
def test_group_by_rows_are_named(key, name):
    assert get_key_display_name(AttrDict({"key": key}), PARAM) == name


@pytest.mark.parametrize("doc, expected", [
    ({"id": "https://openalex.org/W1", "publication_date": "2020-05-01"}, None),  # backfill hasn't reached the doc
    ({"id": "https://openalex.org/W1", "publication_date": "2020-05-01", PARAM: None}, None),
    ({"id": "https://openalex.org/W1", "publication_date": "2020-05-01", PARAM: "month"}, "month"),
])
def test_work_object_serves_it_null_when_absent(doc, expected):
    out = WorksSchema(only=("id", "publication_date", PARAM)).dump(AttrDict(doc))
    assert PARAM in out
    assert out[PARAM] == expected
    assert out["publication_date"] == "2020-05-01"  # unchanged


def test_it_sits_right_after_publication_date():
    keys = list(WorksSchema._declared_fields)  # Meta.ordered: the order the work object prints in
    assert keys.index(PARAM) == keys.index("publication_date") + 1


def test_registry_label_and_docstring():
    f = works_fields[PARAM]
    assert f.field_type == "string"
    assert sorted(f.operators) == ["eq", "not", "null", "or"]
    assert f.docstring.startswith("How much of publication_date the work's record states: day, month or year")
