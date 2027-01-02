"""A link filter finds a work by the http or the https form of its stored link, and a country's name gets its own code
in the error, not another country's (oxjob #4160). No ES, no app."""
import pytest
from elasticsearch_dsl import Search

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from query_translation.oqo_to_es import _translate_leaf
from query_translation.oqo import LeafFilter
from works.fields import fields_dict

HTTP, HTTPS = "http://arxiv.org/abs/1706.03762", "https://arxiv.org/abs/1706.03762"
OTHER = "https://hal.science/hal-1"
LINKS = {
    "locations.landing_page_url": "locations_full.landing_page_url",
    "primary_location.landing_page_url": "primary_location.landing_page_url",
    "best_oa_location.landing_page_url": "best_oa_location.landing_page_url",
}


def _filters(key, value):
    return filter_records(fields_dict, [{key: value}], Search()).to_dict()["query"]["bool"]


def _terms(clause, es_field):
    """The links a `terms` clause looks for."""
    assert list(clause) == ["terms"], clause
    return set(clause["terms"][es_field])


@pytest.mark.parametrize("key, es_field", LINKS.items())
@pytest.mark.parametrize("typed", [HTTP, HTTPS, f'"{HTTPS}"', "HTTPS://arxiv.org/abs/1706.03762"])
def test_either_scheme_looks_for_both(key, es_field, typed):
    assert {HTTP, HTTPS} <= _terms(_filters(key, typed)["filter"][0], es_field)


@pytest.mark.parametrize("key, es_field", LINKS.items())
def test_lists_and_negation_look_for_both(key, es_field):
    both = {HTTP, HTTPS, OTHER, OTHER.replace("https", "http")}
    assert _terms(_filters(key, f"{HTTPS}|{OTHER}")["filter"][0], es_field) == both
    assert _terms(_filters(key, f"!{HTTPS}")["filter"][0]["bool"]["must_not"][0], es_field) == {HTTP, HTTPS}
    assert str(_filters(key, f"!{HTTPS}|{OTHER}")).count("must_not") == 2     # NOT one, AND NOT the other


def test_a_list_has_no_repeats():
    found = _filters("locations.landing_page_url", f"{HTTP}|{HTTPS}")["filter"][0]
    assert len(found["terms"]["locations_full.landing_page_url"]) == 2


def test_null_and_values_that_are_not_web_links_are_as_before():
    key, es_field = "locations.landing_page_url", "locations_full.landing_page_url"
    assert _filters(key, "!null")["filter"] == [{"exists": {"field": es_field}}]
    assert _filters(key, "ftp://a.org/x")["filter"] == [{"term": {es_field: "ftp://a.org/x"}}]
    should = _filters(key, f"{HTTPS}|null")["filter"][0]["bool"]["should"]
    assert _terms(should[0], es_field) == {HTTP, HTTPS}
    assert should[1] == {"bool": {"must_not": [{"exists": {"field": es_field}}]}}


@pytest.mark.parametrize("negated", [False, True])
def test_oql_runs_the_same_query(negated):
    leaf = LeafFilter(column_id="locations.landing_page_url", value=HTTPS, is_negated=negated)
    url = _filters("locations.landing_page_url", ("!" if negated else "") + HTTPS)["filter"][0]
    assert _translate_leaf(leaf, fields_dict).to_dict() == url


def _error(value, key="authorships.countries"):
    with pytest.raises(APIQueryParamsError) as err:
        filter_records(fields_dict, [{key: value}], Search())
    return str(err.value)


@pytest.mark.parametrize("name, code", [
    ("South Korea", "KR"), ("North Korea", "KP"), ("Republic of Korea", "KR"), ("United Kingdom", "GB"),
    ("United Arab Emirates", "AE"), ("New Zealand", "NZ"), ("South Africa", "ZA"), ("Papua New Guinea", "PG"),
    ("The Netherlands", "NL"), ("Cape Verde", "CV"), ("Wales", "GB"), ("Saint Lucia", "LC"),
    ("Democratic Republic of the Congo", "CD"),
])
def test_a_country_name_gets_its_own_code_quoted_or_not(name, code):
    for value in (name, f'"{name}"', f"!{name}", f"{name}|US", f"  {name.replace(' ', '  ')} "):
        message = _error(value)
        assert f"'{name}' is not a country code" in message and f"Use authorships.countries:{code} (" in message


@pytest.mark.parametrize("value", [
    "South", "United", "Saint", "US South", "US !New", "Korea North", "Guinea Bissau", "Congo Kinshasa", "Hong Kong SAR",
    "Zaire", "Formosa", '"Republic of China"',
])
def test_a_value_that_names_no_country_in_full_suggests_none(value):
    message = _error(value)
    assert "Use authorships" not in message and "https://api.openalex.org/countries" in message


def test_a_list_of_codes_still_names_the_wrong_one():
    for value, name, code in (("CA usa", "usa", "US"), ("US Korea", "Korea", "KR"), ("EL SA", "EL", "GR")):
        assert f"'{name}' is not a country code" in _error(value) and f"Use authorships.countries:{code} (" in _error(value)
    assert _filters("authorships.countries", "US CA")
