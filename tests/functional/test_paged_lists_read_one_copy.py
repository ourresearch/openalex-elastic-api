"""Every page of a list reads the same copy of each shard (oxjob #3344).

The two copies of a works shard disagree on `cited_by_percentile_year` for up to an hour after the nightly metrics
sync, so a filter-only walk whose pages came from different copies skipped some works and repeated others. Each test
sends a request through the app and reads the `preference` its Elasticsearch search carries (nothing reaches a cluster).

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_paged_lists_read_one_copy.py -q
"""
import json
from urllib.parse import quote
from unittest.mock import patch

import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response

from core.cursor import encode_cursor
from core.preference import clean_preference

F = "/works?filter=publication_year:2024,type:article"
LATER = encode_cursor([65.0, 3, "https://openalex.org/W1"])


def _searches(client, path, **request):
    """The searches of the index the request lists (look-ups in other indexes left out)."""
    sent = []

    def execute(s, *a, **k):
        sent.append(s)
        return Response(s, {"took": 1, "timed_out": False, "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
                            "aggregations": {"groupby_type": {"buckets": []}}})

    with patch.object(Search, "execute", execute):
        answer = client.open(path, **request)
    assert answer.status_code == 200, (path, answer.get_data()[:300])
    lists = [s for s in sent if "track_total_hits" in s.to_dict()]
    assert lists, path
    return lists


def _pin(client, path, **request):
    return _searches(client, path, **request)[-1]._params.get("preference")


def _oqo(**kw):
    return {"method": "POST", "json": {"oqo": {
        "get_rows": "works", "filter_rows": [{"column_id": "publication_year", "value": "2024"}], **kw}}}


def test_every_page_of_a_cursor_walk_has_one_key(client):
    first, later = _pin(client, F + "&cursor=*"), _pin(client, f"{F}&cursor={LATER}")
    assert first and first == later


def test_every_numbered_page_has_one_key(client):
    pages = {_pin(client, f"{F}&page={n}") for n in (1, 2, 7)}
    assert len(pages) == 1 and None not in pages


def test_a_sorted_walk_has_one_key(client):
    sort = "&sort=cited_by_count:desc"
    first, later = _pin(client, F + sort + "&cursor=*"), _pin(client, f"{F}{sort}&cursor={encode_cursor([3, 65.0, 3, 'x'])}")
    assert first and first == later


def test_the_page_size_is_not_in_the_key(client):
    assert _pin(client, F + "&page=1&per_page=10") == _pin(client, F + "&page=1&per_page=200")


def test_other_lists_have_other_keys(client):
    keys = [_pin(client, u) for u in (
        F + "&cursor=*", F + "&cursor=*&sort=cited_by_count:desc", "/works?filter=publication_year:2023&cursor=*",
        "/works?cursor=*", "/authors?filter=works_count:>10&cursor=*")]
    assert None not in keys and len(set(keys)) == len(keys)


@pytest.mark.parametrize("path", [F, F + "&per_page=1", "/works?filter=doi:10.1/a|10.1/b&per_page=100",
                                  F + "&sample=20", F + "&sample=20&page=1"])
def test_requests_that_dont_page_a_fixed_order_keep_elasticsearchs_choice(client, path):
    assert _pin(client, path) is None


def test_a_search_keeps_its_own_key(client):
    """Searches were pinned on their text already (#1035); paging doesn't change that key."""
    for s in ("/works?search=climate", "/works?filter=title_and_abstract.search:climate"):
        assert _pin(client, s) == _pin(client, s + "&cursor=*") == _pin(client, s + "&page=2") == clean_preference("climate")


def test_a_collection_whose_members_come_back_in_another_order_keeps_the_key(client):
    """The key is the filter as written: the ids it is looked up as, again on every page, don't enter it."""
    members = [f"https://openalex.org/S{n}" for n in range(4306400001, 4306400006)]
    pins, queries = [], []
    for cursor, ids in (("*", members), (LATER, members[::-1])):
        with patch("core.filter.resolve_collection", return_value=("sources", ids)):
            s = _searches(client, f"/works?filter=primary_location.source.id:col_abc&cursor={cursor}")[-1]
        pins.append(s._params.get("preference"))
        queries.append(s.to_dict()["query"])
    assert queries[0] != queries[1]
    assert pins[0] and pins[0] == pins[1]


def test_a_long_filter_still_sends_a_short_key(client):
    """The preference goes on the request line, which Elasticsearch caps at 4,096 bytes."""
    ids = "|".join(f"S{n}" for n in range(4306400001, 4306400101))
    assert len(_pin(client, f"/works?filter=primary_location.source.id:{ids}&cursor=*")) == 40


def test_a_seeded_sample_is_pinned_by_its_seed(client):
    s = "/works?filter=publication_year:%d&sample=50&seed=7&page=%d"
    assert _pin(client, s % (2024, 1)) == _pin(client, s % (2024, 2)) == _pin(client, s % (2023, 1)) is not None


def test_a_group_by_keeps_its_own_key(client):
    g = F + "&group_by=type"
    assert _pin(client, g) == _pin(client, g + "&cursor=*") is not None


def test_the_query_language_door_pins_its_pages_too(client):
    first, later = _pin(client, "/", **_oqo(cursor="*")), _pin(client, "/", **_oqo(cursor=LATER))
    assert first and first == later
    assert _pin(client, "/", **_oqo(page=1)) == _pin(client, "/", **_oqo(page=2)) is not None
    assert _pin(client, "/", **_oqo()) is None
    oqo = quote(json.dumps(_oqo()["json"]["oqo"]))
    assert _pin(client, f"/?oqo={oqo}&page=2") == _pin(client, "/", **_oqo(page=1))
