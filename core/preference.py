import hashlib
import json

from settings import WORKS_INDEX


def _hash_preference(value):
    """Hash a preference value to a short, fixed-length key.

    Elasticsearch's `preference` only needs to be *stable per distinct
    query* — it pins a query to a consistent set of shards so identical
    searches get stable scoring/ordering and warm shard-query-cache hits.
    Its literal content is never inspected.

    elasticsearch-py sends `preference` as a URL query-string parameter on
    the `_search` request. When we used the raw user search string, a long
    query (~4 KB) pushed the app->ES HTTP request line past ES
    `http.max_initial_line_length` (4096 B) -> `too_long_http_line_exception`
    -> 500. Hashing keeps identical queries on identical shards while making
    the param a fixed length regardless of query size. A hex digest never
    starts with `_`, so ES reserved-prefix handling is no longer needed.
    """
    return hashlib.sha1(value.encode("utf-8")).hexdigest()


def clean_preference(preference):
    """Return a stable, fixed-length shard-routing key for `preference`.

    Falsy input is returned unchanged so callers do not set a `preference`
    param when there is no search.
    """
    if not preference:
        return preference
    return _hash_preference(preference)


def combine_preferences(search_strings):
    """Combine multiple search strings into a single preference key.

    Sorts strings for determinism, joins with '|', and hashes.
    """
    combined = "|".join(sorted(search_strings))
    return clean_preference(combined)


# The search filters whose value pins shard routing, so scores and tie-breaks repeat.
# Without it each page request may land on a different copy of a shard, whose BM25 statistics
# differ slightly, so works with near-equal scores swap places between pages: paging a
# title_and_abstract.search by relevance returned 316 rows with only 315 distinct works, one
# repeated and one never shown (ZD 4463, oxjob #1035, 15 Nov 2026). Every lexical search filter
# pins it now; semantic.search ranks by vector, not BM25, so it stays out.
PREFERENCE_SEARCH_FILTERS = (
    "abstract.search",
    "abstract.search.exact",
    "default.search",
    "default.search.exact",
    "display_name.search",
    "display_name.search.exact",
    "fulltext.search",
    "fulltext.search.exact",
    "keyword.search",
    "raw_affiliation_strings.search",
    "raw_affiliation_strings.search.exact",  # its honest name (oxjob #400)
    "raw_author_name.search",
    "text.search",
    "title.search",
    "title.search.exact",
    "title_abstract_keywords.search",
    "title_abstract_keywords.search.exact",
    "title_and_abstract.search",
    "title_and_abstract.search.exact",
)


def set_preference_for_filter_search(filter_params, s):
    preference = None
    for filter_param in filter_params:
        for key in filter_param:
            if key in PREFERENCE_SEARCH_FILTERS:
                preference = filter_param[key]
    if preference:
        s = s.params(preference=clean_preference(preference))
    return s


def paged_list_key(cursor, page, query):
    """The shard-routing key of a request that pages, or None (`cursor`, `page`: as asked, None when not given).

    `query` is the list as the request wrote it (its filter and sort, or its OQO), never the cursor or page and never
    the Elasticsearch query it becomes: a collection or a joined filter is looked up again on every page, and its ids
    coming back in another order would change the key mid-walk."""
    return json.dumps(query, sort_keys=True, default=str) if cursor or page else None


def pin_paged_list(s, params):
    """Send every page of one list to the same copy of each shard (oxjob #3344).

    The works index has two copies of each shard, each refreshing hourly on its own clock, and the nightly
    metrics sync changes `cited_by_percentile_year`, the first key of the default order. Until both copies have
    refreshed, one work can hold two percentiles, so pages served by different copies put it in two places:
    cursor walks of a 2,731-work filter returned 2,729 works, others twice (12 Dec 2026, 8 of 18 walks short).
    Searches were pinned already (PREFERENCE_SEARCH_FILTERS); this covers the rest, on every entity.

    Only requests that page (a cursor, or `page` in the request) are pinned. A preference switches off
    Elasticsearch's choice of the less busy copy (on a test cluster, one choice a shard took p95 from 116 to 213 ms,
    #2855 EXPLORE 25), and paged filter lists are 14% of list time where unpaged ones (count probes, ID lookups)
    are 38% (10 Dec 2026). So a first page asked for without `page=` may still come from the other copy than the
    page=2 after it. A walk that is open while its own copy refreshes can still skip a work.

    Works lists are no longer pinned (15 Dec 2026). The nightly syncs now hold the works index's refresh while they
    write and refresh every copy at once when they finish (walden sync_works, sync_work_metrics; delete_works also ends
    with a refresh), so the two copies of a shard serve the same data: on the first night of it, 0 works differed
    between copies in every 10-min check except the one that caught a closing refresh (~30 s) under way. The pin had
    cost paged works lists Elasticsearch's choice of the less busy copy: p95 about 1.8 times, pinned against free
    (14 Dec). Other indexes have no such hold, so they stay pinned.
    """
    key = params.get("paged_list_key")
    if not key or params.get("group_by") or params.get("sample") or s._params.get("preference"):
        return s
    if WORKS_INDEX in (s._index or ()):
        return s
    return s.params(preference=clean_preference(key))
