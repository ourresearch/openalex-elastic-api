"""The works default view leaves out pieces of other works (oxjob #2065, step 2; by link type, oxjob #2724). No ES.

hidden = a component or data-series parent link and no subwork link, with the core corpus only; a filter whose KEY is
exactly a parent-child column, or a filter that looks works up by identifier, brings the pieces back, and so does
include_parts=true. No public word for "hidden".

    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_default_view.py -q
"""
import json
import logging

import pytest
from elasticsearch_dsl import Search
from flask import Flask

from core.default_view import (HIDDEN_BY_PUBLIC_FILTERS, HIDDEN_PIECE_FIELD, HIDDEN_PIECES_KEY, HIDE_PIECES_FILTER,
                               PIECE_FILTER_KEYS, hidden_by_public_filters_query, hides_pieces, lifts_hiding,
                               request_filter_keys, request_filter_params, visible_works_query)
from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.properties import ENTITY_PROPERTIES
from core.utils import map_filter_params
from core.vector_index import _pop_corpus_clause
from query_translation.execution import _corpus_qs, _hides_pieces
from query_translation.url_parser import parse_url_to_oqo
from query_translation.oqo import OQO
from works.fields import fields_dict

logging.getLogger("core.merged_ids").setLevel(logging.CRITICAL)

PIECE_LINK = {"terms": {"parent_works.link_type.lower": ["component", "data-series"]}}
NO_SUBWORK_LINK = {"bool": {"must_not": [{"term": {"parent_works.link_type.lower": "subwork"}}]}}
VISIBLE = {"bool": {"must_not": [{"term": {"is_non_traditional_child": True}}]}}
CORE = {"term": {"is_xpac": "false"}}


def _filters(filter_params):
    return filter_records(fields_dict, filter_params, Search()).to_dict()["query"]["bool"]["filter"]


# --- the rule ------------------------------------------------------------------------------------
def test_the_default_view_reads_one_internal_boolean():
    assert HIDDEN_PIECE_FIELD == "is_non_traditional_child"
    assert visible_works_query().to_dict() == VISIBLE  # a doc without the field is not hidden


def test_the_boolean_is_a_fold_of_the_public_rule():
    """The equivalence the default view rests on (oxjob #2724): walden writes `is_non_traditional_child: true` on
    exactly the works that have a component or data-series parent link and no subwork link, so

        corpus=all minus filter=parent_works.link_type:component|data-series,parent_works.link_type:!subwork
            ==  the default view's hidden set

    This test pins the public side (the query below is what those two filters run); the live index
    is compared by scripts/check_default_view_fold.py."""
    assert HIDDEN_BY_PUBLIC_FILTERS == [{"parent_works.link_type": "component|data-series"},
                                        {"parent_works.link_type": "!subwork"}]
    public = hidden_by_public_filters_query().to_dict()
    assert public == {"bool": {"filter": [PIECE_LINK, NO_SUBWORK_LINK]}}
    assert public["bool"]["filter"] == _filters(map_filter_params(
        "parent_works.link_type:component|data-series,parent_works.link_type:!subwork"))


def test_the_rule_is_no_longer_the_type():
    """Until 7 Dec 2026 the rule was has_parent_work:true AND is_traditional:false (oxjob #2065). A subwork shows
    whatever its type; a component hides whatever its type (oxjob #2724)."""
    public = json.dumps(hidden_by_public_filters_query().to_dict())
    assert "type" not in public.replace("link_type", "") and "parent_works.id" not in public


def test_the_boolean_stays_internal():
    from works.schemas import WorksSchema

    assert HIDDEN_PIECE_FIELD not in fields_dict
    assert HIDDEN_PIECE_FIELD not in ENTITY_PROPERTIES["works"]
    assert HIDDEN_PIECE_FIELD not in WorksSchema._declared_fields
    with pytest.raises(APIQueryParamsError):
        _filters([{HIDDEN_PIECE_FIELD: "true"}])


def test_no_public_word_for_hidden():
    assert HIDDEN_PIECES_KEY not in fields_dict
    assert HIDDEN_PIECES_KEY not in ENTITY_PROPERTIES["works"]
    assert not any("hidden" in key or "hide" in key for key in fields_dict)
    for spelling in (HIDDEN_PIECES_KEY, HIDDEN_PIECES_KEY.replace("_", "-", 1), "-default.hide-pieces"):
        with pytest.raises(APIQueryParamsError) as err:
            map_filter_params(f"type:article,{spelling}:true")
        assert "is not a valid field" in str(err.value)
    assert request_filter_params(f"{HIDDEN_PIECES_KEY}:false") == []  # the view answers the 400


def test_the_server_side_default_filters_as_the_rule_beside_the_corpus():
    assert _filters([{"is_xpac": "false"}, HIDE_PIECES_FILTER, {"type": "dataset"}]) == [
        CORE, VISIBLE, {"term": {"type.lower": "dataset"}}]


# --- opt-in: exact keys only ---------------------------------------------------------------------
@pytest.mark.parametrize("filter_string", [
    "lineage:W1", "lineage:!W1", "lineage:W1|W2", "type:article,lineage:W1",
    "has_parent_work:true", "has_parent_work:false", "has-parent-work:true",
    "parent_works.id:W1", "parent_works.id:!W1|W2", "parent-works.id:W1",
    "parent_works.relationship:component", "parent_works.relationship:!volume",
    "parent_works.link_type:component", "parent_works.link_type:!volume",  # its new name (oxjob #2481)
    "parent_works.link_type:subwork", "parent_works.link_type:component|data-series",  # oxjob #2724
])
def test_a_parent_child_filter_lifts_the_rule(filter_string):
    assert lifts_hiding(request_filter_keys(filter_string))
    assert not hides_pieces(None, False, request_filter_params(filter_string))
    assert not hides_pieces("core", False, request_filter_params(filter_string))


@pytest.mark.parametrize("filter_string", [
    "authorships.institutions.lineage:I123",
    "institution_assertions.lineage:I123",
    "primary_location.source.host_organization_lineage:P1",
    "locations.source.host_institution_lineage:I123",
    "locations.source.publisher_lineage:P1",
    "is_traditional:false", "is_traditional:true", "type:dataset", "child_works_count:>0",
    "title.search:lineage", "display_name.search:has_parent_work", "doi:10.1/lineage:W1",
    "",
])
def test_no_other_filter_lifts_it(filter_string):
    assert not lifts_hiding(request_filter_keys(filter_string))
    assert hides_pieces(None, False, request_filter_params(filter_string))


def test_the_opt_in_keys_are_the_parent_child_filters():
    assert PIECE_FILTER_KEYS == {"has_parent_work", "parent_works.id", "parent_works.relationship",
                                 "parent_works.link_type", "lineage"}
    assert PIECE_FILTER_KEYS <= set(fields_dict)


# --- corpus --------------------------------------------------------------------------------------
@pytest.mark.parametrize("corpus,include_xpac,filter_string,hides", [
    (None, False, "", True),                       # the /works default
    ("core", False, "", True),
    ("CORE", False, "type:book", True),
    ("all", False, "", False),                     # both back: expansion works and hidden pieces
    ("expansion", False, "", False),               # unchanged: is_xpac:true only
    (None, True, "", False),                       # legacy include_xpac=true means corpus=all
    (None, False, "is_xpac:true", False),          # legacy spelling of corpus=expansion
    (None, False, "is_xpac:false", True),          # legacy spelling of corpus=core
    ("core", False, "lineage:W1", False),
])
def test_the_rule_rides_with_the_core_corpus(corpus, include_xpac, filter_string, hides):
    assert hides_pieces(corpus, include_xpac, request_filter_params(filter_string)) is hides


# --- the OQO executor mirrors the REST view ------------------------------------------------------
NOT_PULLED = {"bool": {"must_not": [{"term": {"is_pulled": "true"}}]}}


def _oqo_qs(url_filter="", corpus=None, args=""):
    """The corpus and pieces clauses; the pulled rule (oxjob #2264), on every works execution whatever the corpus,
    is left out here and tested in test_include_pulled.py."""
    oqo = parse_url_to_oqo("works", filter_string=url_filter or None, corpus=corpus)
    with Flask(__name__).test_request_context("/" + args):
        return [q.to_dict() for q in _corpus_qs(oqo, "walden") if q.to_dict() != NOT_PULLED]


def test_oqo_default_is_core_and_visible():
    assert _oqo_qs() == [CORE, VISIBLE]
    assert _oqo_qs("type:dataset") == [CORE, VISIBLE]
    assert _oqo_qs(corpus="core") == [CORE, VISIBLE]


def test_oqo_corpus_all_and_expansion():
    assert _oqo_qs(corpus="all") == []
    assert _oqo_qs(corpus="expansion") == [{"term": {"is_xpac": "true"}}]
    assert _oqo_qs(args="?include_xpac=true") == []


@pytest.mark.parametrize("url_filter", ["lineage:W3109397498", "lineage:!W3109397498", "has_parent_work:true",
                                        "parent_works.id:W3109397498|W2741809807",
                                        "parent_works.relationship:component"])
def test_oqo_parent_child_filter_lifts_only_the_rule(url_filter):
    assert _oqo_qs(url_filter) == [CORE]  # the corpus stays


@pytest.mark.parametrize("url_filter", ["authorships.institutions.lineage:I27837315", "is_traditional:false",
                                        "child_works_count:>0"])
def test_oqo_other_filters_do_not_lift_it(url_filter):
    assert _oqo_qs(url_filter) == [CORE, VISIBLE]


def test_oqo_nested_leaf_lifts_it():
    oqo = OQO.from_dict({"get_rows": "works", "filter_rows": [
        {"column_id": "type", "value": "dataset"},
        {"join": "or", "filters": [
            {"column_id": "publication_year", "value": 2024},
            {"join": "and", "filters": [{"column_id": "lineage", "value": "W3109397498", "is_negated": True}]},
        ]},
    ]})
    nested_other = OQO.from_dict({"get_rows": "works", "filter_rows": [
        {"join": "or", "filters": [{"column_id": "authorships.institutions.lineage", "value": "I27837315"},
                                   {"column_id": "is_traditional", "value": False}]}]})
    with Flask(__name__).test_request_context("/"):
        assert not _hides_pieces(oqo, "walden")
        assert _hides_pieces(nested_other, "walden")
        # a walk back to works from another entity: that entity's own `lineage` is not the works column
        institutions = OQO.from_dict({"get_rows": "institutions",
                                      "filter_rows": [{"column_id": "lineage", "value": "I27837315"}]})
        from dataclasses import replace
        assert _hides_pieces(replace(institutions, get_rows="works"), "walden", works_filters=False)


def test_only_works_have_the_rule():
    with Flask(__name__).test_request_context("/"):
        assert _corpus_qs(OQO.from_dict({"get_rows": "authors"}), "walden") == []


# --- semantic search: checked on the works index with the corpus --------------------------------
def test_vector_path_checks_the_rule_on_the_works_index():
    params = {"filters": [{"is_xpac": "false"}, HIDE_PIECES_FILTER, {"type": "article"}]}
    assert _pop_corpus_clause(params) == {"bool": {"filter": [CORE, VISIBLE]}}
    assert params["filters"] == [{"type": "article"}]  # the vector index never sees the internal key


# --- include_parts=true: the switch (decision 4a; it keeps its name, oxjob #2724) ---------------------------
from flask import request as flask_request  # noqa: E402
from werkzeug.datastructures import MultiDict  # noqa: E402

from autocomplete.shared import hides_pieces_in_autocomplete  # noqa: E402
from autocomplete.validate import validate_entity_autocomplete_params, validate_full_autocomplete_params  # noqa: E402
from core.default_view import PARTS_PARAMS, include_parts_param, parts_flag_value, shows_pieces  # noqa: E402
from core.validate import validate_params  # noqa: E402

SPELLINGS = ("include_parts", "include-parts")
# Not a parameter: one name for one link type would read as leaving data-series records out (oxjob #2724).
NOT_A_PARAMETER = ("include_components", "include-components")


@pytest.mark.parametrize("value,expected", [
    ("true", True), ("True", True), ("TRUE", True), ('"true"', True), (" true ", True),
    ("false", False), ("False", False), ("", False),
])
def test_include_parts_takes_true_or_false_in_any_case(value, expected):
    assert parts_flag_value(value) is expected


@pytest.mark.parametrize("name", SPELLINGS)
@pytest.mark.parametrize("value", ["banana", "1", "yes", "t"])
def test_a_bad_value_is_a_400_naming_the_parameter_given(name, value):
    with pytest.raises(APIQueryParamsError) as err:
        include_parts_param(MultiDict({name: value}))
    assert str(err.value).startswith(f"{name} takes true or false, not '{value}'.")
    assert str(err.value).endswith(
        "include_parts=true brings back parts of other works (components such as figures, data files and book "
        "front matter, and single records of a data series) that the default view leaves out.")


def test_one_name_in_both_spellings():
    assert PARTS_PARAMS == SPELLINGS
    for name in SPELLINGS:
        assert include_parts_param(MultiDict({name: "true"})) is True
        assert include_parts_param(MultiDict({name: "false"})) is False
        assert include_parts_param(MultiDict({name: "TRUE"})) is True
    assert include_parts_param(MultiDict({})) is None
    for name in NOT_A_PARAMETER:  # ignored here; the door's parameter check answers the 400
        assert include_parts_param(MultiDict({name: "true"})) is None
    with pytest.raises(APIQueryParamsError):  # every value given is checked
        include_parts_param(MultiDict({"include_parts": "true", "include-parts": "banana"}))


@pytest.mark.parametrize("corpus,include_xpac,filter_string", [
    (None, False, ""), ("core", False, ""), ("core", False, "type:dataset"), (None, False, "is_xpac:false"),
])
def test_include_parts_lifts_the_rule(corpus, include_xpac, filter_string):
    params = request_filter_params(filter_string)
    assert hides_pieces(corpus, include_xpac, params)          # absent: the rule holds
    assert hides_pieces(corpus, include_xpac, params, False)   # false: the rule holds
    assert not hides_pieces(corpus, include_xpac, params, True)


@pytest.mark.parametrize("name", SPELLINGS)
def test_oqo_include_parts_lifts_only_the_rule(name):
    assert _oqo_qs(args=f"?{name}=true") == [CORE]   # the corpus stays core
    assert _oqo_qs(args=f"?{name}=TRUE") == [CORE]
    assert _oqo_qs(args=f"?{name}=false") == [CORE, VISIBLE]
    assert _oqo_qs(corpus="expansion", args=f"?{name}=true") == [{"term": {"is_xpac": "true"}}]
    with pytest.raises(APIQueryParamsError, match=f"^{name} takes true or false"):
        _oqo_qs(args=f"?{name}=banana")


def test_oqo_include_parts_lifts_it_on_a_walk_back_from_another_entity():
    from dataclasses import replace
    institutions = OQO.from_dict({"get_rows": "institutions", "filter_rows": []})
    for name in SPELLINGS:
        with Flask(__name__).test_request_context(f"/?{name}=true"):
            assert not _hides_pieces(replace(institutions, get_rows="works"), "walden", works_filters=False)


@pytest.mark.parametrize("args,hides", [
    ("", True), ("?include_parts=true", False), ("?include-parts=true", False),
    ("?include_parts=false", True), ("?corpus=all", False),
])
def test_autocomplete_honors_include_parts(args, hides):
    with Flask(__name__).test_request_context("/autocomplete/works" + args):
        assert hides_pieces_in_autocomplete(flask_request) is hides
        assert not hides_pieces_in_autocomplete(flask_request, [{"lineage": "W1"}])


@pytest.mark.parametrize("name", SPELLINGS)
def test_autocomplete_refuses_a_bad_value(name):
    with Flask(__name__).test_request_context(f"/autocomplete/works?{name}=banana"):
        with pytest.raises(APIQueryParamsError, match=f"^{name} takes true or false"):
            hides_pieces_in_autocomplete(flask_request)


@pytest.mark.parametrize("name", SPELLINGS)
def test_autocomplete_accepts_every_spelling(name):
    for path in (f"/autocomplete/works?q=kelp&{name}=true", f"/autocomplete?q=kelp&{name}=true"):
        with Flask(__name__).test_request_context(path):
            validate_entity_autocomplete_params(flask_request)
            validate_full_autocomplete_params(flask_request)


@pytest.mark.parametrize("name", NOT_A_PARAMETER)
def test_autocomplete_refuses_include_components(name):
    with Flask(__name__).test_request_context(f"/autocomplete/works?q=kelp&{name}=true"):
        with pytest.raises(APIQueryParamsError):
            validate_entity_autocomplete_params(flask_request)
    with Flask(__name__).test_request_context(f"/autocomplete?q=kelp&{name}=true"):
        with pytest.raises(APIQueryParamsError):
            validate_full_autocomplete_params(flask_request)


def test_works_accept_every_spelling_other_entities_refuse_it_like_corpus():
    for name in SPELLINGS:
        with Flask(__name__).test_request_context(f"/works?{name}=true"):
            validate_params(flask_request, ("corpus", "rerank") + PARTS_PARAMS)
    for name in NOT_A_PARAMETER:  # not a parameter on works either (oxjob #2724)
        with Flask(__name__).test_request_context(f"/works?{name}=true"):
            with pytest.raises(APIQueryParamsError) as err:
                validate_params(flask_request, ("corpus", "rerank") + PARTS_PARAMS)
            assert "is not a valid parameter" in str(err.value)
    for param in ("include_parts=true", "corpus=all"):
        with Flask(__name__).test_request_context(f"/authors?{param}"):
            with pytest.raises(APIQueryParamsError) as err:
                validate_params(flask_request)
            assert "is not a valid parameter" in str(err.value)


@pytest.mark.parametrize("name", SPELLINGS)
def test_v2_filters_and_stats_doors_honor_include_parts(name):
    from works.views import _shows_pieces
    with Flask(__name__).test_request_context(f"/works/filters/type:dataset?{name}=true"):
        assert _shows_pieces("type:dataset")
    with Flask(__name__).test_request_context("/works/stats/?filter=type:dataset"):
        assert not _shows_pieces("type:dataset")
        assert _shows_pieces("type:dataset,parent_works.id:W1")
    with Flask(__name__).test_request_context(f"/v2/works?{name}=banana"):
        with pytest.raises(APIQueryParamsError):
            _shows_pieces(None)


# --- a lookup by identifier finds hidden pieces (oxjob #2724), as it finds pulled works -------------------------
FIGURE_DOI = "10.1371/journal.pmed.1000097.g001"  # a PLOS figure: a component of its article, hidden by default


@pytest.mark.parametrize("url_filter", [
    f"doi:{FIGURE_DOI}", f"doi:https://doi.org/{FIGURE_DOI}", f"doi:{FIGURE_DOI}|10.5555/b",
    "ids.openalex:W1|W2", "openalex:W1880712911", "pmid:12370398", "ids.pmcid:PMC1", "arxiv:2101.00001",
    "mag:2117847125", f"doi:{FIGURE_DOI},publication_year:2009",   # still bounded to the named works
])
def test_an_identifier_filter_finds_hidden_pieces(url_filter):
    params = map_filter_params(url_filter)
    assert not hides_pieces(None, False, params)
    assert not hides_pieces("core", False, params)
    assert shows_pieces(None, params)
    assert _oqo_qs(url_filter) == [CORE]  # the corpus stays
    with Flask(__name__).test_request_context("/autocomplete/works"):
        assert not hides_pieces_in_autocomplete(flask_request, params)
    from works.views import _shows_pieces
    with Flask(__name__).test_request_context("/works/stats/"):
        assert _shows_pieces(url_filter)


@pytest.mark.parametrize("url_filter", [
    f"doi:!{FIGURE_DOI}",                       # everything but one work
    "doi_starts_with:10.1371",                  # a prefix is a search, not a lookup
    "pmid:>0", "pmid:1-99", "mag:>5",           # a range
    "doi:*", "ids.openalex:W1*", "pmid:123*",   # a wildcard is not an id's shape
    "doi:null", "doi:!null", f"doi:{FIGURE_DOI}|!10.2/b",
    "publication_year:2009", "has_doi:true",
])
def test_other_identifier_filters_keep_the_hiding(url_filter):
    params = map_filter_params(url_filter)
    assert hides_pieces(None, False, params)
    assert not shows_pieces(None, params)
    assert _oqo_qs(url_filter) == [CORE, VISIBLE]


def test_include_parts_false_keeps_them_out_of_an_identifier_lookup():
    params = map_filter_params(f"doi:{FIGURE_DOI}")
    assert hides_pieces(None, False, params, False)
    assert not hides_pieces(None, False, params, True)
    for name in SPELLINGS:
        assert _oqo_qs(f"doi:{FIGURE_DOI}", args=f"?{name}=false") == [CORE, VISIBLE]
        with Flask(__name__).test_request_context(f"/autocomplete/works?{name}=false"):
            assert hides_pieces_in_autocomplete(flask_request, params)
        from works.views import _shows_pieces
        with Flask(__name__).test_request_context(f"/works/stats/?{name}=false"):
            assert not _shows_pieces(f"doi:{FIGURE_DOI}")


def test_include_parts_false_still_lets_a_parent_child_filter_ask_for_pieces():
    """A parent-child filter asks about pieces, so it brings them back whatever include_parts says (the rule
    before oxjob #2724, unchanged); only the identifier lookup defers to an explicit false."""
    assert not hides_pieces(None, False, request_filter_params("parent_works.link_type:component"), False)


def test_oqo_an_identifier_lookup_must_bound_the_result():
    either = OQO.from_dict({"get_rows": "works", "filter_rows": [{"join": "or", "filters": [
        {"column_id": "doi", "value": FIGURE_DOI}, {"column_id": "publication_year", "value": 2009}]}]})
    only_ids = OQO.from_dict({"get_rows": "works", "filter_rows": [{"join": "or", "filters": [
        {"column_id": "doi", "value": FIGURE_DOI}, {"column_id": "ids.pmid", "value": 123}]}]})
    negated = OQO.from_dict({"get_rows": "works", "filter_rows": [
        {"column_id": "doi", "value": FIGURE_DOI, "is_negated": True}]})
    with Flask(__name__).test_request_context("/"):
        assert _hides_pieces(either, "walden")
        assert not _hides_pieces(only_ids, "walden")
        assert _hides_pieces(negated, "walden")
        assert _hides_pieces(only_ids, "walden", works_filters=False)  # a walk back: not works ids
