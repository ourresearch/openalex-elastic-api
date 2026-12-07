"""Parent link types from 7 Dec 2026 (oxjob #2724): subwork, component and data-series. No ES.

volume and part retired. Until 1 March 2027 a filter value `volume` reads as `subwork`; `part` answers a JSON 400
naming subwork and component (its links split between the two). Both hold on every path that asks for a parent link
type: parent_works.link_type and its old name parent_works.relationship (one value, a negation, an OR list, a negated
OR list, any id form), OQL and OQO, and /links link_type.

    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_parthood_link_types_2724.py -q
"""
import logging

import pytest
from elasticsearch_dsl import AttrDict, Search

from core.entities import get_entity_type
from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.group_by.display_names import get_key_display_name
from core.parent_link_types import PART_OF_LINK_TYPES, parent_link_type_key, retired_link_type_problem
from core.utils import map_filter_params
from query_translation import oql_lang as L
from query_translation.oqo_to_es import oqo_to_q
from query_translation.url_parser import parse_url_to_oqo
from query_translation.validator import validate_oqo
from works.fields import fields_dict

logging.getLogger("core.merged_ids").setLevel(logging.CRITICAL)

FIELD = "parent_works.link_type.lower"
KEYS = ["parent_works.link_type", "parent_works.relationship"]
VALUES = ["citation", "subwork", "component", "data-series", "review", "translation", "summary", "retraction",
          "withdrawal", "removal"]


def _url(url_filter):
    """The query a URL filter runs (the /works path)."""
    return filter_records(fields_dict, map_filter_params(url_filter), Search()).to_dict()["query"]["bool"]["filter"]


def _oqo(url_filter):
    return parse_url_to_oqo("works", filter_string=url_filter)


def _term(value):
    return {"term": {FIELD: value}}


def _not(value):
    return {"bool": {"must_not": [_term(value)]}}


# --- the vocabulary ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("entity", ["link-types", "relationships"])
def test_the_vocabulary_has_subwork_and_no_volume_or_part(entity):
    rows = [(v["id"].split("/")[1], v["display_name"]) for v in get_entity_type(entity).values]
    assert [key for key, _ in rows] == VALUES
    assert ("subwork", "Subwork") in rows
    assert PART_OF_LINK_TYPES == ("subwork", "component", "data-series")


@pytest.mark.parametrize("group_by", KEYS)
@pytest.mark.parametrize("key,name", [("subwork", "Subwork"), ("component", "Component"),
                                      ("data-series", "Data series")])
def test_group_by_rows_are_named_from_the_new_values(group_by, key, name):
    assert get_key_display_name(AttrDict({"key": key}), group_by) == name


@pytest.mark.parametrize("key", KEYS)
def test_group_by_and_sort_read_the_link_type_field(key):
    field = fields_dict[key]
    assert (field.alias or field.es_sort_field()) == "parent_works.link_type"
    assert field.es_sort_field() == "parent_works.link_type"


def test_the_filter_docstring_names_the_new_values():
    doc = fields_dict["parent_works.link_type"].docstring
    assert "subwork" in doc and "component" in doc and "data-series" in doc
    assert "volume (" not in doc and "part (" not in doc
    assert "a chapter in an edited book" in doc and "a figure, table, supplement, data file, page or" in doc


# --- volume reads as subwork until 1 March 2027 --------------------------------------------------------------------
@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["volume", "Volume", "link-types/volume", "relationships/volume",
                                   "https://openalex.org/link-types/volume",
                                   "https://openalex.org/relationships/volume"])
def test_volume_reads_as_subwork_in_a_url_filter(key, value):
    assert _url(f"{key}:{value}") == [_term("subwork")]
    assert _url(f"{key}:!{value}") == [_not("subwork")]


@pytest.mark.parametrize("key", KEYS)
def test_volume_reads_as_subwork_in_or_lists_and_negated_or_lists(key):
    assert _url(f"{key}:volume|component") == [{"terms": {FIELD: ["subwork", "component"]}}]
    assert _url(f"{key}:!volume|component") == [_not("subwork"), _not("component")]
    assert _url(f"{key}:null") == [{"bool": {"must_not": [{"exists": {"field": FIELD}}]}}]


@pytest.mark.parametrize("key", KEYS)
def test_volume_reads_as_subwork_in_oqo_and_oql(key):
    for url_filter, expected in [(f"{key}:volume", _term("subwork")),
                                 (f"{key}:!volume|data-series", {"bool": {"must_not": [_term("subwork"),
                                                                                       _term("data-series")]}})]:
        oqo = _oqo(url_filter)
        assert validate_oqo(oqo).valid, validate_oqo(oqo).to_dict()
        assert oqo_to_q(oqo, fields_dict).to_dict() == expected
    oqo = L.parse("works where link type to parent work is volume")
    assert validate_oqo(oqo).valid
    assert oqo_to_q(oqo, fields_dict).to_dict() == _term("subwork")


def test_other_link_type_filters_do_not_rewrite():
    assert _url("parent_works.link_type:component") == [_term("component")]
    assert _url("pull_notice_works.link_type:retraction") == [{"term": {"pull_notice_works.link_type.lower":
                                                                        "retraction"}}]
    assert parent_link_type_key("Component") == "Component"  # matched on the lowercase subfield anyway


# --- part answers a 400 naming subwork and component ----------------------------------------------------------------
def _says_split(message):
    assert "part was retired on 7 December 2026" in message
    assert "parent_works.link_type:subwork" in message and "parent_works.link_type:component" in message


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["part", "PART", "link-types/part", "relationships/part",
                                   "https://openalex.org/relationships/part", "!part", "part|component",
                                   "!component|part", "subwork|part"])
def test_part_is_a_400_in_a_url_filter(key, value):
    with pytest.raises(APIQueryParamsError) as err:
        _url(f"{key}:{value}")
    _says_split(str(err.value))


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["part", "!part", "link-types/part", "component|part", "!part|component"])
def test_part_is_invalid_in_oqo_with_the_same_message(key, value):
    result = validate_oqo(_oqo(f"{key}:{value}")).to_dict()
    assert [e["type"] for e in result["errors"]] == ["invalid_value"]
    _says_split(result["errors"][0]["message"])


def test_part_is_invalid_in_oql():
    result = validate_oqo(L.parse("works where link type to parent work is part")).to_dict()
    assert [e["type"] for e in result["errors"]] == ["invalid_value"]
    _says_split(result["errors"][0]["message"])


def test_an_unknown_value_still_gets_the_usual_error():
    result = validate_oqo(_oqo("parent_works.link_type:chapter")).to_dict()
    assert result["errors"][0]["message"].startswith("Value 'chapter' is not a valid link-types code")
    assert retired_link_type_problem("chapter") == (False, None)
    assert retired_link_type_problem("relationships/volume") == (True, None)


# --- /links link_type -----------------------------------------------------------------------------------------------
def test_links_reads_volume_as_subwork_and_refuses_part():
    import links.views as lv

    assert lv.RELATIONSHIPS == VALUES
    assert lv.PART_OF == ["subwork", "component", "data-series"]
    assert lv.relationships("volume") == ["subwork"]
    assert lv.relationships("link-types/volume|component") == ["subwork", "component"]
    assert lv.relationships("https://openalex.org/relationships/subwork") == ["subwork"]
    for value in ("part", "relationships/part", "citation|part"):
        with pytest.raises(APIQueryParamsError) as err:
            lv.relationships(value, "link_type")
        assert "link_type:subwork" in str(err.value) and "link_type:component" in str(err.value)
    assert "subwork, component, data-series" in lv.EXAMPLES
