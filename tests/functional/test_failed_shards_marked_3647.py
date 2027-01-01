"""A list whose search lost a shard says so in meta (oxjob #3647, ZD 31461).

When one of an index's shards fails a query, Elasticsearch still answers 200, with fewer hits and a lower
hits.total, and `_shards.failed` above 0. The API passed that on as an ordinary answer: a short meta.count and short
results, with nothing marking them, and a cursor walk could end on the short page. Such a response now carries
meta.timed_out = true, the mark the 5 s soft timeout already sets (oxjob #521/#2500): the help page says that flag
means the count, results and groups are incomplete, which is true of both. A response with no failed shard is
unchanged. Each test sends a request through the app with Elasticsearch's answer faked (nothing reaches a cluster).

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_failed_shards_marked_3647.py -q
"""
from unittest.mock import patch

from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response

from core.cursor import response_partial, shards_failed

# the ticket's own shape: an exact title-and-abstract search, select=id, newest first
TICKET = '/works?search.title_and_abstract.exact="naive bayes"&select=id&sort=publication_date:desc&per_page=2'
WALK = "/works?filter=publication_year:2024&per_page=2&cursor=*"
GROUPS = "/works?filter=publication_year:2024&group_by=type"

LOST_ONE = {"total": 72, "successful": 71, "skipped": 0, "failed": 1,
            "failures": [{"shard": 17, "index": "works-v44", "reason": {"type": "node_disconnected_exception"}}]}
ALL_OK = {"total": 72, "successful": 72, "skipped": 0, "failed": 0}


def _hit(n):
    wid = f"https://openalex.org/W{n}"
    return {"_index": "works-v44", "_id": f"W{n}", "_score": None,
            "_source": {"id": wid, "display_name": f"Work {n}", "publication_date": "2026-01-01"},
            "sort": [1767225600000, n, wid]}


def _get(client, path, shards, hits=2, timed_out=False):
    def execute(s, *a, **k):
        return Response(s, {"took": 3, "timed_out": timed_out, "_shards": shards,
                            "hits": {"total": {"value": hits, "relation": "eq"}, "max_score": None,
                                     "hits": [_hit(n) for n in range(1, hits + 1)]},
                            "aggregations": {"groupby_type": {"buckets": [{"key": "article", "doc_count": hits}]}}})

    with patch.object(Search, "execute", execute):
        answer = client.get(path)
    assert answer.status_code == 200, (path, answer.get_data()[:300])
    return answer.get_json()


def test_the_tickets_search_says_a_shard_was_lost(client):
    meta = _get(client, TICKET, LOST_ONE)["meta"]
    assert meta["timed_out"] is True
    assert meta["count"] == 2  # still what Elasticsearch counted: the mark says it is short, not by how much


def test_the_tickets_search_with_every_shard_has_no_mark(client):
    out = _get(client, TICKET, ALL_OK)
    assert "timed_out" not in out["meta"]  # additive: complete answers are as before
    assert [r["id"] for r in out["results"]] == ["https://openalex.org/W1", "https://openalex.org/W2"]


def test_a_group_by_that_lost_a_shard_says_so(client):
    # no hits: the group-by's look-up of every possible value (another search, same fake) then finds none
    assert _get(client, GROUPS, LOST_ONE, hits=0)["meta"]["timed_out"] is True
    assert "timed_out" not in _get(client, GROUPS, ALL_OK, hits=0)["meta"]


def test_a_cursor_walk_does_not_end_on_a_page_a_lost_shard_cut_short(client):
    # The page asks for one hit more than per_page (oxjob #1029). Two hits back and nothing lost: the walk is done.
    assert _get(client, WALK, ALL_OK)["meta"]["next_cursor"] is None
    # Two back but a shard lost: what follows can't be known, so the page hands out its cursor, as a timed-out one does.
    meta = _get(client, WALK, LOST_ONE)["meta"]
    assert meta["timed_out"] is True and meta["next_cursor"]


def test_a_cursor_walk_does_not_end_on_a_short_page_a_lost_shard_or_the_timeout_left(client):
    # One hit back at per_page 2. A complete answer: that was the last page. A partial one (a shard lost, or the 5 s
    # soft timeout): the hits held back may sort after this one, so the page still gives a next_cursor, as the help
    # page and ZD 31461's reply say. get_cursor used to end the walk on any page under per_page before it looked.
    assert _get(client, WALK, ALL_OK, hits=1)["meta"]["next_cursor"] is None
    for shards, timed_out in ((LOST_ONE, False), (ALL_OK, True)):
        meta = _get(client, WALK, shards, hits=1, timed_out=timed_out)["meta"]
        assert meta["timed_out"] is True and meta["next_cursor"]
    # an empty partial page has no last hit to go on from: no cursor, still marked
    meta = _get(client, WALK, LOST_ONE, hits=0)["meta"]
    assert meta["timed_out"] is True and meta["next_cursor"] is None


def test_the_timeout_mark_is_unchanged(client):
    assert _get(client, TICKET, ALL_OK, timed_out=True)["meta"]["timed_out"] is True


def test_the_shard_test_reads_every_form_a_response_takes():
    body = {"timed_out": False, "_shards": LOST_ONE, "hits": {"hits": []}}
    assert shards_failed(body) and shards_failed(Response(Search(), body))
    assert shards_failed({"_shards": {"total": 3, "successful": 2, "failed": 0}})  # a shard missing from the count
    assert not shards_failed({"_shards": ALL_OK})
    assert not shards_failed({"timed_out": False})  # no _shards (a merged or test body): nothing known to be lost
    assert not shards_failed(None)
    assert response_partial({"timed_out": True}) and not response_partial({"timed_out": False, "_shards": ALL_OK})
