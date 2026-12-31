"""Authors `current_institutions`: where the author works now, set by them or a curator (oxjob #4071).

Always in the response, [] when nobody has set it or the doc has no key; its words never mean last known institution.
"""
import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.utils import AttrDict

from authors.fields import fields_dict
from authors.schemas import AuthorsSchema
from core.display_names import DISPLAY_NAME_OVERRIDES, resolve_display_name
from core.filter import filter_records
from query_translation.oql_lang import parse, render

BU = {"id": "https://openalex.org/I111088046", "ror": "https://ror.org/05qwgg493", "display_name": "Boston University",
      "country_code": "US", "type": "education", "lineage": ["https://openalex.org/I111088046"]}
UBC = {**BU, "id": "https://openalex.org/I141945490", "display_name": "University of British Columbia"}
LAST = {"id": "https://openalex.org/A1", "last_known_institutions": [BU]}


@pytest.mark.parametrize("doc, expected", [
    (LAST, []),                                        # no key yet: never filled from last_known_institutions
    ({**LAST, "current_institutions": None}, []),
    ({**LAST, "current_institutions": []}, []),
    ({**LAST, "current_institutions": [UBC, BU]}, [UBC, BU]),   # all of them, in the stored order
])
@pytest.mark.parametrize("only", [("id", "current_institutions"), ("current_institutions",)])
def test_always_in_the_response(doc, expected, only):
    out = AuthorsSchema(only=only).dump(AttrDict(doc))
    assert [dict(i) for i in out["current_institutions"]] == expected


@pytest.mark.parametrize("param, value, stored", [
    ("current_institutions.id", "I111088046", "https://openalex.org/I111088046"),
    ("current_institutions.lineage", "I111088046", "https://openalex.org/I111088046"),
    ("current_institutions.ror", "https://ror.org/05qwgg493", "https://ror.org/05qwgg493"),
])
def test_filters_query_as_last_known_does(param, value, stored):
    def query(p):
        return str(filter_records(fields_dict, [{p: value}], Search()).to_dict()["query"])
    twin = param.replace("current", "last_known")
    assert query(param) == query(twin).replace("last_known_institutions", "current_institutions")
    assert stored.lower() in query(param).lower()


@pytest.mark.parametrize("word, column", [("current institution", "current_institutions.lineage"),
                                          ("exact current institution", "current_institutions.id")])
def test_words(word, column):
    oql = f"authors where {word} is (I111088046)"
    oqo = parse(oql)
    assert [r.column_id for r in oqo.filter_rows] == [column]
    assert render(oqo) == oql
    assert resolve_display_name("authors", column)[0] == word


def test_no_other_column_answers_to_current_institution():
    for column, entry in DISPLAY_NAME_OVERRIDES["authors"].items():
        names = [entry.get("display_name") or ""] + (entry.get("aliases") or [])
        if not column.startswith("current_institutions."):
            assert not [n for n in names if "current" in n.lower()], column
