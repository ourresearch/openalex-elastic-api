import ast
import base64
import json
import re

from elasticsearch_dsl import AttrDict

import settings
from core.exceptions import APIPaginationError
from core.group_by.utils import get_bucket_keys, lineage_kind_prefix, parse_group_by
from core.search_variants import cursor_mark

# The query variants a cursor's page ran with (oxjob #4131), as a Python comment after the sort values:
# `[65.0, 3, 'https://openalex.org/W1']  # lean`. literal_eval skips it, so code from before it reads the cursor too.
MARK_RE = re.compile(r"\]  # ([a-z ]+)$")


def encode_cursor(cursor, mark=""):
    cursor_json = json.dumps(str(cursor) + (f"  # {mark}" if mark else "")).encode()
    return base64.b64encode(cursor_json).decode()


def read_mark(encoded_cursor):
    """The variants a plain cursor names; "" for a cursor without a mark, or one decode_cursor will refuse."""
    try:
        m = MARK_RE.search(json.loads(base64.b64decode(encoded_cursor).decode("utf8")))
    except (ValueError, TypeError):
        return ""
    return m.group(1) if m else ""


def decode_cursor(encoded_cursor, return_json=True):
    if encoded_cursor == "null" or encoded_cursor.lower() == "none":
        raise APIPaginationError("Cursor is null. Likely reached end of results.")

    # encode_cursor writes json.dumps(str(value)): a JSON string holding a Python
    # literal (the sort values' list repr, or a group-by bucket key). Read it back
    # as one. Swapping quote characters to make JSON broke on any value with an
    # apostrophe or a quote in it ("...Lonnie Athens' Theories" under
    # sort=display_name, O'Brien, a bucket key like "children's health") and on
    # True/False sort values (oxjob #687, ZD 6418 / 4515).
    try:
        text = json.loads(base64.b64decode(encoded_cursor).decode("utf8"))
        if return_json and isinstance(text, list):  # plain JSON, as the old decode also took
            return text
        if not isinstance(text, str):
            raise ValueError("not an encoded cursor")
        if not return_json:
            return "null" if text == "None" else text
        values = ast.literal_eval(text)
        if not isinstance(values, (list, tuple)):
            raise ValueError("not a list of sort values")
        return list(values)

    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        # (binascii.Error, UnicodeDecodeError and JSONDecodeError are ValueErrors)
        raise APIPaginationError("Invalid cursor value")


# A cursor page asks Elasticsearch for one hit more than it shows (oxjob #1029,
# ZD 2081 / 4314 / 4563). Without it a page that came back exactly full could not
# tell "more behind this" from "that was the last one", so the last page of a walk
# whose count is a multiple of per-page handed out a next_cursor to an empty page.
MORE_AFTER_PAGE = "_more_after_this_page"


def peek_one_more(params):
    """1 when this request is a cursor page that should look one hit past its end, else 0."""
    if params.get("cursor") and not params.get("group_by") and not params.get("sample"):
        return 1
    return 0


def drop_peeked_hit(response, per_page):
    """Remove the look-ahead hit before anything reads the hits, and remember whether it was there.

    Call right after execute(): elasticsearch_dsl builds response.hits from the raw list lazily."""
    raw = response._d_["hits"]
    more = len(raw["hits"]) > per_page
    if more:
        raw["hits"] = raw["hits"][:per_page]
    if more or not response_partial(response):
        # A page cut short by the 5 s soft timeout (oxjob #521) or a failed shard (oxjob #3647) can't say nothing
        # follows it: leave the flag unset there, so get_cursor keeps the old rule and a full page still hands out
        # its cursor.
        # AttrDict's own __setattr__ would write the flag into the hit data, so set it on the object.
        object.__setattr__(response, MORE_AFTER_PAGE, more)
    return response


def get_cursor(response, per_page):
    hits = response["hits"]["hits"]
    if not page_may_continue(len(hits), per_page, response):
        return None
    if getattr(response, MORE_AFTER_PAGE, None) is False:
        return None  # a full page, and the look-ahead found nothing after it: the walk is done
    last_record = hits[-1]
    if "sort" not in last_record:
        return None
    return last_record["sort"]


def get_next_cursor(params, response):
    if params.get("group_by"):
        elastic_cursor, mark = get_group_by_after_key(params["group_by"], response, params.get("per_page")), ""
    else:
        elastic_cursor, mark = get_cursor(response, params["per_page"]), cursor_mark()
    next_cursor = encode_cursor(elastic_cursor, mark) if elastic_cursor else None
    return next_cursor


def handle_cursor(cursor, page, s):
    if cursor and page != 1:
        raise APIPaginationError("Cannot use page parameter with cursor.")
    if cursor and cursor != "*":
        decoded_cursor = decode_cursor(cursor)
        s = s.extra(search_after=decoded_cursor)
    return s


def get_group_by_after_key(group_by, response, per_page=None):
    group_by, _ = parse_group_by(group_by)
    bucket_keys = get_bucket_keys(group_by)
    if (
        bucket_keys["default"] not in response.aggregations
        or "after_key" not in response.aggregations[bucket_keys["default"]]
    ):
        return None
    agg = response.aggregations[bucket_keys["default"]]
    # an institution walk ends at the first publisher id: every key after it is one (oxjob #3642)
    prefix = lineage_kind_prefix(group_by)
    if prefix and agg.buckets and _past_kind(agg.buckets[-1].key, prefix):
        return None
    # Elasticsearch gives a composite aggregation an after_key on its last, short page too, so every group-by
    # cursor walk ended with one call for an empty page (oxjob #1029; 16 Nov: institution.id, 196 groups on page
    # 635, then 0). The composite asks for per_page buckets: fewer means none follow, unless the 5 s soft
    # timeout (oxjob #521) or a failed shard (oxjob #3647) cut the answer short.
    if per_page and len(agg.buckets) < per_page and not response_partial(response):
        return None
    return agg.after_key["sub_key"]


def _past_kind(key, prefix):
    """A key sorting after every id of the kind: a publisher id on an institution walk. A key before
    them (an institution id from a publisher cursor issued before #3642) is not past them."""
    key = key["sub_key"] if isinstance(key, AttrDict) else key
    return key is not None and key > prefix and not key.startswith(prefix)


def response_timed_out(response):
    try:
        return bool(response["timed_out"])
    except (KeyError, TypeError):
        return False


def shards_failed(response):
    """True when one or more shards failed the search (oxjob #3647). Elasticsearch still answers 200 then, with
    fewer hits and a lower total, so the answer is short in the same way a timed-out one is. The same test as
    es_response_cache._partial. Takes a Response, an AttrDict or the raw body; no _shards means none failed."""
    body = response if isinstance(response, dict) else getattr(response, "_d_", None)
    if not isinstance(body, dict):
        return False
    shards = body.get("_shards")
    if not isinstance(shards, dict):
        return False
    return bool(shards.get("failed") or (shards.get("successful") or 0) < (shards.get("total") or 0))


def response_partial(response):
    """The answer is short: the 5 s soft timeout cut it (oxjob #521) or a shard failed (oxjob #3647)."""
    return response_timed_out(response) or shards_failed(response)


def page_may_continue(n_hits, per_page, response):
    """A page of n_hits may have more behind it: it came back full, or the soft timeout or a failed shard cut it short.
    A short page of a complete answer is the last one. A short page of a partial answer is not: the hits the failed
    shard (or the timeout) held back may sort after its last one, so it hands out a cursor from its last hit, as a full
    one does (oxjob #3647; the help page and ZD 31461's reply say a timed_out page still gives a next_cursor). An
    empty page has no last hit to go on from."""
    return n_hits >= per_page or (n_hits > 0 and response_partial(response))


def decode_group_by_cursor(cursor):
    decoded_cursor = decode_cursor(cursor, return_json=False)
    after_key = AttrDict({"sub_key": decoded_cursor})
    return after_key
