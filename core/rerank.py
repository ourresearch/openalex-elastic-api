"""rerank=true on works searches (oxjob #1521, DESIGN § 3-5).

Jev (TypeSafe's decision model) reorders the top RERANK_WINDOW (100) results of a
relevance-sorted works search: one request carrying the query and, per candidate,
title, venue, year and type, with one yes/no question per candidate; the 100 are
sorted by Jev's probability of yes. Everything after position 100 keeps the normal
order, so rerank never adds, removes or repeats a result and meta.count is unchanged.

- Pages: positions are computed as usual. A page inside the first 100 reads the
  reranked order; a page past 100 is the normal page; a page that straddles 100 takes
  the rest of the reranked 100 and continues with normal position 101.
- Cursor: the walk returns the same works as without rerank. The first 100 come in
  reranked order (per_page at a time), then the cursor hands over to the normal
  order at position 101.
- Jev is not deterministic, so the order is computed once and cached (Redis, 24 h);
  every page and cursor step reads the cached order.
- Safety: a hard deadline on the Jev call (RERANK_TIMEOUT_S) and a per-process
  circuit breaker. On timeout, error or an open breaker the normal order is
  returned with meta.reranked = false. The Jev call is direct (not through the Jev
  broker): the broker shares out 380 of the account's 400 req/s, and the API's
  rerank traffic sits in the 20 req/s it keeps back.
"""
import base64
import datetime
import hashlib
import json
import logging
import threading
import time

import requests
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response

import settings
from core.cursor import encode_cursor, shards_failed
from core.default_corpus import default_corpus
from core.search_variants import cursor_mark
from core.exceptions import APIQueryParamsError

CACHE_PREFIX = "rerank:v1:"
CURSOR_PREFIX = "rr."
LIGHT_SOURCE = ["id", "display_name", "publication_year", "type", "primary_location.source.display_name"]
INSTRUCTIONS = (
    "A researcher typed the search query shown in state into an academic search engine. "
    "Is candidate {i} a relevant result, i.e. a work this researcher would want to see near the top "
    "of the results because it is directly about what the query asks for? "
    "Answer yes only if the work's own subject matches the query's intent; "
    "answer no if it merely shares a few words or a broad topic with the query."
)
# Args that don't change which works match or their normal order.
NOT_IN_CACHE_KEY = {
    "page", "per_page", "per-page", "cursor", "select", "api_key", "api-key", "mailto", "rerank",
    "format", "bypass_cache", "warm",
}


def rerank_requested(request):
    value = request.args.get("rerank")
    if value is None:
        return False
    if value not in ("true", "false"):
        raise APIQueryParamsError("rerank must be true or false.")
    return value == "true"


def query_text(params):
    """The text Jev judges against: the search param(s) and any *.search filter values."""
    parts = []
    if params.get("searches"):
        parts += [s["search"] for s in params["searches"] if s.get("search_type") != "semantic"]
    elif params.get("search") and params.get("search_type") != "semantic":
        parts.append(params["search"])
    for f in params.get("filters") or []:
        for k, v in f.items():
            if (k.endswith(".search") or k.endswith(".search.exact")) and k != "semantic.search" and v:
                parts.append(str(v).lstrip("!"))
    return " ; ".join(p.strip() for p in parts if p and p.strip() and p != '""')


def oqo_query_text(filter_rows):
    """The search text of an OQO (the OQL door): every non-negated *.search leaf's value."""
    parts = []

    def walk(node):
        if hasattr(node, "to_dict"):
            node = node.to_dict()
        if isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            col = node.get("column_id")
            if isinstance(col, str):
                if (col.endswith(".search") or col.endswith(".search.exact")) and col != "semantic.search" \
                        and not node.get("is_negated") and node.get("value") not in (None, ""):
                    parts.append(str(node["value"]))
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v)

    walk(filter_rows)
    return " ; ".join(parts)


SEMANTIC_REFUSAL = "rerank=true can't be combined with search.semantic, which already ranks by meaning."


def validate(params, index_name, query=None):
    """400 for every combination rerank can't honor; never silently ignored."""
    if not index_name.lower().startswith("works"):
        raise APIQueryParamsError("rerank is only supported on /works.")
    if params.get("search_type") == "semantic":
        raise APIQueryParamsError(SEMANTIC_REFUSAL)
    if params.get("group_by") or params.get("group_bys"):
        raise APIQueryParamsError("rerank=true can't be combined with group_by: rerank orders results, and group_by returns counts.")
    if params.get("sample"):
        raise APIQueryParamsError("rerank=true can't be combined with sample, which returns results in random order.")
    if params.get("sort") and params["sort"] != {"relevance_score": "desc"}:
        raise APIQueryParamsError("rerank=true reorders results by relevance, so it can't be combined with sort (other than sort=relevance_score:desc).")
    if not (query if query is not None else query_text(params)):
        raise APIQueryParamsError("rerank=true needs a search (search=, search.title_abstract_keywords=, or a .search filter).")


logger = logging.getLogger(__name__)
STATS_PREFIX = "rerank:stats:"
STATS_TTL_S = 45 * 24 * 3600


def record(outcome, ms=None):
    """Count one rerank outcome in Redis, per UTC day (hash rerank:stats:YYYY-MM-DD):
    computed / cache_hit / timeout / http_<code> / error / breaker_open / no_key / no_results,
    plus computed_ms_sum and latency buckets ms_lt300 / ms_lt600 / ms_ge600 for Jev calls that answered.
    Read with HGETALL. Failures here never affect the request."""
    try:
        r = _cache().cache._write_client
        key = STATS_PREFIX + datetime.datetime.utcnow().strftime("%Y-%m-%d")
        pipe = r.pipeline()
        pipe.hincrby(key, outcome, 1)
        if ms is not None:
            pipe.hincrby(key, "computed_ms_sum", int(ms))
            pipe.hincrby(key, "ms_lt300" if ms < 300 else "ms_lt600" if ms < 600 else "ms_ge600", 1)
        pipe.expire(key, STATS_TTL_S)
        pipe.execute()
    except Exception:
        pass
    if outcome not in ("computed", "cache_hit", "no_results"):
        logger.warning("rerank fallback: %s", outcome)


# ---------- circuit breaker (per gunicorn worker process) ----------

class Breaker:
    def __init__(self, failures=5, window_s=30, open_s=60):
        self.failures, self.window_s, self.open_s = failures, window_s, open_s
        self._fails = []
        self._open_until = 0.0
        self._lock = threading.Lock()

    def allow(self):
        return time.monotonic() >= self._open_until

    def record(self, ok):
        now = time.monotonic()
        with self._lock:
            if ok:
                self._fails = []
                return
            self._fails = [t for t in self._fails if now - t < self.window_s] + [now]
            if len(self._fails) >= self.failures:
                self._open_until = now + self.open_s
                self._fails = []


breaker = Breaker()
_session = requests.Session()


def jev_probabilities(query, cands):
    """p(yes) per candidate, or None on any failure (timeout, HTTP error, missing answer)."""
    if not getattr(settings, "TYPESAFE_API_KEY", None):
        record("no_key")
        return None
    if not breaker.allow():
        record("breaker_open")
        return None
    state = "SEARCH QUERY: " + query + "\n\nCANDIDATES:\n\n" + "\n\n".join(
        f"[{i}] Title: {c['title']}\nVenue: {c['venue']} ({c['year']}, {c['type']})" for i, c in enumerate(cands)
    )
    body = {
        "model": getattr(settings, "JEV_MODEL", "jev-1.13.0"),
        "state": state,
        "questions": {f"n{i}": {"type": "noul", "instructions": INSTRUCTIONS.format(i=i)} for i in range(len(cands))},
    }
    t0 = time.monotonic()
    try:
        r = _session.post(
            getattr(settings, "JEV_URL", "https://api.typesafe.ai/v1/systemone"), json=body,
            headers={"Authorization": f"Bearer {settings.TYPESAFE_API_KEY}"},
            timeout=(0.25, getattr(settings, "RERANK_TIMEOUT_S", 0.6)),
        )
        if r.status_code != 200:
            breaker.record(False)
            record(f"http_{r.status_code}")
            return None
        answers = r.json().get("answers") or {}
        p = [(answers.get(f"n{i}") or {}).get("noul") for i in range(len(cands))]
        if any(x is None for x in p):
            raise ValueError("Jev answer missing")
    except requests.exceptions.Timeout:
        breaker.record(False)
        record("timeout")
        return None
    except Exception:
        breaker.record(False)
        record("error")
        return None
    breaker.record(True)
    record("computed", (time.monotonic() - t0) * 1000)
    return [float(x) for x in p]


def _window(search, start, size):
    """from/size set explicitly: the Search arrives with extra(size=per_page), and
    slicing on top of that differs between elasticsearch-dsl versions."""
    return search.extra(**{"from": start, "size": size})


# ---------- cached order ----------

def cache_key(request, index_name, extra=None):
    """extra: what else defines the query (the OQO for the OQL door, whose POST body isn't in the args).
    Its view fields (page, per_page, cursor, select) are dropped like the URL's: every page shares one order."""
    if isinstance(extra, dict):
        extra = {k: v for k, v in extra.items() if k not in ("page", "per_page", "cursor", "select")}
    args = sorted((k, v) for k, v in request.args.items(multi=True) if k not in NOT_IN_CACHE_KEY)
    # The query variants this request runs (oxjob #4131), added only when not today's: every order cached before stays found.
    variants = [cursor_mark()] if cursor_mark() else []
    if default_corpus() == "all":  # other works match (oxjob #1437)
        variants.append("default_corpus=all")
    raw = json.dumps([index_name, settings.JEV_MODEL, settings.RERANK_WINDOW, settings.CITATION_SCALING,
                      settings.SEARCH_KEYWORDS, *variants, args, extra], sort_keys=True, default=str)
    return CACHE_PREFIX + hashlib.sha1(raw.encode()).hexdigest()


def _cache():
    from extensions import cache
    return cache


def cache_get(key):
    from extensions import cache_get
    return cache_get(key)


def cache_set(key, entry):
    from extensions import cache_set
    cache_set(key, entry, settings.RERANK_CACHE_SECONDS)


def compute_order(base_search, params, key, query=None, ran=None):
    """Fetch the normal top RERANK_WINDOW (titles only), ask Jev, cache the order.
    Returns the cache entry, or None if Jev didn't answer in time. `ran`: a list to add the search's response to."""
    window = settings.RERANK_WINDOW
    resp = _window(base_search.source(LIGHT_SOURCE), 0, window).execute()
    if ran is not None:
        ran.append(resp)
    raw = resp.to_dict()["hits"]["hits"]
    cands = []
    for h in raw:
        src = h.get("_source") or {}
        venue = (((src.get("primary_location") or {}).get("source")) or {}).get("display_name") or ""
        cands.append({"id": src.get("id"), "title": src.get("display_name") or "", "venue": venue,
                      "year": src.get("publication_year"), "type": src.get("type")})
    if not cands:
        record("no_results")
    entry = {"ids": [], "scores": [], "count": resp.hits.total.value,
             "after": raw[-1].get("sort") if len(raw) == window else None}
    if cands:
        p = jev_probabilities(query if query is not None else query_text(params), cands)
        if p is None:
            return None
        order = sorted(range(len(cands)), key=lambda i: (-p[i], i))
        entry["ids"] = [cands[i]["id"] for i in order]
        entry["scores"] = [round(p[i], 4) for i in order]
        if settings.RERANK_FETCH_BY_ID:
            # For _fetch_by_id (oxjob #4131). Only ever add keys: code without the setting reads these entries too.
            entry["es_scores"] = [raw[i].get("_score") for i in order]
            if resp.to_dict().get("timed_out") or shards_failed(resp):  # a failed shard is short too (oxjob #3647)
                entry["timed_out"] = True  # the order came from partial results: every page read from it says so
    cache_set(key, entry)
    return entry


# ---------- cursor ----------

def encode_rerank_cursor(offset, key):
    """A cursor inside the reranked window: "rr." + base64 {offset, cache key}, plus the query variants the order was
    computed with, when not today's ("v", oxjob #4131): the walk goes on into that query's own order."""
    rec = {"o": offset, "k": key}
    if cursor_mark():
        rec["v"] = cursor_mark()
    return CURSOR_PREFIX + base64.urlsafe_b64encode(json.dumps(rec).encode()).decode()


def rerank_cursor_mark(cursor):
    """The variants a rerank cursor names; "" without any, or for one decode_rerank_cursor will refuse."""
    try:
        return str(json.loads(base64.urlsafe_b64decode(cursor[len(CURSOR_PREFIX):].encode())).get("v") or "")
    except (ValueError, AttributeError):
        return ""


def decode_rerank_cursor(cursor):
    if not cursor or not cursor.startswith(CURSOR_PREFIX):
        return None
    try:
        rec = json.loads(base64.urlsafe_b64decode(cursor[len(CURSOR_PREFIX):].encode()))
        if not str(rec["k"]).startswith(CACHE_PREFIX):
            raise ValueError
        return {"o": int(rec["o"]), "k": str(rec["k"])}
    except Exception:
        raise APIQueryParamsError("Cursor value is invalid.")


def is_rerank_cursor(cursor):
    return bool(cursor) and cursor.startswith(CURSOR_PREFIX)


# ---------- why a page wasn't reranked (oxjob #2003) ----------

# The proxy drops rerank while search is under heavy load (its search-health ladder at YELLOW or worse) and says so
# in this header, so the answer can say rerank was asked and skipped instead of looking as if it was never asked.
SHED_HEADER = "X-Rerank-Shed"


def _start(params):
    """Where this page starts in the result list, or None for a normal cursor (the walk is past the reranked window)."""
    cursor = params.get("cursor")
    rr = decode_rerank_cursor(cursor)
    if cursor and cursor != "*" and rr is None:
        return None
    return rr["o"] if rr else (0 if cursor == "*" else (params["page"] - 1) * params["per_page"])


def skip_reason(params):
    """meta.rerank_reason when a page asked for rerank comes back in the normal order."""
    if not getattr(settings, "RERANK_ENABLED", True):
        return "disabled"
    start = _start(params)
    return "past_window" if start is None or start >= settings.RERANK_WINDOW else "model_unavailable"


def shed_note(request):
    """{"reranked": False, "rerank_reason": "search_busy"} when the proxy shed rerank on this request, else None."""
    return {"reranked": False, "rerank_reason": "search_busy"} if request.headers.get(SHED_HEADER) else None


# ---------- what rerank costs (oxjob #2034) ----------

# The proxy puts the rerank surcharge in the up-front price (X-Cost-USD) and says how many credits of it in this
# header. It is owed only when the answer says meta.reranked true, the rule the OQL door's plain_price follows.
SURCHARGE_HEADER = "X-Credits-Rerank"
CREDITS_PER_USD = 10_000  # the proxy's creditsToUsd


def price_without_surcharge(charged_usd, surcharge, meta):
    """The request's price in credits once the answer is known: the up-front price less the rerank surcharge when the
    proxy charged one and the page wasn't reranked (past the top 100, the model didn't answer). None when the up-front
    price stands. Never more than the up-front price."""
    if not surcharge or not isinstance(meta, dict) or meta.get("reranked") is True:
        return None
    try:
        charged, extra = round(float(charged_usd) * CREDITS_PER_USD), int(surcharge)
    except (TypeError, ValueError):
        return None
    return max(0, charged - extra) if extra > 0 else None


# ---------- the reranked page ----------

def _fetch_by_id(base, ids):
    """The records of `ids` without the text query (oxjob #4131): looking a long query's words up in every segment is
    most of its cost, and an ID filter beside it doesn't avoid that. Same index, connection, _source and request
    params as `base`; its preference picks the shard copies the first search read, so they hold the same records."""
    s = Search(using=base._using, index=base._index).params(**base._params).source(**base._source)
    return _window(s.filter("terms", id=ids), 0, len(ids)).execute()


def _add_up(d, ran, entry=None):
    """With RERANK_FETCH_BY_ID, the answer `d` reports for all the searches this request ran: their summed took, and
    timed_out if any was cut short, or the one that found the order was (a fetch by ID is too quick to show it)."""
    if settings.RERANK_FETCH_BY_ID:
        bodies = [r.to_dict() for r in ran]
        timed_out = (any(b.get("timed_out") or shards_failed(b) for b in bodies)  # a failed shard: oxjob #3647
                     or bool((entry or {}).get("timed_out")))
        d.update(took=sum(b.get("took") or 0 for b in bodies), timed_out=timed_out)


def reranked_response(request, params, index_name, build_search, query=None, key_extra=None):
    """The reranked page as (response, meta_overrides), or None to run the normal
    search instead (page past the window, a normal cursor, or Jev unavailable).

    build_search(page_params) -> the normal Search for these params, without slicing.
    """
    window = settings.RERANK_WINDOW
    per_page = params["per_page"]
    cursor = params.get("cursor")
    rr = decode_rerank_cursor(cursor)
    start = _start(params)
    if start is None or start >= window:
        return None  # a normal cursor or a page past the reranked window

    first_page = dict(params, cursor=None, page=1)
    base = build_search(first_page)
    key = rr["k"] if rr else cache_key(request, index_name, key_extra)
    entry = cache_get(key)
    ran = []  # the response of each search this request runs
    if entry is not None:
        record("cache_hit")
    else:
        entry = compute_order(base, params, key, query, ran)
    if entry is None:
        if not rr:
            return None
        # Mid-walk, the cached order is gone and Jev didn't answer: continue in the
        # normal order from the same position and hand over to a normal cursor.
        resp = _window(base, start, per_page).execute()
        raw = resp.to_dict()["hits"]["hits"]
        last = raw[-1].get("sort") if len(raw) == per_page else None
        _add_up(resp.to_dict(), ran + [resp])
        return resp, {"reranked": False, "rerank_reason": "model_unavailable", "page": None,
                      "next_cursor": encode_cursor(last, cursor_mark()) if last else None}

    ids, scores = entry["ids"], entry["scores"]
    n = len(ids)
    end = start + per_page
    head = ids[start:min(end, n)]
    hits = []
    resp = None
    if head:
        # an entry cached without the first search's scores needs the query again to get them
        es_scores = entry.get("es_scores") if settings.RERANK_FETCH_BY_ID else None
        if es_scores:
            resp = _fetch_by_id(base, head)
            es_score_of = dict(zip(ids, es_scores))
        else:
            resp = _window(base.filter("terms", id=head), 0, len(head)).execute()
        ran.append(resp)
        by_id = {h["_source"]["id"]: h for h in resp.to_dict()["hits"]["hits"]}
        score_of = dict(zip(ids, scores))
        for i in head:
            h = by_id.get(i)
            if h is None:
                continue  # left the index since the order was cached
            h["_source"]["rerank_score"] = score_of[i]
            if es_scores:
                h["_score"] = es_score_of[i]
            hits.append(h)
    tail = []
    if end > n and n == window:
        tail_resp = _window(base, window, end - window).execute()
        ran.append(tail_resp)
        tail = tail_resp.to_dict()["hits"]["hits"]
        resp = resp or tail_resp
    if resp is None:
        resp = _window(base, 0, 0).execute()
        ran.append(resp)

    d = resp.to_dict()
    _add_up(d, ran, entry)
    d["hits"]["hits"] = hits + tail
    d["hits"]["total"] = {"value": entry["count"], "relation": "eq"}
    out = Response(base, d)

    meta = {"reranked": True}
    if cursor:
        meta["page"] = None
        if end < n:
            meta["next_cursor"] = encode_rerank_cursor(end, key)
        elif end == n:
            meta["next_cursor"] = encode_cursor(entry["after"], cursor_mark()) if entry["after"] else None
        else:
            last = tail[-1].get("sort") if tail and len(tail) == end - window else None
            meta["next_cursor"] = encode_cursor(last, cursor_mark()) if last else None
    return out, meta
