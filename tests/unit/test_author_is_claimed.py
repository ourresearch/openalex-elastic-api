"""Authors `is_claimed`: the profile has an approved claim, a yes/no only (oxjob #2680).

Walden writes the flag on profiles that re-stamp; every claimed profile re-stamped the night it shipped, so an author
doc without the field is unclaimed: `false` is NOT true, group_by counts with the same two queries, and the author
object shows false when the doc lacks the field.
"""
import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.utils import AttrDict

from authors.fields import fields_dict
from authors.schemas import AuthorsSchema
from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.group_by.utils import is_boolean_field


def _query(value):
    q = filter_records(fields_dict, [{"is_claimed": value}], Search()).to_dict()["query"]
    return q["bool"]["filter"][0]


def test_true_is_a_term_on_the_index_field():
    assert _query("true") == {"term": {"is_claimed": "true"}}
    assert _query("True") == _query("true")


def test_false_is_not_true_so_a_doc_without_the_field_counts():
    assert _query("false") == {"bool": {"must_not": [{"term": {"is_claimed": "true"}}]}}


@pytest.mark.parametrize("value", ["yes", "null", "!null", "A5023888391"])
def test_only_true_or_false(value):
    with pytest.raises(APIQueryParamsError, match="must be true or false"):
        _query(value)


def test_group_by_counts_with_the_filter_queries():
    field = fields_dict["is_claimed"]
    assert is_boolean_field(field)
    assert field.query_for("true").to_dict() == _query("true")
    assert field.query_for("false").to_dict() == _query("false")


@pytest.mark.parametrize("doc, expected", [
    ({"id": "https://openalex.org/A1"}, False),                        # never re-stamped since the field shipped
    ({"id": "https://openalex.org/A1", "is_claimed": False}, False),
    ({"id": "https://openalex.org/A1", "is_claimed": True}, True),
])
def test_author_object_shows_the_flag(doc, expected):
    out = AuthorsSchema(only=("id", "is_claimed")).dump(AttrDict(doc))
    assert out["is_claimed"] is expected


def test_flag_sits_after_type():
    keys = list(AuthorsSchema._declared_fields)  # Meta.ordered: the order the author object prints in
    assert keys.index("is_claimed") == keys.index("type") + 1


def test_ascending_sort_puts_docs_without_the_field_with_the_false_ones():
    from core.sort import get_sort_fields
    assert get_sort_fields(fields_dict, [], {"is_claimed": "asc"}) == [
        {"is_claimed": {"order": "asc", "missing": "_first"}}]
    assert get_sort_fields(fields_dict, [], {"is_claimed": "desc"}) == ["-is_claimed"]  # ES puts missing last


def test_explicit_null_prints_as_false():
    out = AuthorsSchema(only=("id", "is_claimed")).dump(AttrDict({"id": "https://openalex.org/A1", "is_claimed": None}))
    assert out["is_claimed"] is False
