"""A filter value may OR collections and plain values (oxjob #3331): `authorships.countries:col_eu|US|CN`.

The contract: up to 5 collections and OR_LIST_MEMBER_LIMIT members a request, a leading `!` negates the list, and
filter URLs take a part of what OQL runs, with the same matches and an echo that reads back.

  PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_collection_lists_3331.py -q --noconftest
"""
import json

import pytest
from elasticsearch_dsl import Search

import core.filter
from authors.fields import fields_dict as authors_fields
from clinical_trials.fields import fields_dict as trials_fields
from core.exceptions import APIQueryParamsError, CollectionNotFoundError, CollectionTooBigToFilterError
from core.filter import MAX_RESOLVED_IDS_PER_REQUEST, OR_LIST_MEMBER_LIMIT, filter_records
from core.utils import map_filter_params
from query_translation.oqo import OQO
from query_translation.oqo_canonicalizer import canonicalize_oqo
from query_translation.oqo_to_es import oqo_to_q
from query_translation.url_parser import parse_url_to_oqo
from query_translation.url_renderer import render_oqo_to_url
from works.fields import fields_dict as works_fields

COLLECTIONS = {
    "col_eu": ("countries", ["FR", "DE"]), "col_asia": ("countries", ["JP", "CN"]), "col_none": ("countries", []), "col_none2": ("countries", []),
    "col_js": ("sources", ["S11", "S12"]), "col_js2": ("sources", ["S12", "S13"]),
    "col_wrong": ("works", ["W11"]), "col_types": ("source-types", ["journal"]),
    "col_people": ("authors", ["A11", "A12"]), "col_inst": ("institutions", ["I11"]),
    "col_concepts": ("concepts", ["C11"]),
}
COUNTRY, SOURCE = "authorships.countries", "primary_location.source.id"


@pytest.fixture(autouse=True)
def resolver(monkeypatch):
    asked = []

    def resolve(cid):
        asked.append(cid)
        if cid not in COLLECTIONS:
            raise CollectionNotFoundError(f"Collection {cid} not found.")
        return COLLECTIONS[cid]

    monkeypatch.setattr(core.filter, "resolve_collection", resolve)
    return asked


def clauses(filters, fields=works_fields):
    query = filter_records(fields, map_filter_params(filters), Search()).to_dict().get("query") or {}
    return query.get("bool", {}).get("filter", [])


def terms_of(clause):
    """{index field: the set of its values} of one clause: a terms query, or ORed ones."""
    ored = clause["bool"]["should"] if "bool" in clause else [clause]
    return {f: set(v) for q in ored for f, v in q["terms"].items()}


def refused(filters, fields=works_fields, error=APIQueryParamsError):
    with pytest.raises(error) as e:
        clauses(filters, fields)
    return str(e.value)


def codes(clause):
    (values,) = terms_of(clause).values()
    return values


# ---------- what it opens ----------

@pytest.mark.parametrize("value, want", [
    ("col_eu|US|CN", {"FR", "DE", "US", "CN"}),
    ("US|col_eu", {"US", "FR", "DE"}),
    ("col_eu|col_asia", {"FR", "DE", "JP", "CN"}),
    ("col_eu|col_asia|CN|US", {"FR", "DE", "JP", "CN", "US"}),
    ("col_none|US", {"US"}),                 # an empty collection adds nothing
    ("col_none|col_none2", set()),           # and empty ones alone match nothing
    ('col_eu|"US"', {"FR", "DE", "US"}),     # a plain value may be quoted, as in any list
])
def test_a_list_is_one_or_clause(value, want):
    (clause,) = clauses(f"{COUNTRY}:{value}")
    assert codes(clause) == want


def test_overlapping_collections_send_each_id_once():
    (clause,) = clauses(f"{SOURCE}:col_js|col_js2|S13|S19")
    (ids,) = clause["terms"].values()
    assert ids == sorted(f"https://openalex.org/{s}" for s in ("S11", "S12", "S13", "S19"))


@pytest.mark.parametrize("value", ["!col_eu|US", "!US|col_eu", "!col_eu|!US"])
def test_a_leading_bang_negates_the_whole_list(value):
    (clause,) = clauses(f"{COUNTRY}:{value}")
    (inside,) = clause["bool"]["must_not"]
    assert codes(inside) == {"FR", "DE", "US"}


@pytest.mark.parametrize("value", ["!col_none", "!col_none|col_none", "!col_none|col_none2"])
def test_leaving_out_empty_collections_leaves_out_nothing(value):
    assert clauses(f"{COUNTRY}:{value}") == []


def test_lists_on_two_fields_are_anded_with_the_other_filters():
    assert len(clauses(f"{COUNTRY}:col_eu|US,{SOURCE}:col_js|S19,publication_year:2025")) == 3


def test_a_space_inside_a_plain_value_is_part_of_the_value():
    (clause,) = clauses("primary_location.source.type:col_types|book series")
    assert codes(clause) == {"journal", "book series"}


def test_the_null_author_placeholder_is_left_out_as_in_a_plain_list():
    (clause,) = clauses("authorships.author.id:col_people|A9999999999")
    assert codes(clause) == {"https://openalex.org/A11", "https://openalex.org/A12"}


# ---------- what it refuses ----------

@pytest.mark.parametrize("value", [
    "col_eu US", "col_eu|US CN col_asia", "col_eu| US", " col_eu|US", "col_eu|col_asia ",   # spaces: AND, or stray
    "col_eu|", "|col_eu", "col_eu||US",                                                       # empty values
    "col_eu|null", "col_eu|NULL",
])
def test_spaces_empty_values_and_null_are_refused(value, resolver):
    with pytest.raises(APIQueryParamsError) as e:
        filter_records(works_fields, [{COUNTRY: value}], Search())
    assert "OQL" in str(e.value) and resolver == []


@pytest.mark.parametrize("value", ["col_eu|!US", "US|!col_eu", "!US|!!col_eu"])
def test_a_bang_past_the_start_is_refused(value):
    assert "beginning of a list" in refused(f"{COUNTRY}:{value}")


@pytest.mark.parametrize("filters", [
    'primary_location.source.type:col_types|"col_types"', 'primary_location.source.type:"col_types"|journal',
    'primary_location.source.type:!"col_types"|journal',
])
def test_a_quoted_collection_in_a_list_is_refused_not_dropped(filters):
    assert "without quotes" in refused(filters)


@pytest.mark.parametrize("value", [
    'col_js|"!S19"', 'col_js|"!S19"|S20', '!col_js|"!S19"', 'col_js|"null"', 'col_js|""', 'col_js|"', 'col_js|" S19"',
    '"S11|col_js|S12"', 'col_js|"S11', '"S11|col_js"', 'col_js|"S11 col_js2"',
])
def test_quotes_hide_nothing_from_the_checks(value, resolver):
    with pytest.raises(APIQueryParamsError):
        filter_records(works_fields, [{SOURCE: value}], Search())
    assert resolver == []


def test_plain_values_keep_their_own_checks_and_cost_no_lookup(resolver):
    assert "is not a country code" in refused(f"{COUNTRY}:col_eu|United States")
    refused(f"{SOURCE}:col_js|I136199984")   # an institution is not a source
    refused(f"{COUNTRY}:col_eu|type:article")
    assert resolver == []


def test_a_wrong_type_or_unreadable_collection_anywhere_in_the_list():
    assert "is type 'works'" in refused(f"{COUNTRY}:col_eu|col_wrong|US")
    assert "not found" in refused(f"{COUNTRY}:US|col_gone", error=CollectionNotFoundError)
    assert "not found" in refused(f"{COUNTRY}:!US|col_gone", error=CollectionNotFoundError)


def test_two_clauses_with_collections_on_one_field_are_still_refused():
    assert "Only one" in refused(f"{COUNTRY}:col_eu|US,{COUNTRY}:col_asia")
    assert len(clauses(f"{COUNTRY}:col_eu|US,{COUNTRY}:FR")) == 2


def test_two_names_of_one_filter_are_one_filter_when_there_is_a_list():
    assert "Only one" in refused("author.id:col_people|A13,authorships.author.id:col_people")
    assert "Only one" in refused(f"journal:col_js,{SOURCE}:col_js2|S19")
    assert len(clauses("author.id:col_people,authorships.author.id:col_people")) == 2   # as before lists


def test_filters_oql_reads_as_another_one_take_no_list():
    assert "`primary_location.source.id`" in refused("journal:col_js|S19")
    refused("primary_location.source.host_institution_lineage:col_inst|I12")
    refused("concepts.id:col_concepts|C12", authors_fields)
    assert len(clauses("journal:col_js")) == 1
    assert len(clauses("concepts.id:col_concepts", authors_fields)) == 1


# ---------- limits ----------

def test_at_most_five_collections_a_request(resolver):
    six = "|".join(["col_eu"] * 6)
    assert "at most 5" in refused(f"{COUNTRY}:{six}")
    assert "at most 5" in refused(f"{COUNTRY}:col_eu|col_asia|col_none,{SOURCE}:col_js|col_js2|col_js")
    assert resolver == []


def test_the_same_type_collection_filter_counts_as_a_reference():
    with pytest.raises(APIQueryParamsError, match="at most 5"):
        core.filter._apply_cross_type_collection_filters(
            works_fields, [{COUNTRY: "col_eu|col_eu|col_eu|col_eu|col_eu"}], Search(),
            used={"references": 1, "members": 1})


def test_at_most_100_values():
    plain = "|".join(f"S{n}" for n in range(1000, 1100))
    assert "Maximum number of values" in refused(f"{SOURCE}:col_js|{plain}")


def test_members_past_the_limit_are_a_400_never_a_partial_answer(monkeypatch, resolver):
    half = [f"S{n}" for n in range(10, 10 + OR_LIST_MEMBER_LIMIT // 2)]
    monkeypatch.setitem(COLLECTIONS, "col_half", ("sources", half))
    monkeypatch.setitem(COLLECTIONS, "col_over", ("sources", half + ["S11"]))
    monkeypatch.setitem(COLLECTIONS, "col_half2", ("sources", half))
    assert len(clauses(f"{SOURCE}:col_half|col_half2|S15")) == 1
    message = refused(f"{SOURCE}:col_half|col_over|S15", error=CollectionTooBigToFilterError)
    assert f"{OR_LIST_MEMBER_LIMIT:,}" in message
    # the request's other collections count too
    refused(f"{SOURCE}:col_over,{COUNTRY}:col_eu|US,best_oa_location.source.id:col_half", error=CollectionTooBigToFilterError)
    # so do the members of `collection:`
    for members, ok in ((OR_LIST_MEMBER_LIMIT - 2, True), (OR_LIST_MEMBER_LIMIT - 1, False)):
        monkeypatch.setitem(COLLECTIONS, "col_works", ("works", [f"W{n}" for n in range(10, 10 + members)]))
        asked = f"collection:col_works,{COUNTRY}:col_eu|US"
        assert len(clauses(asked)) == 2 if ok else refused(asked, error=CollectionTooBigToFilterError)
    # a collection alone keeps its own limit
    assert len(clauses(f"{SOURCE}:col_over,best_oa_location.source.id:col_half")) == 2
    monkeypatch.setitem(COLLECTIONS, "col_huge", ("sources", [f"S{n}" for n in range(MAX_RESOLVED_IDS_PER_REQUEST + 1)]))
    refused(f"{SOURCE}:col_huge")


# ---------- the same query as OQL, there and back ----------

@pytest.mark.parametrize("filters", [
    f"{COUNTRY}:col_eu|US|CN", f"{COUNTRY}:col_eu|col_asia", f"{COUNTRY}:col_eu|col_asia|US",
    f"{COUNTRY}:!col_eu|US", f"{COUNTRY}:!col_eu|!US", f"{COUNTRY}:!US|col_eu", f"{COUNTRY}:!col_eu|col_asia", f"{COUNTRY}:!col_eu|col_asia|US|CN",
    f"{SOURCE}:col_js|col_js2|S19", f"{SOURCE}:!col_js|S19,{COUNTRY}:col_eu|US",
    "primary_location.source.type:col_types|book series",
    "primary_location.source.type:col_types|book series|conference",
])
def test_url_to_oql_to_url(filters):
    oqo = canonicalize_oqo(parse_url_to_oqo("works", filter_string=filters))
    echo = render_oqo_to_url(oqo)["filter"]
    clauses(echo)   # the echoed URL runs
    again = canonicalize_oqo(parse_url_to_oqo("works", filter_string=echo))
    assert json.dumps(again.to_dict(), sort_keys=True) == json.dumps(oqo.to_dict(), sort_keys=True)
    # and OQL reads every collection and value the URL does
    oql_body, url_body = json.dumps(oqo_to_q(oqo, works_fields).to_dict()), json.dumps(clauses(filters))
    for _, members in (COLLECTIONS[c] for c in COLLECTIONS if c in filters.replace("|", ",").replace(":", ",").replace("!", "").split(",")):
        for m in members:
            assert m in oql_body and m in url_body


def test_echo_folds_excluded_collections_into_the_clause_a_url_takes():
    oqo = OQO.from_dict({"get_rows": "works", "filter_rows": [
        {"column_id": COUNTRY, "value": c, "operator": "in collection", "is_negated": True} for c in ("col_eu", "col_asia")]})
    assert render_oqo_to_url(oqo)["filter"] == f"{COUNTRY}:!col_eu|col_asia"


# ---------- one entry of a nested list ----------

def test_a_collection_on_a_nested_list_matches_within_one_entry():
    """As OQL does: a trial where one investigator is in the collection AND has the role, not two people."""
    param = next(p for p, f in trials_fields.items() if f.nested_path == "investigators" and f.entity_type == "authors")
    other = next(p for p, f in trials_fields.items() if f.nested_path == "investigators" and f.entity_type == "countries")
    for value in ("col_people|A13", "col_people"):
        (clause,) = clauses(f"{param}:{value},{other}:FR", trials_fields)
        assert clause["nested"]["path"] == "investigators"
        assert len(clause["nested"]["query"]["bool"]["filter"]) == 2


def test_keywords_id_takes_no_collection_rather_than_a_500():
    from keywords.fields import fields_dict as keywords_fields
    assert "does not support" in refused("id:col_eu", keywords_fields)


def test_a_group_on_a_nested_list_counts_only_the_entries_the_collection_matches():
    from core.group_by.buckets import entry_filter
    by_country = next(f for f in trials_fields.values() if f.nested_path == "investigators" and f.entity_type == "countries")
    param = next(p for p, f in trials_fields.items() if f.nested_path == "investigators" and f.entity_type == "authors")
    for value, want in (("col_people|A13", {"A11", "A12", "A13"}), ("col_people", {"A11", "A12"})):
        entry = entry_filter(trials_fields, by_country, {"filters": map_filter_params(f"{param}:{value}")}).to_dict()
        (clause,) = entry["bool"]["filter"]
        assert codes(clause) == {f"https://openalex.org/{a}" for a in want}


# ---------- looking a list's collections up at the same time ----------

@pytest.fixture
def users_api(monkeypatch):
    """The real resolver over a fake users-api. Yields (calls, replies by collection, most calls at one time)."""
    import threading

    from flask import Flask

    from core import collection_resolver
    calls, replies, most, live, lock, asked_max = [], {}, [0], [0], threading.Lock(), []
    monkeypatch.setattr(collection_resolver.settings, "USERS_API_URL", "http://users-api.test")
    monkeypatch.setattr(core.filter, "resolve_collection", collection_resolver.resolve_collection)
    together = threading.Barrier(2, timeout=0.5)

    class Reply:
        def __init__(self, status_code, body=None):
            self.status_code, self.body = status_code, body

        def json(self):
            return self.body

    def get(url, params=None, headers=None, timeout=None):
        cid = url.split("/")[-2]
        with lock:
            calls.append((cid, (headers or {}).get("Authorization")))
            live[0] += 1
            most[0] = max(most[0], live[0])
        try:
            together.wait()   # two calls meet here only if they run at once
        except threading.BrokenBarrierError:
            pass
        with lock:
            live[0] -= 1
        found = replies.get(cid, COLLECTIONS.get(cid))
        if isinstance(found, Exception):
            raise found
        if found is None:
            return Reply(404)
        asked_max.append(params["max"])
        if len(found[1]) > params["max"]:
            return Reply(200, {"entity_type": found[0], "member_count": len(found[1]), "member_ids": None})
        return Reply(200, {"entity_type": found[0], "member_count": len(found[1]), "member_ids": found[1]})

    monkeypatch.setattr(collection_resolver.requests, "get", get)
    with Flask("t").test_request_context(headers={"Authorization": "Bearer caller"}):
        yield calls, replies, most, asked_max


def test_a_lists_collections_are_asked_for_at_once_as_the_caller_and_once_each(users_api):
    calls, _, most, _ = users_api
    (clause,) = clauses(f"{COUNTRY}:col_eu|col_asia|col_eu|US")
    assert codes(clause) == {"FR", "DE", "JP", "CN", "US"}
    assert sorted(calls) == [("col_asia", "Bearer caller"), ("col_eu", "Bearer caller")] and most[0] == 2
    clauses(f"{COUNTRY}:col_eu|col_asia|col_eu|US")   # a group_by re-run asks nothing again
    assert len(calls) == 2


def test_looking_up_at_once_keeps_every_check(users_api):
    import requests

    from core.exceptions import CollectionResolutionUnavailableError
    _, replies, _, _ = users_api
    refused(f"{COUNTRY}:col_eu|col_private|US", error=CollectionNotFoundError)
    assert "is type 'works'" in refused(f"{COUNTRY}:col_wrong|col_gone")   # the first problem named, as one by one
    replies["col_asia"] = requests.ConnectionError("down")
    refused(f"{COUNTRY}:col_eu|col_asia", error=CollectionResolutionUnavailableError)


def test_a_collection_over_the_list_limit_sends_its_count_not_its_ids(users_api):
    _, replies, _, asked_max = users_api
    replies["col_big"] = ("sources", [f"S{n}" for n in range(10, 11 + OR_LIST_MEMBER_LIMIT)])
    for asked in (f"{SOURCE}:col_big|S19", f"{SOURCE}:col_js|col_big"):
        assert f"up to {OR_LIST_MEMBER_LIMIT:,} members" in refused(asked, error=CollectionTooBigToFilterError)
    assert set(asked_max) == {OR_LIST_MEMBER_LIMIT}
    assert len(clauses(f"{SOURCE}:col_big")) == 1   # alone it keeps its own limit
    assert asked_max[-1] == MAX_RESOLVED_IDS_PER_REQUEST


def test_filters_without_a_list_are_looked_up_one_by_one_as_before(users_api):
    calls, _, most, _ = users_api
    assert len(clauses(f"{COUNTRY}:col_eu,{SOURCE}:col_js")) == 2
    assert [c for c, _ in calls] == ["col_eu", "col_js"] and most[0] == 1
