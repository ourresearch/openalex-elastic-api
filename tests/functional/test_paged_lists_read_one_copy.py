"""Every page of a list reads the same copy of each shard, except on the works index (oxjob #3344).

The two copies of a shard refresh hourly on their own clocks, so while something writes they can disagree, and a
filter-only walk whose pages came from different copies skipped some works and repeated others (works, 12 Dec 2026).
The works index's nightly syncs now hold its refresh while they write and refresh every copy at once at the end, so its
copies agree and works lists keep Elasticsearch's choice of the less busy copy; the other indexes have no such hold and
stay pinned. Each test sends a request through the app and reads the `preference` its Elasticsearch search carries
(nothing reaches a cluster).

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

F = "/authors?filter=works_count:>10"
LATER = encode_cursor([65, "https://openalex.org/A1"])
W = "/works?filter=publication_year:2024,type:article"
W_LATER = encode_cursor([65.0, 3, "https://openalex.org/W1"])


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


def _oqo(get_rows="authors", filter_rows=({"column_id": "last_known_institutions.id", "value": "I27837315"},), **kw):
    return {"method": "POST", "json": {"oqo": {"get_rows": get_rows, "filter_rows": list(filter_rows), **kw}}}


def test_every_page_of_a_cursor_walk_has_one_key(client):
    first, later = _pin(client, F + "&cursor=*"), _pin(client, f"{F}&cursor={LATER}")
    assert first and first == later


def test_every_numbered_page_has_one_key(client):
    pages = {_pin(client, f"{F}&page={n}") for n in (1, 2, 7)}
    assert len(pages) == 1 and None not in pages


def test_a_sorted_walk_has_one_key(client):
    sort = "&sort=cited_by_count:desc"
    first, later = _pin(client, F + sort + "&cursor=*"), _pin(client, f"{F}{sort}&cursor={encode_cursor([3, 65, 'x'])}")
    assert first and first == later


def test_the_page_size_is_not_in_the_key(client):
    assert _pin(client, F + "&page=1&per_page=10") == _pin(client, F + "&page=1&per_page=200")


def test_other_lists_have_other_keys(client):
    keys = [_pin(client, u) for u in (
        F + "&cursor=*", F + "&cursor=*&sort=cited_by_count:desc", "/authors?filter=works_count:>20&cursor=*",
        "/authors?cursor=*", "/authors?filter=has_orcid:true&cursor=*")]
    assert None not in keys and len(set(keys)) == len(keys)


@pytest.mark.parametrize("path", [F, F + "&per_page=1", W, W + "&per_page=1", "/works?filter=doi:10.1/a|10.1/b&per_page=100",
                                  W + "&sample=20", W + "&sample=20&page=1"])
def test_requests_that_dont_page_a_fixed_order_keep_elasticsearchs_choice(client, path):
    assert _pin(client, path) is None


@pytest.mark.parametrize("path", [W + "&cursor=*", f"{W}&cursor={W_LATER}", W + "&page=2", W + "&page=2&per_page=200",
                                  W + "&sort=cited_by_count:desc&cursor=*", "/works?cursor=*"])
def test_works_lists_keep_elasticsearchs_choice_when_they_page(client, path):
    """The works index's copies agree since its syncs hold the refresh, so its pages may come from either copy."""
    assert _pin(client, path) is None


def test_a_search_keeps_its_own_key(client):
    """Searches were pinned on their text already (#1035); paging doesn't change that key."""
    for s in ("/works?search=climate", "/works?filter=title_and_abstract.search:climate"):
        assert _pin(client, s) == _pin(client, s + "&cursor=*") == _pin(client, s + "&page=2") == clean_preference("climate")


def test_a_collection_whose_members_come_back_in_another_order_keeps_the_key(client):
    """The key is the filter as written: the ids it is looked up as, again on every page, don't enter it."""
    members = [f"https://openalex.org/I{n}" for n in range(4306400001, 4306400006)]
    pins, queries = [], []
    for cursor, ids in (("*", members), (LATER, members[::-1])):
        with patch("core.filter.resolve_collection", return_value=("institutions", ids)):
            s = _searches(client, f"/authors?filter=last_known_institutions.id:col_abc&cursor={cursor}")[-1]
        pins.append(s._params.get("preference"))
        queries.append(s.to_dict()["query"])
    assert queries[0] != queries[1]
    assert pins[0] and pins[0] == pins[1]


def test_a_long_filter_still_sends_a_short_key(client):
    """The preference goes on the request line, which Elasticsearch caps at 4,096 bytes."""
    ids = "|".join(f"I{n}" for n in range(4306400001, 4306400101))
    assert len(_pin(client, f"/authors?filter=last_known_institutions.id:{ids}&cursor=*")) == 40


def test_a_seeded_sample_is_pinned_by_its_seed(client):
    s = "/works?filter=publication_year:%d&sample=50&seed=7&page=%d"
    assert _pin(client, s % (2024, 1)) == _pin(client, s % (2024, 2)) == _pin(client, s % (2023, 1)) is not None


def test_a_group_by_keeps_its_own_key(client):
    g = W + "&group_by=type"
    assert _pin(client, g) == _pin(client, g + "&cursor=*") is not None


def test_the_query_language_door_pins_its_pages_too(client):
    first, later = _pin(client, "/", **_oqo(cursor="*")), _pin(client, "/", **_oqo(cursor=LATER))
    assert first and first == later
    assert _pin(client, "/", **_oqo(page=1)) == _pin(client, "/", **_oqo(page=2)) is not None
    assert _pin(client, "/", **_oqo()) is None
    oqo = quote(json.dumps(_oqo()["json"]["oqo"]))
    assert _pin(client, f"/?oqo={oqo}&page=2") == _pin(client, "/", **_oqo(page=1))


def test_the_query_language_door_leaves_works_pages_unpinned(client):
    works = {"get_rows": "works", "filter_rows": [{"column_id": "publication_year", "value": "2024"}]}
    for kw in ({"cursor": "*"}, {"cursor": W_LATER}, {"page": 2}):
        assert _pin(client, "/", **_oqo(**works, **kw)) is None
