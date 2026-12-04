"""Serve repeated Elasticsearch searches from Redis (oxjob #1682, lever 14; shipped and measured in #2864).

Two identical ES requests (same cluster, index and body) return the same answer until the index next
refreshes (hourly), so a repeat within a few minutes can come from Redis instead of 72 shards. The key is
the ES request itself, not the URL: api_key, mailto, parameter order and spelling all collapse to one
entry; a collection filter is already its member IDs in the body, so the key changes when the members do.
Everything above the ES call (credit checks, pricing, meta.cost_usd, serialization) still runs on every
request; a hit only skips the ES round trip.

Freshness: an entry lives at most ES_RESPONSE_CACHE_SECONDS (10 min) from the moment ES answered. The works
index refreshes hourly, so outside write windows a hit is exactly what ES would say. An alias swap (works ->
works-v44) is NOT in the key (the API searches the alias), so the old index's answers can be served for up to
10 minutes after a swap. To drop every entry at once: UNLINK the esrc:v1:* keys (oxjob #2864 PLAN); an answer
a request already in flight stores just after that still lives its 10 minutes.

Mode, env ES_RESPONSE_CACHE (set it on BOTH Heroku apps; searches go to openalex-search-api):
  off         default: untouched.
  shadow      look up and fill, but always ask ES: counts what `on` would have served.
  on          serve hits.
  switchback  `on` and `shadow` in alternating UTC hours, flipped each day, so every hour of the day gets
              both arms: the on-vs-shadow test of ES load at matched traffic (oxjob #2864).
Store: ES_RESPONSE_CACHE_URL, required (no URL = off), its own client with short timeouts. It needs its own
Redis: the replay (oxjob #1682) puts its traffic at ~80-150 GB/day compressed, far over Redis Cloud's 400
GB/month on the shared 2.5 GB plan; Heroku Key-Value Store has no network cap (premium-5: 1 GB, 1,000
connections; we need ~540 = 135 dynos x 4 workers). Set its maxmemory policy to volatile-lru: every cached
answer and marker has a TTL and may be evicted, the counters have none and are kept.

Admission: a response is stored only the second time its key is asked for within the TTL (the first ask
leaves a 1-byte marker), so one-off pages cost Redis little. Never stored: timed-out or partial responses
(the 5 s soft timeout returns partial hits), shard failures, searches that opt out with request_cache=False
(unseeded random samples, core/sort.py), answers over the size caps (a 2-byte SKIP marks them so they aren't
serialized again until it expires). A served hit reports took = 0 (meta.db_response_time_ms).

Failure: Redis can never fail a request. Any error in cache code (Redis down, slow, out of connections, a
body that won't decode) sends the search to ES and opens this worker's breaker: it skips the cache, and
writes no counters, for BREAKER_S to 2 x BREAKER_S, so a sick Redis costs one 250 ms timeout per worker, not
one per request.

Counters, hash esrc:stats:YYYYmmddHH:<heroku app> (HGETALL), by the UTC hour each search finished in,
buffered per worker and flushed every FLUSH_S and at worker exit (lost if Redis is down then):
  searches       every search the cache saw (the denominator), including bypassed and errors
  took_es_ms     ES took of every one of them that went to ES
  lookups, markers, stored, stored_bytes, skip_partial, skip_big, bypassed (breaker open), errors
  hits           answers served (shadow: answers `on` would have served); took_saved_ms their ES took;
                 age_s their summed age
  verify_*       in `on`, ES_RESPONSE_CACHE_VERIFY (0.5%) of hits also ask ES and serve ES's answer:
                 verify_same / verify_diff, verify_age_s, verify_diff_<part> for the parts that differed
                 (total, ids, source, sort, scores, aggs); the last 500 differences, without the query, in
                 the list esrc:diffs.
Share of ES time served: shadow took_saved / took_es; on took_saved / (took_es + took_saved).
"""
import atexit
import datetime
import hashlib
import json
import os
import random
import threading
import time
import zlib
from collections import Counter

import settings

PREFIX = "esrc:v1:"
STATS_PREFIX = "esrc:stats:"
DIFFS_KEY = "esrc:diffs"
FLUSH_S = 10
BREAKER_S = 15
MARKER = b"1"   # asked once: store the answer on the next ask
SKIP = b"--"    # too big to store: don't serialize it again until this expires
MAX_RAW_BYTES = 20_000_000

APP = os.environ.get("HEROKU_APP_NAME", "local")

_client = None
_stats = Counter()   # (UTC hour, counter) -> n
_stats_lock = threading.Lock()
_last_flush = time.monotonic()
_open_until = 0.0    # this worker skips the cache until then (breaker)


def _redis():
    global _client
    if _client is None:
        import redis
        url = settings.ES_RESPONSE_CACHE_URL
        kw = {"socket_timeout": 0.25, "socket_connect_timeout": 0.25}
        if url.startswith("rediss://"):
            kw["ssl_cert_reqs"] = None  # Heroku Key-Value Store's TLS certificate is self-signed
        _client = redis.Redis.from_url(url, **kw)
    return _client


def _trip():
    global _open_until
    _open_until = time.monotonic() + BREAKER_S * (1 + random.random())


def _breaker_open():
    return time.monotonic() < _open_until


def key_for(s, body):
    """The executed Search (already sliced, so from/size are in `body`) -> Redis key. `preference` stays in:
    the API derives it from the query itself, so it never splits a repeat, and it can change the answer."""
    params = {k: v for k, v in s._params.items() if k not in ("timeout", "request_timeout")}
    raw = json.dumps([str(s._using), s._index, body, params], sort_keys=True, default=str)
    return PREFIX + hashlib.sha256(raw.encode()).hexdigest()[:40]


def mode_now(t=None):
    """The mode for a request at time `t`: switchback turns into `on` or `shadow` by the hour."""
    mode = settings.ES_RESPONSE_CACHE
    if mode != "switchback":
        return mode
    return "on" if is_on_hour(t) else "shadow"


def is_on_hour(t=None):
    """Switchback's `on` hours: alternate UTC hours, the other way round on alternate days (h + day parity)."""
    h = int((time.time() if t is None else t) // 3600)
    return (h + h // 24) % 2 == 0


def _count(stats, force=False):
    """Add to this worker's counters under the current UTC hour; flush to Redis at most every FLUSH_S (or now,
    with force), never while the breaker is open."""
    global _last_flush
    hour = f"{datetime.datetime.utcnow():%Y%m%d%H}"
    with _stats_lock:
        for f, n in stats.items():
            _stats[(hour, f)] += n
        if not _stats or _breaker_open() or (not force and time.monotonic() - _last_flush < FLUSH_S):
            return
        pending = dict(_stats)
        _stats.clear()
        _last_flush = time.monotonic()
    try:
        pipe = _redis().pipeline(transaction=False)
        for (h, f), n in pending.items():
            pipe.hincrby(f"{STATS_PREFIX}{h}:{APP}", f, int(n))
        pipe.execute()
    except Exception:
        _trip()  # these counts are lost; requests are unaffected


# gunicorn recycles workers every ~500 requests (--max-requests): flush what they hold as they go.
atexit.register(lambda: _count({}, force=True))


def _partial(body):
    shards = body.get("_shards") or {}
    return bool(body.get("timed_out") or shards.get("failed")
                or shards.get("successful", 0) < shards.get("total", 0))


def _dumps(x):
    return json.dumps(x, sort_keys=True, default=str)


def _hits(b):
    return (b.get("hits") or {}).get("hits") or []


# What a caller can see of an ES answer, part by part (verification compares these).
_PARTS = {
    "total": lambda b: _dumps((b.get("hits") or {}).get("total")),
    "ids": lambda b: [h.get("_id") for h in _hits(b)],
    "source": lambda b: [_dumps(h.get("_source")) for h in _hits(b)],
    "sort": lambda b: [_dumps(h.get("sort")) for h in _hits(b)],
    "scores": lambda b: [h.get("_score") for h in _hits(b)],
    "aggs": lambda b: _dumps(b.get("aggregations")),
}


def _es(s, stats):
    """Ask ES, adding its took to `stats`; an ES error still records the counts, then raises as before."""
    try:
        response = s.execute()
    except Exception:
        _count(stats)
        raise
    stats["took_es_ms"] += getattr(response, "took", 0) or 0
    return response


def _store(key, response, ttl, stats):
    body = response.to_dict()
    if _partial(body):
        stats["skip_partial"] += 1
        return
    raw = json.dumps(body, separators=(",", ":")).encode()
    blob = zlib.compress(raw, 1) if len(raw) <= MAX_RAW_BYTES else None
    if blob is None or len(blob) > settings.ES_RESPONSE_CACHE_MAX_BYTES:
        _redis().set(key, SKIP, ex=ttl)
        stats["skip_big"] += 1
        return
    _redis().set(key, blob, ex=ttl)
    stats.update(stored=1, stored_bytes=len(blob))


def _verify(s, body, age, key, stats):
    """A sampled hit: ask ES too, serve ES's answer, and count whether the stored one matched it."""
    response = _es(s, stats)
    try:
        fresh = response.to_dict()
        if not _partial(fresh):
            diff = [part for part, view in _PARTS.items() if view(fresh) != view(body)]
            stats.update({"verify_diff" if diff else "verify_same": 1, "verify_age_s": age})
            stats.update({f"verify_diff_{part}": 1 for part in diff})
            if diff:
                note = json.dumps({"at": int(time.time()), "age_s": age, "parts": diff, "key": key[-12:]})
                pipe = _redis().pipeline(transaction=False)
                pipe.lpush(DIFFS_KEY, note)
                pipe.ltrim(DIFFS_KEY, 0, 499)
                pipe.execute()
    except Exception:
        stats["errors"] += 1
        _trip()
    _count(stats)
    return response


def execute(s):
    """Run Search `s` (raising as s.execute() would), from Redis when an identical search was stored."""
    mode = mode_now()
    if mode == "off" or s._params.get("request_cache") is False:
        return s.execute()
    stats = Counter(searches=1)
    if _breaker_open():
        stats["bypassed"] = 1
        response = _es(s, stats)
        _count(stats)
        return response
    ttl = settings.ES_RESPONSE_CACHE_SECONDS
    try:
        key = key_for(s, s.to_dict())
        pipe = _redis().pipeline(transaction=False)
        # shadow only needs absent (0) / marker (1) / skip (2) / answer (>2), not the answer itself
        pipe.strlen(key) if mode == "shadow" else pipe.get(key)
        pipe.ttl(key)  # a stored answer's age = ttl - this
        pipe.set(key, MARKER, ex=ttl, nx=True)  # no-op unless absent
        found, left, _ = pipe.execute()
    except Exception:
        stats["errors"] = 1
        _trip()
        response = _es(s, stats)
        _count(stats)
        return response

    stats["lookups"] = 1
    age = max(0, ttl - left) if isinstance(left, int) and left >= 0 else 0
    if mode == "on" and found and found not in (MARKER, SKIP):
        try:
            body = json.loads(zlib.decompress(found))
        except Exception:
            stats["errors"] += 1
            found = MARKER  # ES's answer below replaces the bad entry
        else:
            if random.random() < settings.ES_RESPONSE_CACHE_VERIFY:
                return _verify(s, body, age, key, stats)
            stats.update(hits=1, took_saved_ms=body.get("took") or 0, age_s=age)
            body["took"] = 0
            _count(stats)
            return s._response_class(s, body)

    response = _es(s, stats)
    try:
        if not found:
            stats["markers"] += 1
        elif found in (MARKER, 1):  # second ask: store the answer
            _store(key, response, ttl, stats)
        elif found in (SKIP, 2):
            stats["skip_big"] += 1
        else:  # shadow, an answer is stored: `on` would have served it
            stats.update(hits=1, took_saved_ms=stats["took_es_ms"], age_s=age)
    except Exception:
        stats["errors"] += 1
        _trip()
    _count(stats)
    return response
