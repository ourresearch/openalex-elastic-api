"""Wildcards on non-works search columns: the URL door, OQL and the echo agree (oxjob #2606).

Sources, institutions, funders, publishers, awards, authors and locations index their search
text without stemming (lowercase or accent folding only), so a wildcard runs on the literal
text there: `sources?filter=display_name.search:universit*` found 9,076 sources live, while
its echo read `name has universit` (a different query, 0 sources) and OQL refused
`name has universit*` because the column has no `.search.exact` sibling. Now OQL takes it and
the echo keeps the `*`.

Topics, keywords, concepts and the small lists index kstem text with no exact variant, where
the stem can lose the typed prefix; OQL refused a wildcard there while the URL door ran it.
Now the URL door refuses it too, with the same reason.

    PYTHONPATH=. pytest tests/oql/test_unstemmed_entity_wildcards_2606.py -q
"""
import pytest
from elasticsearch_dsl import Search

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.search import refuse_wildcard_on_stemmed_text
from core.properties import (ENTITY_PROPERTIES, UNSTEMMED_SEARCH_ENTITIES, search_is_unstemmed,
                             stemmed_search_entity)
from core.search import SearchOpenAlex, validate_top_level_search_wildcard
from query_translation import oql_lang as L
from query_translation.oqo_canonicalizer import canonicalize_oqo
from query_translation.url_parser import parse_url_to_oqo
from query_translation.x_query import build_x_query


def _leaves(oqo):
    return [(f.column_id, f.value) for f in oqo.filter_rows]


def _same_after_round_trip(oqo):
    """The echo's OQL parses back to the same canonical OQO."""
    echo = build_x_query(oqo)["oql"]
    return canonicalize_oqo(L.parse(echo)).to_dict() == canonicalize_oqo(oqo).to_dict(), echo


# ---- which columns ---------------------------------------------------------------------

def test_unstemmed_entities_are_registered_entities():
    assert UNSTEMMED_SEARCH_ENTITIES <= set(ENTITY_PROPERTIES)


@pytest.mark.parametrize("entity, column, unstemmed", [
    ("sources", "display_name.search", True),
    ("sources", "host_organization_name.search", True),
    ("institutions", "text.search", True),
    ("authors", "display_name.search", True),
    ("locations", "title.search", True),
    ("topics", "display_name.search", False),
    ("keywords", "display_name.search", False),
    ("works", "display_name.search", False),          # works routes through .search.exact
    ("sources", "display_name.search.exact", False),   # no such column
])
def test_search_is_unstemmed(entity, column, unstemmed):
    assert search_is_unstemmed(entity, column) is unstemmed


# index names as the views pass them (an alias, or a versioned name)
@pytest.mark.parametrize("index, entity", [
    ("topics-v5", "topics"),
    ("keywords-v1", "keywords"),
    ("concepts-v9", "concepts"),
    ("sdgs-v2", "sdgs"),
    ("sources", None),
    ("institutions", None),
    ("authors-v23", None),
    ("works", None),
    ("work-relationships-v1", "relationships"),
    ("topics", "topics"),
    ("raw-affiliation-strings-v3", None),   # not a registry entity: left alone
    (None, None),
])
def test_stemmed_search_entity(index, entity):
    assert stemmed_search_entity(index) == entity


# ---- unstemmed: OQL takes the wildcard, the echo keeps it ----------------------------------

@pytest.mark.parametrize("oql, leaf", [
    ("sources where name has universit*", ("display_name.search", "universit*")),
    ('sources where name has "universit*"', ("display_name.search", "universit*")),
    ("sources where host organization name has universit*",
     ("host_organization_name.search", "universit*")),
    ("institutions where name has (universit* of)", ("display_name.search", "universit* of")),
    ('sources where name has "universit* press"', ("display_name.search", '"universit* press"')),
    ("sources where name has within 3 (universit*, press)",
     ("display_name.search", '"universit*"~3~"press"')),
    ("funders where text has foundat*", ("text.search", "foundat*")),
    ("authors where name has yajima*", ("display_name.search", "yajima*")),
    ("awards where description has neuro*", ("description.search", "neuro*")),
])
def test_oql_takes_a_wildcard_on_unstemmed_text(oql, leaf):
    oqo = L.parse(oql)
    assert _leaves(oqo) == [leaf]
    same, echo = _same_after_round_trip(oqo)
    assert same, echo
    assert "*" in echo, echo


@pytest.mark.parametrize("entity, filter_string, words", [
    ("sources", "display_name.search:universit*", "universit*"),
    ("sources", "host_organization_name.search:universit*", "universit*"),
    ("institutions", "display_name.search:universit* of", "universit* of"),
    ("authors", "display_name.search:yajima*", "yajima*"),
])
def test_url_echo_keeps_the_wildcard(entity, filter_string, words):
    oqo = parse_url_to_oqo(entity, filter_string=filter_string)
    same, echo = _same_after_round_trip(oqo)
    assert same, echo
    assert words in echo, echo


def test_echo_without_a_wildcard_is_unchanged():
    oqo = parse_url_to_oqo("sources", filter_string="display_name.search:university")
    assert "*" not in build_x_query(oqo)["oql"]


# ---- stemmed: both doors refuse ---------------------------------------------------------

@pytest.mark.parametrize("oql", [
    "topics where name has neuro*",
    'topics where name has "neuro*"',
    "keywords where name has neuro*",
    "topics where description has neuro*",
])
def test_oql_refuses_a_wildcard_on_stemmed_text(oql):
    with pytest.raises(Exception) as ei:
        L.parse(oql)
    assert "has no exact search variant" in str(ei.value)


@pytest.mark.parametrize("value", ["neuro*", "!neuro*", "neuro*|cardio", '"neuro* science"', "neur?n"])
def test_filter_door_refuses_a_wildcard_on_stemmed_text(value):
    from topics.fields import fields_dict
    with pytest.raises(APIQueryParamsError, match="has no exact search variant on topics"):
        filter_records(fields_dict, [{"display_name.search": value}], Search(index="topics-v5"))


def test_every_index_names_its_entity():
    # stemmed_search_entity reads an entity from its index's name; each entity's index
    # (settings, as the OQO executor maps them) must read back as that entity
    import settings as app_settings
    from query_translation.execution import _ENTITY_DISPATCH
    if not hasattr(app_settings, "TOPICS_INDEX"):
        pytest.skip("the tests' settings module shadows the app's")
    for entity, (_, index_attr) in _ENTITY_DISPATCH.items():
        index = getattr(app_settings, index_attr)
        expected = stemmed_search_entity(entity)
        assert stemmed_search_entity(index) == expected, (entity, index)


def test_every_search_field_knows_its_entity():
    from core.properties import ENTITY_FIELDS_MODULES
    import importlib
    for entity, module in ENTITY_FIELDS_MODULES.items():
        for field in importlib.import_module(module).fields_dict.values():
            if field.param.endswith(".search"):
                assert field.entity == entity, (entity, field.param)


@pytest.mark.parametrize("value", ["neuro*", '"neuro* science"'])
def test_oqo_door_refuses_a_wildcard_on_stemmed_text(value):
    # the raw OQO door builds the field's query without filter_records
    from query_translation.oqo import LeafFilter
    from query_translation.oqo_to_es import _translate_leaf
    from topics.fields import fields_dict
    with pytest.raises(APIQueryParamsError, match="has no exact search variant on topics"):
        _translate_leaf(LeafFilter("display_name.search", value, "has"), fields_dict)


def test_join_copy_keeps_the_entity():
    import copy
    from topics.fields import fields_dict
    field = copy.copy(fields_dict["display_name.search"])
    field.value = "neuro*"
    with pytest.raises(APIQueryParamsError):
        field.build_query()


def test_refusal_names_the_entity():
    with pytest.raises(APIQueryParamsError, match='"display_name.search" has no exact search variant on sdgs'):
        refuse_wildcard_on_stemmed_text("display_name.search", "clim*", "sdgs-v2")
    refuse_wildcard_on_stemmed_text("display_name.search", "climate", "sdgs-v2")


def test_filter_door_keeps_a_question_mark_that_is_punctuation():
    from topics.fields import fields_dict
    filter_records(fields_dict, [{"display_name.search": "what is neuroscience?"}],
                   Search(index="topics-v5"))


def test_filter_door_runs_a_wildcard_on_unstemmed_text():
    from sources.fields import fields_dict
    q = filter_records(fields_dict, [{"display_name.search": "universit*"}],
                       Search(index="sources")).to_dict()["query"]
    assert "universit*" in str(q)


def test_search_param_refuses_a_wildcard_on_stemmed_text():
    with pytest.raises(APIQueryParamsError, match="has no exact search variant on topics"):
        validate_top_level_search_wildcard("neuro*", "topics-v5", is_exact=False)
    validate_top_level_search_wildcard("universit*", "sources", is_exact=False)


# ---- authors: the engine runs the wildcard ----------------------------------------------

def test_author_name_wildcard_runs_as_typed():
    q = SearchOpenAlex(search_terms="yajima*", is_author_name_query=True).author_name_query().to_dict()
    assert q["query_string"]["query"] == "yajima*"
    assert set(q["query_string"]["fields"]) == {"display_name", "display_name.folded"}


def test_author_name_without_a_wildcard_is_unchanged():
    q = SearchOpenAlex(search_terms="yajima", is_author_name_query=True).author_name_query().to_dict()
    assert "query_string" not in str(q)
    assert "multi_match" in str(q)
