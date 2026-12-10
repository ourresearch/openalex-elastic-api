"""A continent group_by answers like every other group_by (oxjob #3110).

Before: its `unknown` group counted every work in the result (the exists query named
the double-underscore field form, which matches nothing), it was listed without
`:include_unknown`, continents with no works were listed as 0, and `meta.groups_count`
was a flat 3 whatever the list held (also for `version`, `best_open_version` and any
group_by whose name holds "version"). No ES: the searches are faked and their queries read.
"""
from types import SimpleNamespace

import pytest
from elasticsearch_dsl import AttrDict

import core.group_by.custom_results as custom_results
from authors.fields import fields_dict as authors_fields
from core.group_by.results import calculate_group_by_count
from core.utils import get_field
from institutions.fields import fields_dict as institutions_fields
from works.fields import fields_dict as works_fields

PARAMS = {"q": None, "search": None, "filters": [], "per_page": 200}
# continent order in country_list.COUNTRIES_BY_CONTINENT
CONTINENTS = list(custom_results.COUNTRIES_BY_CONTINENT)


def _response(count):
    return SimpleNamespace(hits=SimpleNamespace(total=SimpleNamespace(value=count)))


@pytest.fixture
def fake_es(monkeypatch):
    """Continent counts by name; the unknown search (an 8th search in the same MultiSearch)."""
    state = {"counts": {}, "unknown": 0, "unknown_queries": []}

    def multi_execute(ms):
        searches = ms._searches
        assert all(s.to_dict().get("size") == 0 for s in searches)   # counts only
        out = [_response(state["counts"].get(c, 0)) for c in CONTINENTS]
        if len(searches) == len(CONTINENTS) + 1:
            state["unknown_queries"].append(searches[-1].to_dict()["query"])
            out.append(_response(state["unknown"]))
        return out

    monkeypatch.setattr(custom_results.MultiSearch, "execute", multi_execute)
    return state


def _groups(fields_dict, param, include_unknown, params=PARAMS):
    field = get_field(fields_dict, param)
    results = custom_results.group_by_continent(field, "works-v33", params, include_unknown, fields_dict)
    return {r["key_display_name"]: r["doc_count"] for r in results}


def test_unknown_counts_works_with_no_value_on_the_dotted_field(fake_es):
    fake_es["counts"] = {"Europe": 274_839, "Asia": 33_944}
    fake_es["unknown"] = 6_290
    assert _groups(works_fields, "authorships.institutions.continent", True) == {
        "Europe": 274_839, "Asia": 33_944, "unknown": 6_290}
    (query,) = fake_es["unknown_queries"]
    assert query == {"bool": {"filter": [{"bool": {"must_not": [
        {"exists": {"field": "authorships_full.institutions.country_code.lower"}}]}}]}}


def test_unknown_is_listed_only_when_asked_for(fake_es):
    fake_es["counts"] = {"Europe": 10}
    fake_es["unknown"] = 3
    assert _groups(works_fields, "authorships.institutions.continent", False) == {"Europe": 10}
    assert fake_es["unknown_queries"] == []   # not even searched


def test_no_unknown_group_when_every_work_has_a_value(fake_es):
    fake_es["counts"] = {"Europe": 10}
    assert _groups(works_fields, "authorships.institutions.continent", True) == {"Europe": 10}


def test_a_continent_with_no_works_is_no_group(fake_es):
    fake_es["counts"] = {"Europe": 10, "Antarctica": 0}
    assert "Antarctica" not in _groups(works_fields, "authorships.institutions.continent", False)


def test_q_picks_groups_by_name(fake_es):
    fake_es["counts"] = {"Europe": 10, "Asia": 5}
    fake_es["unknown"] = 2
    params = dict(PARAMS, q="eur")
    assert _groups(works_fields, "authorships.institutions.continent", True, params) == {"Europe": 10}
    assert _groups(works_fields, "authorships.institutions.continent", True, dict(PARAMS, q="unk")) == {
        "unknown": 2}


@pytest.mark.parametrize("fields_dict, param, dotted", [
    (institutions_fields, "continent", "country_code"),
    (authors_fields, "last_known_institutions.continent", "last_known_institutions.country_code"),
])
def test_other_entities_read_their_own_field(fake_es, fields_dict, param, dotted):
    fake_es["unknown"] = 1
    _groups(fields_dict, param, True)
    assert dotted in str(fake_es["unknown_queries"][0]) and "__" not in str(fake_es["unknown_queries"][0])


def _agg_response(group_by, n):
    key = f"groupby_{group_by.replace('.', '_')}"
    buckets = [AttrDict({"key": str(i), "doc_count": 1}) for i in range(n)]
    return SimpleNamespace(aggregations=AttrDict({key: AttrDict({"buckets": buckets})}))


def test_a_terms_group_by_named_version_counts_its_buckets():
    # was a flat 3: `primary_location.version:include_unknown` listed 2 groups with groups_count 3
    assert calculate_group_by_count({"group_by": "primary_location.version:include_unknown"},
                                    _agg_response("primary_location.version", 2)) == 2


def test_a_custom_group_by_has_no_agg_to_count():
    assert calculate_group_by_count({"group_by": "authorships.institutions.continent"},
                                    SimpleNamespace(aggregations=AttrDict({}))) is None
