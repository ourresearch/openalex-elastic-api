"""oxjob #3396: an institution filter takes the institution's ROR ID. No ES: the
lookup is stubbed."""
import pytest

import core.institution_ror as ir
from core.exceptions import APIQueryParamsError, QueryTimeoutError
from core.utils import map_filter_params
from query_translation.oql_parser import parse_either
from query_translation.oqo import OQO
from query_translation.url_parser import parse_url_to_oqo
from query_translation.validator import validate_oqo

CNRS = "https://ror.org/02feahw73"
KNOWN = {"02feahw73": "I1294671590", "02vjkv261": "I154526488"}


@pytest.fixture(autouse=True)
def lookup(monkeypatch):
    asked = []

    class ES:
        def search(self, body, **_):
            rors = [r.removeprefix("https://ror.org/") for r in body["query"]["terms"]["ids.ror"]]
            asked.append(rors)
            return {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": [
                {"_source": {"id": f"https://openalex.org/{KNOWN[r]}", "ids": {"ror": f"https://ror.org/{r}"}}}
                for r in rors if r in KNOWN]}}

    monkeypatch.setattr(ir, "get_connection", ES)
    ir._cache.clear()
    return asked


@pytest.mark.parametrize("typed", [CNRS, "http://ror.org/02feahw73", "ror.org/02feahw73", "ror:02feahw73",
                                   "https://ROR.org/02FEAHW73", CNRS + "/"])
def test_every_way_to_write_a_ror_id(typed):
    assert ir.rors_to_ids("authorships.institutions.lineage", typed) == "I1294671590"


@pytest.mark.parametrize("value, read", [
    (f"!{CNRS}", "!I1294671590"),
    (f"{CNRS}|https://ror.org/02vjkv261", "I1294671590|I154526488"),
    (f"{CNRS}|I27837315", "I1294671590|I27837315"),
    (f"{CNRS} https://ror.org/02vjkv261", "I1294671590 I154526488"),
])
def test_not_or_and_lists(value, read):
    assert map_filter_params(f"authorships.institutions.lineage:{value}") == [{"authorships.institutions.lineage": read}]


@pytest.mark.parametrize("param", [
    "authorships.institutions.lineage", "authorships.institutions.id", "institutions.id", "corresponding_institution_ids",
    "last_known_institutions.lineage", "affiliations.institution.id", "lineage"])
def test_every_institution_filter(param):
    assert map_filter_params(f"{param}:{CNRS}") == [{param: "I1294671590"}]


@pytest.mark.parametrize("param", ["authorships.institutions.ror", "ror", "raw_affiliation_strings.search", "title.search",
                                   "authorships.author.id", "funders.id"])
def test_other_filters_keep_the_ror_id(param, lookup):
    assert map_filter_params(f"{param}:{CNRS}") == [{param: CNRS}]
    assert lookup == []


def test_openalex_ids_cost_no_lookup(lookup):
    value = "I1294671590|https://openalex.org/I27837315|null"
    assert ir.rors_to_ids("authorships.institutions.lineage", value) == value
    assert lookup == []


def test_a_list_costs_one_lookup_and_then_none(lookup):
    value = f"{CNRS}|https://ror.org/02vjkv261|{CNRS}"
    assert ir.rors_to_ids("authorships.institutions.lineage", value) == "I1294671590|I154526488|I1294671590"
    assert lookup == [["02feahw73", "02vjkv261"]]
    ir.rors_to_ids("authorships.institutions.id", value)
    assert len(lookup) == 1


def test_half_an_answer_is_not_a_missing_institution(monkeypatch):
    class ES:
        def search(self, **_):
            return {"timed_out": False, "_shards": {"failed": 1}, "hits": {"hits": []}}
    monkeypatch.setattr(ir, "get_connection", ES)
    with pytest.raises(QueryTimeoutError):
        ir.rors_to_ids("authorships.institutions.lineage", CNRS)
    assert ir._cache == {}


def test_unknown_ror_id_says_so():
    with pytest.raises(APIQueryParamsError, match="No institution in OpenAlex has the ROR ID https://ror.org/05k73zm37"):
        map_filter_params("authorships.institutions.lineage:https://ror.org/05k73zm37")


@pytest.mark.parametrize("value", ["https://ror.org/02feahw73x", "https://ror.org/02feahw73/about", "02feahw73",
                                   "not-ror.org/02feahw73", "https://ror.org/02feahw73-x", "https://example.org/ror:02feahw73"])
def test_what_is_not_a_ror_id_stays(value):
    assert ir.rors_to_ids("authorships.institutions.lineage", value) == value


def test_the_echo_names_the_openalex_id():
    oqo = parse_url_to_oqo("works", filter_string=f"authorships.institutions.lineage:!{CNRS}|https://ror.org/02vjkv261,type:article")
    assert "ror" not in str(oqo.to_dict()) and "I1294671590" in str(oqo.to_dict())


def test_oql_and_oqo():
    oqo = parse_either(f"works where institution is {CNRS}")
    assert validate_oqo(oqo).valid
    assert oqo.filter_rows[0].value == "I1294671590"
    oqo = parse_either(f"works where institution is ({CNRS} or I27837315) and year is 2024")
    assert validate_oqo(oqo).valid and "ror.org" not in str(oqo.to_dict())
    oqo = OQO.from_dict({"get_rows": "authors", "filter_rows": [{"column_id": "last_known_institutions.lineage", "value": CNRS}]})
    assert validate_oqo(oqo).valid and oqo.filter_rows[0].value == "I1294671590"


def test_oql_with_an_unknown_ror_id_is_invalid():
    oqo = parse_either("works where institution is https://ror.org/05k73zm37")
    result = validate_oqo(oqo)
    assert not result.valid
    assert "No institution in OpenAlex has the ROR ID https://ror.org/05k73zm37" in result.errors[0].message


def test_oql_reads_the_rest_of_a_list_with_an_unknown_ror_id():
    oqo = parse_either(f"works where institution is ({CNRS} or https://ror.org/05k73zm37)")
    assert not validate_oqo(oqo).valid
    assert "I1294671590" in str(oqo.to_dict()) and "02feahw73" not in str(oqo.to_dict())
