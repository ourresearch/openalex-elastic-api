"""oxjob #3353: fixes from the help-docs review."""
import pytest

from core.exceptions import APIQueryParamsError
from core.fields import TermField
from core.utils import map_sort_params
from query_translation.oqo import OQO
from query_translation.validator import validate_oqo


def test_a_leading_minus_sort_says_how_to_sort_descending():
    with pytest.raises(APIQueryParamsError) as err:
        map_sort_params("-cited_by_count")
    assert "sort=cited_by_count:desc" in str(err.value)


@pytest.mark.parametrize("param, value, url", [
    ("fields.id", "27", "https://openalex.org/fields/27"),
    ("fields.id", "https://openalex.org/fields/27", "https://openalex.org/fields/27"),
    ("subfields.id", "2718", "https://openalex.org/subfields/2718"),
    ("subfields.id", "subfields/2718", "https://openalex.org/subfields/2718"),
])
def test_domain_and_field_id_filters_match_the_indexed_urls(param, value, url):
    f = TermField(param=param)
    f.value = value
    assert url in str(f.build_query().to_dict())


def test_an_oql_sample_over_10000_is_refused():
    oqo = OQO.from_dict({"get_rows": "works", "sample": 20000})
    errors = validate_oqo(oqo).errors
    assert any(e.type == "invalid_sample" for e in errors)
    ok = OQO.from_dict({"get_rows": "works", "sample": 10000})
    assert not any(e.type == "invalid_sample" for e in validate_oqo(ok).errors)


@pytest.mark.parametrize("qs, corpus", [
    ("/?oql=x&include_xpac=true", "all"),
    ("/?oql=x", "core"),
])
def test_the_oql_echo_carries_include_xpac(qs, corpus):
    import flask
    from query_translation.execution import _echo_oqo
    app = flask.Flask(__name__)
    oqo = OQO.from_dict({"get_rows": "works", "filter_rows": [{"column_id": "publication_year", "value": 2020}]})
    with app.test_request_context(qs):
        assert _echo_oqo(oqo).corpus == corpus
    authors = OQO.from_dict({"get_rows": "authors"})
    with app.test_request_context("/?oql=x&include_xpac=true"):
        assert _echo_oqo(authors).corpus == "core"


def test_the_free_check_refuses_a_sampled_summary():
    oqo = OQO.from_dict({"get_rows": "works", "sample": 500, "calculate": [{"measure": "count"}]})
    assert any(e.type == "invalid_sample" for e in validate_oqo(oqo).errors)
