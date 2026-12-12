"""`has_ai_disclosure`: the work itself says AI was used to make it, and `ai_disclosure`, that statement (oxjob #2788).

Jason's ruling (12 Dec 2026, RULINGS section 3). Walden finds the statement; the works index carries the two fields only on docs
re-stamped since they shipped, so `false` is NOT true: a doc without the field has no statement we found.
"""
import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.utils import AttrDict  # what ES hits and Lakebase docs (works/lakebase.py) are

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.group_by.utils import is_boolean_field
from works.fields import fields_dict
from works.schemas import WorksSchema


def _query(value):
    q = filter_records(fields_dict, [{"has_ai_disclosure": value}], Search()).to_dict()["query"]
    return q["bool"]["filter"][0]


def test_true_is_a_term_on_the_index_field():
    assert _query("true") == {"term": {"has_ai_disclosure": "true"}}
    assert _query("TRUE") == _query("true")


def test_false_is_not_true_so_a_doc_without_the_field_counts():
    assert _query("false") == {"bool": {"must_not": [{"term": {"has_ai_disclosure": "true"}}]}}


@pytest.mark.parametrize("value", ["maybe", "null", "!null", "withdrawn"])
def test_only_true_or_false(value):
    with pytest.raises(APIQueryParamsError, match="must be true or false"):
        _query(value)


def test_group_by_counts_with_the_filter_queries():
    field = fields_dict["has_ai_disclosure"]
    assert is_boolean_field(field)
    assert field.query_for("true").to_dict() == _query("true")
    assert field.query_for("false").to_dict() == _query("false")


def test_other_booleans_unchanged():
    # absent_means_false is opt-in: is_retracted stays a plain term on both values
    q = filter_records(fields_dict, [{"is_retracted": "false"}], Search()).to_dict()["query"]
    assert q["bool"]["filter"][0] == {"term": {"is_retracted": "false"}}


@pytest.mark.parametrize("doc, expected", [
    ({"id": "https://openalex.org/W1"}, False),                       # not re-stamped since the field shipped
    ({"id": "https://openalex.org/W1", "has_ai_disclosure": False}, False),
    ({"id": "https://openalex.org/W1", "has_ai_disclosure": True}, True),
])
def test_work_object_shows_the_flag(doc, expected):
    out = WorksSchema(only=("id", "has_ai_disclosure")).dump(AttrDict(doc))
    assert out["has_ai_disclosure"] is expected


def test_vector_search_checks_it_on_the_works_index():
    # the vector index has no has_ai_disclosure field: the filter rides with the corpus clause (oxjob #1649's post-check)
    from core.vector_index import _pop_corpus_clause
    params = {"filters": [{"has_ai_disclosure": "true"}, {"type": "article"}]}
    clause = _pop_corpus_clause(params)
    assert params["filters"] == [{"type": "article"}]
    assert clause == {"bool": {"filter": [{"term": {"has_ai_disclosure": "true"}}]}}


@pytest.mark.parametrize("doc, expected", [
    ({"id": "https://openalex.org/W1"}, None),
    ({"id": "https://openalex.org/W1", "ai_disclosure": "ChatGPT was used for proofreading."}, "ChatGPT was used for proofreading."),
])
def test_work_object_shows_the_statement(doc, expected):
    out = WorksSchema(only=("id", "ai_disclosure")).dump(AttrDict(doc))
    assert out["ai_disclosure"] == expected
