"""Two HTTP 500s found by the error watch (oxjob #2348, Sentry, 16 Dec 2026).

OPENALEX-ELASTIC-API-5P (~210 a day): /query/oxurl for an exact search of several words, with the core echo on
(OQL_CANONICAL_STYLE=core in production), raised the core renderer's on-purpose refusal (#3110) uncaught.
OPENALEX-ELASTIC-API-S (~30 a day): a search word "true" or "false" became a Python bool, and the echo crashed on it.
"""
import urllib.parse

from flask import Flask

from query_translation import oql_lang
from query_translation.oqo_canonicalizer import canonicalize_oqo, canonicalize_value
from query_translation.oql_parser import parse_oql_to_oqo
from query_translation.x_query import build_x_query


def test_exact_search_of_several_words_says_it_has_no_oql_instead_of_a_500(client, monkeypatch):
    monkeypatch.setattr(oql_lang, "CANONICAL_STYLE", "core")
    q = "works?search.title_abstract_keywords.exact=climate+change"
    r = client.get("/query/oxurl/" + urllib.parse.quote(q, safe=""))
    assert r.status_code == 200
    j = r.get_json()
    assert j["oql"] is None and j["oxurl"]
    assert "oql_not_representable" in [w["type"] for w in j["validation"]["warnings"]]


def test_a_search_word_true_or_false_stays_a_word():
    assert canonicalize_value("false", "title_and_abstract.search") == "false"
    assert canonicalize_value("True", "title_and_abstract.search.exact") == "True"
    assert canonicalize_value("false", "is_oa") is False


def test_the_echo_of_a_search_for_false_names_the_word(monkeypatch):
    monkeypatch.setattr(oql_lang, "CANONICAL_STYLE", "core")
    oqo = canonicalize_oqo(parse_oql_to_oqo('get works about ("static" AND "analysis" AND "false" AND "alarm")'))
    with Flask(__name__).test_request_context("/"):
        assert '"false"' in build_x_query(oqo)["oql"]
