"""Works: an old award number finds the papers of its award (oxjob #2326, IAMHRF ask 3).

/awards?filter=funder_award_id:5R01DE022069-03 finds the NIH project R01DE022069 by its old year numbers, but
/works?filter=awards.funder_award_id:5R01DE022069-03 answered 0: a work's award carries only the number the award shows. The
works filter now also matches the works of every award listing the value among its old numbers, looked up on the awards
index (core.join_resolver.resolve_query_ids, faked here: no ES needed).
"""
import copy
import json

import pytest
from elasticsearch_dsl import Search

import core.join_resolver as J
from core.exceptions import APIQueryParamsError
from core.fields import TermField
from core.filter import filter_records
from core.properties import ENTITY_PROPERTIES
from works.fields import MAX_JOIN_IDS, fields_dict

PROJECT = "https://openalex.org/G3536819668"   # R01DE022069, NIDCR
OLD = {"5r01de022069-03": [PROJECT], "5r01de022069-02": [PROJECT], "shared-old-number": ["https://openalex.org/G1", "https://openalex.org/G2"]}
LOOKUPS = []


@pytest.fixture(autouse=True)
def fake_awards_index(monkeypatch):
    LOOKUPS.clear()

    def fake(entity, q, cache_text, limit, request_timeout=None):
        numbers = q.to_dict()["terms"]["alternate_funder_award_ids.lower"]
        LOOKUPS.append((entity, numbers, cache_text, limit))
        if "too-many" in numbers:
            return None   # more than the limit
        return sorted({i for n in numbers for i in OLD.get(n, [])})

    monkeypatch.setattr(J, "resolve_query_ids", fake)


def query(value):
    f = copy.deepcopy(fields_dict["awards.funder_award_id"])
    f.value = value
    return f.build_query().to_dict()


def before(value):
    """What the filter built before: a plain TermField on the shown number."""
    f = TermField(param="awards.funder_award_id")
    f.value = value
    return f.build_query().to_dict()


def filtered(value):
    return filter_records(fields_dict, [{"awards.funder_award_id": value}], Search()).to_dict()["query"]


def test_iamhrfs_example_finds_the_projects_papers():
    assert query("5R01DE022069-03") == {"bool": {"should": [before("5R01DE022069-03"), {"terms": {"awards.id": [PROJECT]}}],
                                                 "minimum_should_match": 1}}
    assert LOOKUPS == [("awards", ["5r01de022069-03"], "old_award_numbers|5r01de022069-03", MAX_JOIN_IDS)]


def test_a_number_no_award_lists_as_old_is_as_before():
    for value in ("R01DE022069", "973 Program", "5R01DE022069-99"):
        assert query(value) == before(value)


def test_negation_excludes_the_shown_number_and_the_old_ones():
    assert query("!5R01DE022069-03") == {"bool": {"must_not": [before("5R01DE022069-03"), {"terms": {"awards.id": [PROJECT]}}]}}
    assert query("!R01DE022069") == before("!R01DE022069")


def test_null_and_not_null_read_the_shown_number_as_before():
    for value in ("null", "!null"):
        assert query(value) == before(value)
    assert LOOKUPS == []


def test_an_or_list_looks_up_its_numbers_once():
    plain = TermField(param="awards.funder_award_id")
    q = filtered("R01DE022069|5R01DE022069-02")
    assert q == {"bool": {"filter": [{"bool": {"should": [plain.build_terms_query(["R01DE022069", "5R01DE022069-02"]).to_dict(),
                                                           {"terms": {"awards.id": [PROJECT]}}], "minimum_should_match": 1}}]}}
    assert [numbers for _, numbers, _, _ in LOOKUPS] == [["5r01de022069-02", "r01de022069"]]


def test_an_or_list_with_null_keeps_the_missing_clause():
    plain = TermField(param="awards.funder_award_id")
    q = copy.deepcopy(fields_dict["awards.funder_award_id"]).build_terms_query(["5R01DE022069-03", "null"]).to_dict()
    assert q == {"bool": {"should": [plain.build_terms_query(["5R01DE022069-03", "null"]).to_dict(),
                                     {"terms": {"awards.id": [PROJECT]}}], "minimum_should_match": 1}}


def test_a_negated_or_list_negates_each_number_with_its_old_ones():
    q = json.dumps(filtered("!5R01DE022069-03|R01DE022069"))
    assert q.count(PROJECT) == 1 and q.count("must_not") == 2


def test_an_old_number_of_several_awards_finds_each_ones_papers():
    both = {"terms": {"awards.id": ["https://openalex.org/G1", "https://openalex.org/G2"]}}
    assert query("shared-old-number")["bool"]["should"][1] == both
    assert query("!shared-old-number") == {"bool": {"must_not": [before("shared-old-number"), both]}}
    q = filtered("shared-old-number|5R01DE022069-03")["bool"]["filter"][0]["bool"]["should"][1]
    assert q == {"terms": {"awards.id": ["https://openalex.org/G1", "https://openalex.org/G2", PROJECT]}}


def test_the_cached_lookup_is_keyed_by_its_numbers():
    """Same numbers in any case or order share one cache entry; different numbers never do."""
    query("5R01DE022069-03")
    query("5r01de022069-03")
    query("5R01DE022069-02")
    filtered("5R01DE022069-02|5R01DE022069-03")
    filtered("5r01de022069-03|5R01DE022069-02")
    one, same, other, pair, same_pair = [cache_text for _, _, cache_text, _ in LOOKUPS]
    assert one == same and pair == same_pair and len({one, other, pair}) == 3


def test_past_the_join_cap_a_json_400_not_a_huge_query():
    with pytest.raises(APIQueryParamsError) as err:
        query("too-many")
    assert "Filter by awards.id instead" in str(err.value)


def test_the_catalog_entry_is_unchanged():
    prop = ENTITY_PROPERTIES["works"]["awards.funder_award_id"]
    assert prop.type == "string" and prop.operators == ["eq", "or", "not", "null"]
    assert fields_dict["awards.funder_award_id"].es_sort_field() == "awards.funder_award_id"
