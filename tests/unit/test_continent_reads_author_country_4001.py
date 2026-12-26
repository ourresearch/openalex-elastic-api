"""Works' continent and Global South roll up authorships.countries, not only matched institutions (oxjob #4001).

Before: a work whose author's country came from the affiliation's address (no institution matched) was in India by
authorships.countries, in no continent, and not Global South. No ES: only the queries built are read.
"""
import pytest

from core.group_by.buckets import yes_no_queries
from core.utils import get_field
from works.fields import fields_dict

CONTINENT = ["authorships.institutions.continent", "institutions.continent"]
GLOBAL_SOUTH = ["authorships.institutions.is_global_south", "institutions.is_global_south"]


def _query(param, value):
    field = get_field(fields_dict, param)
    field.value = value
    return str(field.build_query().to_dict())


@pytest.mark.parametrize("param, value", [(p, v) for p in CONTINENT for v in ("asia", "!Q48", "null", "!null")]
                         + [(p, v) for p in GLOBAL_SOUTH for v in ("true", "false")])
def test_reads_the_author_country(param, value):
    query = _query(param, value)
    assert "'authorships_full.countries" in query      # the dotted path ES knows, never `authorships_full__countries`
    assert "institutions" not in query


@pytest.mark.parametrize("param", ["authorships.institutions.country_code", "institutions.country_code"])
def test_institution_country_stays_institution_only(param):
    assert "authorships_full.institutions.country_code" in _query(param, "in")


@pytest.mark.parametrize("param", GLOBAL_SOUTH)
def test_global_south_groups_are_its_own_filters(param):
    """group_by true / false count what filter=...:true / :false find, so the two can't read different fields."""
    queries = yes_no_queries(fields_dict, get_field(fields_dict, param), {})
    for value in ("true", "false"):
        assert str(queries[value].to_dict()) == _query(param, value)


@pytest.mark.parametrize("param", CONTINENT)
def test_continent_still_does_not_sort(param):
    assert get_field(fields_dict, param).sortable is False
