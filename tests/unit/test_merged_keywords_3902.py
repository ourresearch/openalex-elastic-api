"""oxjob #3902: a retired keyword id (feeding-behaviour, merged into feeding-behavior) keeps working, on the single
record and in the `keywords.id` filter. No ES."""
import json
from pathlib import Path
from unittest import mock

import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Hit

import core.merged_keywords as merged_keywords
from awards.fields import fields_dict as awards_fields_dict
from core.filter import filter_records
from core.merged_keywords import surviving_keyword
from tests.unit.test_merged_ids import app_client  # noqa: F401 (fixture)
from works.fields import fields_dict as works_fields_dict

KW = "https://openalex.org/keywords/"
OLD, NEW = KW + "feeding-behaviour", KW + "feeding-behavior"
FORMS = ["feeding-behaviour", "keywords/feeding-behaviour", OLD, "Feeding-Behaviour"]


@pytest.fixture(autouse=True)
def small_map(monkeypatch):
    monkeypatch.setattr(merged_keywords, "MERGED_KEYWORDS", {"feeding-behaviour": "feeding-behavior"})


def _filters(value, fields=works_fields_dict):
    """The filter clauses of `filter=keywords.id:<value>`."""
    return filter_records(fields, [{"keywords.id": value}], Search()).to_dict()["query"]["bool"]


def test_surviving_keyword():
    for form in FORMS[:3]:
        assert surviving_keyword(form) == "feeding-behavior"
    assert surviving_keyword("feeding-behavior") is None
    assert surviving_keyword("null") is None


@pytest.mark.parametrize("fields", [works_fields_dict, awards_fields_dict])
@pytest.mark.parametrize("form", FORMS)
def test_retired_id_matches_both(fields, form):
    both = {"terms": {"keywords.id": [OLD, NEW]}}
    assert _filters(form, fields) == {"filter": [both]}
    assert _filters("!" + form, fields) == {"filter": [{"bool": {"must_not": [both]}}]}


def test_or_list_adds_the_survivor_once():
    assert _filters("feeding-behaviour|ecology") == {
        "filter": [{"terms": {"keywords.id": [OLD, KW + "ecology", NEW]}}]}
    assert _filters("keywords/feeding-behaviour|feeding-behavior") == {
        "filter": [{"terms": {"keywords.id": [OLD, NEW]}}]}


def test_negated_or_list_excludes_both():
    body = json.dumps(_filters("!feeding-behaviour|ecology"))
    assert json.dumps({"terms": {"keywords.id": [OLD, NEW]}}) in body
    assert json.dumps({"term": {"keywords.id": KW + "ecology"}}) in body
    assert body.count("must_not") == 2


@pytest.mark.parametrize("slug", ["ecology", "feeding-behavior"])
def test_ordinary_or_surviving_id_is_unchanged(slug):
    term = {"term": {"keywords.id": KW + slug}}
    assert _filters(slug) == {"filter": [term]}
    assert _filters("!" + slug) == {"filter": [{"bool": {"must_not": [term]}}]}
    assert _filters(f"{slug}|biology") == {"filter": [{"terms": {"keywords.id": [KW + slug, KW + "biology"]}}]}


@pytest.mark.parametrize("path,location", [
    ("/keywords/feeding-behaviour", "/keywords/feeding-behavior"),
    ("/keywords/Feeding-Behaviour?select=id", "/keywords/feeding-behavior?select=id"),
    ("/entities/keywords/feeding-behaviour?select=id,display_name",
     "/keywords/feeding-behavior?select=id,display_name"),
])
def test_get_on_retired_id_redirects_301(app_client, path, location):  # noqa: F811
    with mock.patch("elasticsearch_dsl.Search.execute", return_value=[]):
        r = app_client.get(path)
    assert r.status_code == 301
    assert r.headers["Location"].replace("%2C", ",").endswith(location)


def test_get_on_unknown_id_is_404(app_client):  # noqa: F811
    with mock.patch("elasticsearch_dsl.Search.execute", return_value=[]):
        assert app_client.get("/keywords/no-such-keyword").status_code == 404
        assert app_client.get("/keywords/feeding-behavior").status_code == 404  # no loop on a missing survivor


def test_get_on_a_retired_id_that_still_has_a_record_serves_it(app_client):  # noqa: F811
    hit = Hit({"_id": OLD, "_score": 1.0, "_source": {"id": OLD, "display_name": "Feeding behaviour"}})
    with mock.patch("elasticsearch_dsl.Search.execute", return_value=[hit]):
        r = app_client.get("/keywords/feeding-behaviour")
    assert r.status_code == 200 and r.json["id"] == OLD


def test_query_echo_names_a_retired_id_by_its_survivor(monkeypatch):
    from query_translation.x_query import safe_get_display_name

    monkeypatch.setattr("core.group_by.display_names.get_display_names_keywords_licenses_topics",
                        lambda ids: {i: "Feeding behavior" for i in ids if i == NEW})
    assert safe_get_display_name("keywords/feeding-behaviour") == "Feeding behavior"


def test_the_real_file_has_no_chain_and_only_lower_case_slugs():
    merges = json.loads(Path(merged_keywords.__file__).with_name("merged_keywords.json").read_text(encoding="utf-8"))
    assert merges
    assert not set(merges.values()) & set(merges)
    assert all(s == s.lower() and "/" not in s for pair in merges.items() for s in pair)
