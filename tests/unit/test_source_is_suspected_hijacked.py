"""Sources `is_suspected_hijacked` and its copy on works' location source (oxjob #2600).

A stolen journal title's copy is its own source, "<Journal> (suspected hijacked)", with the flag true. walden writes
the works copy only when true (the works hash stays put for every other work), so `false` is NOT true: a doc without
the field is not flagged, and the objects show false, never null. false means "not flagged", never "checked clean".
"""
import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.utils import AttrDict

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.group_by.utils import is_boolean_field
from sources.fields import fields_dict as sources_fields
from sources.schemas import SourcesSchema
from works.fields import fields_dict as works_fields
from works.schemas import SourceSchema

CASES = [
    (sources_fields, "is_suspected_hijacked", "is_suspected_hijacked"),
    (works_fields, "primary_location.source.is_suspected_hijacked", "primary_location.source.is_suspected_hijacked"),
    (works_fields, "locations.source.is_suspected_hijacked", "locations_full.source.is_suspected_hijacked"),
]


def _query(fields, param, value):
    q = filter_records(fields, [{param: value}], Search()).to_dict()["query"]
    return q["bool"]["filter"][0]


@pytest.mark.parametrize("fields, param, es", CASES)
def test_true_is_a_term(fields, param, es):
    assert _query(fields, param, "true") == {"term": {es: "true"}}


@pytest.mark.parametrize("fields, param, es", [CASES[0], CASES[2]])
def test_false_is_not_true(fields, param, es):
    # sources: every doc is a source; any location: false = no location's source is flagged
    assert _query(fields, param, "false") == {"bool": {"must_not": [{"term": {es: "true"}}]}}


def test_primary_false_needs_a_primary_source():
    # as primary_location.source.is_core:false does, a work with no primary source is in neither bucket
    fields, param, es = CASES[1]
    assert _query(fields, param, "false") == {"bool": {
        "filter": [{"exists": {"field": "primary_location.source.id"}}],
        "must_not": [{"term": {es: "true"}}]}}


@pytest.mark.parametrize("fields, param, es", CASES)
def test_only_true_or_false(fields, param, es):
    with pytest.raises(APIQueryParamsError, match="must be true or false"):
        _query(fields, param, "null")


@pytest.mark.parametrize("fields, param, es", CASES)
def test_group_by_counts_with_the_filter_queries(fields, param, es):
    field = fields[param]
    assert is_boolean_field(field)
    assert field.query_for("false").to_dict() == _query(fields, param, "false")


@pytest.mark.parametrize("doc, expected", [
    ({"id": "https://openalex.org/S1"}, False),
    ({"id": "https://openalex.org/S1", "is_suspected_hijacked": None}, False),
    ({"id": "https://openalex.org/S1", "is_suspected_hijacked": True}, True),
])
def test_objects_show_true_or_false_never_null(doc, expected):
    assert SourcesSchema(only=("id", "is_suspected_hijacked")).dump(AttrDict(doc))["is_suspected_hijacked"] is expected
    assert SourceSchema(only=("id", "is_suspected_hijacked")).dump(AttrDict(doc))["is_suspected_hijacked"] is expected
