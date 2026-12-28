"""RERANK_FETCH_BY_ID (oxjob #4131): a reranked page fetches its records by ID, without a second run of the text query,
and answers as it did. No Elasticsearch needed: a fake one holds 150 works, each with its own score."""
import copy
import json
import sys

import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response

from core import rerank, shared_view
from tests.unit.test_select_source_4131 import WORK, cut

W = "https://openalex.org/W"
FOUND = [f"{W}{i}" for i in range(1, 151)]  # the text query's matches, best first
SCORE = {w: 200.123 - i for i, w in enumerate(FOUND)}
TEXT_TOOK, IDS_TOOK = 100, 2
OQL = "works where title/abstract has (bees)"
URL = "/works?filter=title.search:bees&rerank=true"


class FakeES:
    def __init__(self):
        self.sent, self.params, self.gone, self.timed_out = [], [], set(), False

    def execute(self, search):
        body = search.to_dict()
        self.sent.append(copy.deepcopy(body))
        self.params.append((search._using, search._index, dict(search._params)))
        text = "bees" in json.dumps(body["query"])
        found = [w for w in FOUND if w not in self.gone]
        asked = ids_asked(body)
        if asked is not None:
            found = [w for w in found if w in asked]
        if "search_after" in body:
            found = found[found.index(body["search_after"][-1]) + 1:]
        start, size = body.get("from", 0), body.get("size", 10)
        hits = []
        for w in found[start:start + size]:
            hit = {"_index": "works", "_id": w, "_score": SCORE[w] if text else 0.0,
                   "_source": cut(dict(copy.deepcopy(WORK), id=w, display_name=f"Bees {w}"), body["_source"])}
            if "sort" in body:
                hit["sort"] = [SCORE[w], 1, w]
            hits.append(hit)
        return Response(search, {"took": TEXT_TOOK if text else IDS_TOOK, "timed_out": self.timed_out and text,
                                 "hits": {"total": {"value": len(FOUND), "relation": "eq"}, "hits": hits}})


def ids_asked(body):
    asked = [f["terms"]["id"] for f in body["query"].get("bool", {}).get("filter", []) if "id" in f.get("terms", {})]
    return asked[0] if asked else None


@pytest.fixture
def es(monkeypatch):
    fake = FakeES()
    fake.cache = {}
    # other test files leave a stub in sys.modules["settings"]; the OQL door imports it per request
    monkeypatch.setitem(sys.modules, "settings", shared_view.settings)
    monkeypatch.setattr(Search, "execute", lambda search, *a, **kw: fake.execute(search))
    monkeypatch.setattr(rerank, "cache_get", lambda key: copy.deepcopy(fake.cache.get(key)))
    monkeypatch.setattr(rerank, "cache_set", lambda key, entry: fake.cache.update({key: copy.deepcopy(entry)}))
    monkeypatch.setattr(rerank, "record", lambda *a: None)
    # the model turns the window round: the last candidate is the best
    monkeypatch.setattr(rerank, "jev_probabilities", lambda query, cands: [i / 1000 for i in range(len(cands))])
    return fake


@pytest.fixture
def ask(client, es, monkeypatch):
    def _ask(on, url, body=None):
        """(the answer less its db time, the db time, the requests sent)"""
        monkeypatch.setattr(rerank.settings, "RERANK_FETCH_BY_ID", on, raising=False)
        es.sent.clear()
        es.params.clear()
        r = client.post(url, json=body) if body else client.get(url)
        assert r.status_code == 200, r.data[:500]
        answer = r.json
        took = answer["meta"].pop("db_response_time_ms")
        return answer, took, list(es.sent)
    return _ask


PAGES = [
    ("first", URL + "&per_page=10", None),
    ("second", URL + "&per_page=10&page=2", None),
    ("straddles", URL + "&per_page=40&page=3", None),
    ("cursor", URL + "&per_page=10&cursor=*", None),
    ("cursor-straddles", URL + "&per_page=120&cursor=*", None),
    ("select", URL + "&per_page=10&select=id,relevance_score,rerank_score", None),
    ("sorted", URL + "&per_page=10&sort=relevance_score:desc", None),
    ("oql", f"/?oql={OQL}&rerank=true&per_page=10", None),
    ("oql-post", "/", {"oql": OQL, "rerank": True, "per_page": 40, "page": 3}),
]


@pytest.mark.parametrize("select_source", [False, True])
@pytest.mark.parametrize("url,body", [p[1:] for p in PAGES], ids=[p[0] for p in PAGES])
def test_the_answer_is_the_same_and_the_text_query_runs_once(ask, es, monkeypatch, url, body, select_source):
    monkeypatch.setattr(shared_view.settings, "WORKS_SELECT_SOURCE", select_source)
    before, took_before, sent_before = ask(False, url, body)
    es.cache.clear()
    after, took, sent = ask(True, url, body)
    first, head, tail = es.params[0], es.params[1], sent[2:]
    assert after == before
    assert after["meta"]["reranked"] is True and after["meta"]["count"] == 150

    assert sent[0] == sent_before[0] and tail == sent_before[2:]
    asked = ids_asked(sent_before[1])
    assert sent[1] == {"query": {"bool": {"filter": [{"terms": {"id": asked}}]}},
                       "from": 0, "size": len(asked), "_source": sent_before[1]["_source"]}
    assert head == first  # connection, index, timeout, preference

    for work in after["results"]:
        assert work["relevance_score"] == SCORE[work["id"]]
    assert took_before == TEXT_TOOK
    assert took == TEXT_TOOK * (1 + len(tail)) + IDS_TOOK


def test_the_whole_walk_is_the_same(ask, es):
    def walk(on):
        es.cache.clear()
        cursor, seen = "*", []
        while cursor:
            answer, _, _ = ask(on, f"{URL}&per_page=30&cursor={cursor}")
            seen += [(w["id"], w["relevance_score"], w.get("rerank_score")) for w in answer["results"]]
            cursor = answer["meta"]["next_cursor"]
        return seen
    walked = walk(True)
    assert walked == walk(False)
    assert [w[0] for w in walked] == FOUND[99::-1] + FOUND[100:]


def test_a_cached_page_costs_only_the_fetch_by_id(ask):
    ask(True, URL + "&per_page=10")
    _, took, sent = ask(True, URL + "&per_page=10&page=2")
    assert took == IDS_TOOK and len(sent) == 1 and "bees" not in json.dumps(sent)


def test_an_entry_cached_before_runs_the_second_query_as_before(ask, es):
    ask(False, URL + "&per_page=10")
    (entry,) = es.cache.values()
    assert set(entry) == {"ids", "scores", "count", "after"}
    url = URL + "&per_page=10&page=2"
    assert ask(True, url) == ask(False, url)
    assert "bees" in json.dumps(es.sent)


def test_an_entry_cached_with_the_setting_on_is_read_with_it_off(ask, es):
    url = URL + "&per_page=10&page=2"
    before = ask(False, url)[0]
    es.cache.clear()
    ask(True, URL + "&per_page=10")
    (entry,) = es.cache.values()
    assert set(entry) == {"ids", "scores", "count", "after", "es_scores"}
    answer, took, sent = ask(False, url)
    assert (answer, took) == (before, TEXT_TOOK)
    assert len(sent) == 1 and "bees" in json.dumps(sent)


@pytest.mark.parametrize("on", [False, True])
def test_a_work_that_left_the_index_is_left_out(ask, es, on):
    ask(on, URL + "&per_page=10")
    es.gone = {FOUND[97]}
    answer, _, _ = ask(on, URL + "&per_page=10")
    assert [w["id"] for w in answer["results"]] == [w for w in FOUND[99:89:-1] if w != FOUND[97]]
    assert [w["relevance_score"] for w in answer["results"]] == [SCORE[w["id"]] for w in answer["results"]]


def test_an_order_from_partial_results_says_so_on_every_page(ask, es):
    es.timed_out = True
    assert ask(True, URL + "&per_page=10")[0]["meta"]["timed_out"] is True
    es.timed_out = False
    answer, _, sent = ask(True, URL + "&per_page=10&page=2")
    assert answer["meta"]["timed_out"] is True and len(sent) == 1


def test_a_walk_the_model_drops_out_of_reports_both_searches(ask, es, monkeypatch):
    cursor = ask(True, URL + "&per_page=10&cursor=*")[0]["meta"]["next_cursor"]
    es.cache.clear()
    monkeypatch.setattr(rerank, "jev_probabilities", lambda query, cands: None)
    url = f"{URL}&per_page=10&cursor={cursor}"
    before, took_before, _ = ask(False, url)
    after, took, _ = ask(True, url)
    assert after == before and after["meta"]["reranked"] is False
    assert (took_before, took) == (TEXT_TOOK, 2 * TEXT_TOOK)


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("per_page", [50, 100, 120])
def test_a_cursor_page_that_holds_every_match_ends_the_walk(ask, monkeypatch, on, per_page):
    monkeypatch.setattr(sys.modules[__name__], "FOUND", FOUND[:40])
    answer, _, _ = ask(on, f"{URL}&per_page={per_page}&cursor=*")
    assert len(answer["results"]) == 40 and answer["meta"]["next_cursor"] is None
