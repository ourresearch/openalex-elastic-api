"""oxjob #2500 (card C4d4933a67b): an API list search sent by POST / may get more Elasticsearch time than #521's 5 s.

A systematic-review strategy of a few hundred proximity phrases (ZD 28095) needs a little over 5 s; cut there it
counted 826, then 1,063, each flagged timed_out. Decided 14 Dec 2026: 10 s for API POST searches alone, behind a
setting (POST_LIST_SEARCH_TIMEOUT_S, default 5 = off) that is raised only once the search cluster has room.
openalex.org's OQL page also searches by POST / and keeps 5 s. Everything else keeps 5 s and app.py's 7 s client
wait, byte for byte. No ES. Run with --noconftest."""
import flask
import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response

from core import es_response_cache, shared_view
from core.shared_view import execute_search, search_timeout_s

app = flask.Flask(__name__)
PARAMS = {"page": 1, "per_page": 1, "group_by": None, "group_bys": None, "cursor": None, "sample": None, "q": None}
OQL = {"oql": "works where ..."}


@pytest.fixture
def ran(monkeypatch):
    """The params of the one Search execute_search sends."""
    sent = []

    def fake_execute(s):
        sent.append(dict(s._params))
        return Response(s, {"took": 1, "timed_out": False, "hits": {"total": {"value": 0, "relation": "eq"},
                                                                     "hits": []}})
    monkeypatch.setattr(es_response_cache, "execute", fake_execute)
    return sent


@pytest.fixture
def ten(monkeypatch):
    """The setting raised, as on the Heroku apps once the cluster has room."""
    # shared_view's own settings module: another unit test swaps sys.modules["settings"] for a stub
    monkeypatch.setattr(shared_view.settings, "POST_LIST_SEARCH_TIMEOUT_S", 10.0, raising=False)


def test_off_by_default_an_api_post_keeps_five(ran, monkeypatch):
    monkeypatch.setattr(shared_view.settings, "POST_LIST_SEARCH_TIMEOUT_S", 5.0, raising=False)
    with app.test_request_context("/", method="POST", json=OQL):
        assert search_timeout_s(PARAMS) == 5
        execute_search(Search(index="works"), PARAMS)
    assert ran == [{"timeout": "5s"}]


def test_the_shipped_default_is_five():
    import settings
    assert getattr(settings, "POST_LIST_SEARCH_TIMEOUT_S", 5) == 5


def test_raised_an_api_post_list_search_gets_ten(ran, ten):
    with app.test_request_context("/?mailto=someone@example.org", method="POST", json=OQL):
        assert search_timeout_s(PARAMS) == 10
        execute_search(Search(index="works"), PARAMS)
    assert ran == [{"timeout": "10s", "request_timeout": 11}]


@pytest.mark.parametrize("url, headers", [
    ("/?mailto=ui@openalex.org", {}),           # executeOql / executeOqo on openalex.org
    ("/?mailto=UI@openalex.org ", {}),
    ("/", {"X-Credits-Website": "1"}),            # the proxy's website mark
])
def test_raised_a_website_post_keeps_five(ran, ten, url, headers):
    with app.test_request_context(url, method="POST", json=OQL, headers=headers):
        assert search_timeout_s(PARAMS) == 5
        execute_search(Search(index="works"), PARAMS)
    assert ran == [{"timeout": "5s"}]


def test_a_caller_cannot_claim_website_with_another_header_value(ten):
    with app.test_request_context("/", method="POST", json=OQL, headers={"X-Credits-Website": "0"}):
        assert search_timeout_s(PARAMS) == 10


@pytest.mark.parametrize("method, path", [("GET", "/works"), ("GET", "/"), ("POST", "/query"), ("POST", "/works")])
def test_raised_every_other_search_keeps_five(ran, ten, method, path):
    with app.test_request_context(path, method=method):
        assert search_timeout_s(PARAMS) == 5
        execute_search(Search(index="works"), PARAMS)
    assert ran == [{"timeout": "5s"}]  # as before #2500: no request_timeout, so app.py's 7 s client wait


def test_raised_a_post_group_by_keeps_five(ran, ten):
    with app.test_request_context("/", method="POST", json=OQL):
        execute_search(Search(index="works"), dict(PARAMS, group_by="type"))
    assert ran == [{"timeout": "5s"}]


def test_raised_a_post_whose_walks_already_ran_keeps_five(ten):
    # a walk or a set in parentheses spent part of the OQL deadline first; 10 s more could run past gunicorn's 12 s
    with app.test_request_context("/", method="POST", json=OQL):
        flask.g.oql_deadline = object()
        assert search_timeout_s(PARAMS) == 5


def test_no_request_keeps_five(ten):
    assert search_timeout_s(PARAMS) == 5


@pytest.mark.parametrize("setting, expected", [(5, 5), (8, 8), (30, 10), (3, 5)])
def test_the_setting_turns_it_on_and_off_and_is_capped_at_ten(monkeypatch, setting, expected):
    monkeypatch.setattr(shared_view.settings, "POST_LIST_SEARCH_TIMEOUT_S", float(setting), raising=False)
    with app.test_request_context("/", method="POST", json=OQL):
        assert search_timeout_s(PARAMS) == expected


def test_the_cache_key_ignores_the_timeout():
    # a 10 s answer and a 5 s answer to the same search share one Redis key (partial answers are never stored)
    body = Search(index="works").to_dict()
    five = Search(index="works").params(timeout="5s")
    ten = Search(index="works").params(timeout="10s", request_timeout=11)
    assert es_response_cache.key_for(five, body) == es_response_cache.key_for(ten, body)
    assert shared_view.SEARCH_TIMEOUT_S == 5


def _proxy_headers(queued_ms, wait_ms=12_000):
    import time
    return {"X-Request-Start": str(int(time.time() * 1000) - queued_ms), "X-OpenAlex-Wait-Ms": str(wait_ms)}


@pytest.mark.parametrize("queued_ms, expected", [
    (0, 10),          # fresh: 12 s - 1.5 s leaves room for all 10
    (1_000, 9),       # 11 s left - 1.5 = 9.5 -> whole seconds
    (3_000, 7),
    (6_000, 5),       # 6 s left: never below today's 5
    (-5_000, 10),     # the router's clock ahead of ours counts as no wait
])
def test_raised_the_search_never_outlasts_the_proxy(ran, ten, queued_ms, expected):
    with app.test_request_context("/", method="POST", json=OQL, headers=_proxy_headers(queued_ms)):
        assert search_timeout_s(PARAMS) == expected
        execute_search(Search(index="works"), PARAMS)
    want = {"timeout": "5s"} if expected == 5 else {"timeout": f"{expected}s", "request_timeout": expected + 1}
    assert ran == [want]


def test_raised_a_malformed_proxy_header_is_ignored(ten):
    with app.test_request_context("/", method="POST", json=OQL,
                                  headers={"X-Request-Start": "t=123", "X-OpenAlex-Wait-Ms": "12000"}):
        assert search_timeout_s(PARAMS) == 10
