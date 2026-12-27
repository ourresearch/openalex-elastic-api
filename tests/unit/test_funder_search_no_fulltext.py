"""/funder-search answers which works match, never their full text (oxjob #1831)."""
import sys

import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response

SECRET = "words of the paper"


@pytest.fixture
def asked(monkeypatch):
    """The searches sent; each is answered with one work whose highlight holds its text."""
    sent = []

    def execute(search, *a, **k):
        sent.append(search.to_dict())
        return Response(search, {"took": 1, "timed_out": False, "hits": {"total": {"value": 1, "relation": "eq"}, "max_score": 1.0, "hits": [
            {"_index": "works", "_id": "W1", "_score": 1.0, "_source": {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1/x"},
             "highlight": {"fulltext": [SECRET]}, "sort": [1]}]}})

    monkeypatch.setattr(Search, "execute", execute)
    return sent


@pytest.fixture
def client(asked, monkeypatch):
    # other test files leave a stub in sys.modules["settings"]; the view imports it per request
    import core.shared_view
    monkeypatch.setitem(sys.modules, "settings", core.shared_view.settings)
    monkeypatch.setattr("settings.ES_URL_WALDEN", "http://localhost:9200")
    from app import create_app
    return create_app("tests.settings").test_client()


def test_no_highlight_asked_and_none_served(client, asked):
    r = client.get("/funder-search?search=words")
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and "snippets" not in r.text
    assert r.json["results"][0]["id"] == "https://openalex.org/W1"
    assert asked and all("highlight" not in body for body in asked)


def test_snippets_cannot_be_selected(client):
    r = client.get("/funder-search?search=words&select=id,snippets")
    assert r.status_code == 400 and SECRET not in r.text
