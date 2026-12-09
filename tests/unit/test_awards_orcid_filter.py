"""Awards `lead_investigator.orcid` (oxjob #2683, ticket 28480): bare and URL input are one ORCID.

Nightly Grants stored some funders' ORCIDs bare (Vetenskapsrådet, TÜBİTAK, NIHR, ...), others as https:// or http:// URLs,
and the filter was a plain term, so `0000-0001-7747-9310` found 3 awards and its URL form 2 others. The filter now matches
every stored spelling, before and after the Nightly stores them all as https URLs. No ES needed: these assert on the
queries the field builds.
"""
import copy

import pytest

from awards.fields import fields_dict as awards_fields
from core.filter import handle_or_query
from elasticsearch_dsl import Search

ID = "0000-0001-7747-9310"
SPELLINGS = ["https://orcid.org/" + ID, ID, "http://orcid.org/" + ID]
FIELD = "lead_investigator.orcid"


def _field(value=None):
    f = copy.deepcopy(awards_fields[FIELD])
    f.value = value
    return f


@pytest.mark.parametrize("value", [ID, "https://orcid.org/" + ID, "http://orcid.org/" + ID, "orcid.org/" + ID,
                                   "https://www.orcid.org/" + ID, " " + ID + " ", "HTTPS://ORCID.ORG/" + ID])
def test_every_spelling_of_one_orcid_builds_the_same_query(value):
    assert _field(value).build_query().to_dict() == {"terms": {FIELD: SPELLINGS}}


@pytest.mark.parametrize("value", ["0000-0002-1825-009x", "0000-0002-1825-009X", "https://orcid.org/0000-0002-1825-009x"])
def test_a_final_x_matches_either_case(value):
    # ES holds the value case-sensitively and 3 awards store a lower-case x (0000-0002-0802-896x, 9 Dec 2026)
    q = _field(value).build_query().to_dict()
    assert q == {"terms": {FIELD: ["https://orcid.org/0000-0002-1825-009X", "0000-0002-1825-009X",
                                   "http://orcid.org/0000-0002-1825-009X", "https://orcid.org/0000-0002-1825-009x",
                                   "0000-0002-1825-009x", "http://orcid.org/0000-0002-1825-009x"]}}


def test_negation_excludes_every_spelling():
    assert _field("!" + ID).build_query().to_dict() == {"bool": {"must_not": [{"terms": {FIELD: SPELLINGS}}]}}


def test_null_and_not_null_are_unchanged():
    assert _field("null").build_query().to_dict() == {"bool": {"must_not": [{"exists": {"field": FIELD}}]}}
    assert _field("!null").build_query().to_dict() == {"exists": {"field": FIELD}}


def test_a_value_that_is_not_one_orcid_terms_as_typed():
    assert _field("Not Provided").build_query().to_dict() == {"terms": {FIELD: ["Not Provided"]}}


def test_an_or_list_matches_each_orcid_in_any_spelling():
    other = "0000-0002-1825-0097"
    q = _field().build_terms_query([ID, "https://orcid.org/" + other]).to_dict()
    assert q == {"terms": {FIELD: SPELLINGS + ["https://orcid.org/" + other, other, "http://orcid.org/" + other]}}


def test_the_filter_parser_or_path_uses_it():
    s = handle_or_query(_field(), awards_fields, Search(), f"{ID}|https://orcid.org/{ID}", sample=False)
    assert s.to_dict()["query"]["bool"]["filter"] == [{"terms": {FIELD: SPELLINGS}}]
