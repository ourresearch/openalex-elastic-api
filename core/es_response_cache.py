"""Serve repeated Elasticsearch searches from Redis (oxjob #1682, lever 14).

Two identical ES requests (same cluster, index and body) return the same answer until the index next
refreshes (hourly), so a repeat within a few minutes can come from Redis instead of 72 shards. The key is
the ES request itself, not the URL: api_key, mailto, parameter order and spelling all collapse to one
entry; a collection filter is already its member IDs in the body, so the key changes when the members do.
Everything above the ES call (credit checks, pricing, meta.cost_usd, serialization) still runs on every
request; a hit only skips the ES round trip.

Freshness: an entry lives at most ES_RESPONSE_CACHE_SECONDS (10 min) from the moment ES answered. The works
index refreshes hourly, so outside write windows a hit is exactly what ES would say. An alias swap (works ->
works-v44) is NOT in the key (the API searches the alias), so the old index's answers can be served for up to
10 minutes after a swap. To drop every entry at once: UNLINK the esrc:v1:* keys (oxjob #2864 PLAN has the line).

Mode, env ES_RESPONSE_CACHE (set it on BOTH Heroku apps; searches go to openalex-search-api):
  off         default: untouched.
  shadow      look up and fill, but always ask ES: counts what `on` would have served.
  on          serve hits.
  switchback  `on` and `shadow` in alternating UTC hours, flipped each day, so every hour of the day gets
              both arms: the on-vs-off test of ES load at matched traffic (oxjob #2864).
Store: ES_RESPONSE_CACHE_URL, required (no URL = off), its own client with short timeouts so a Redis stall
can't hold a request. It needs its own Redis: the replay (oxjob #1682) puts its traffic at ~80-150 GB/day
compressed, far over Redis Cloud's 400 GB/month on the shared 2.5 GB plan; Heroku Key-Value Store has no
network cap (premium-5: 1 GB, 1,000 connections; we need ~540 = 135 dynos x 4 workers). Set its
maxmemory policy to allkeys-lru (the default, noeviction, would make SETs fail when full).

Admission: a response is stored only the second time its key is asked for within the TTL (the first ask
leaves a 1-byte marker), so one-off pages cost Redis neither space nor bandwidth.
Never stored: timed-out or partial responses (the 5 s soft timeout returns partial hits), shard failures,
searches that opt out with request_cache=False (unseeded random samples, core/sort.py), oversized bodies.
A served hit reports took = 0 (meta.db_response_time_ms), so the proxy's ES-time sampling stays true.

Counters per UTC hour and app, hash esrc:stats:YYYYmmddHH:<heroku app> (HGETALL), buffered per worker,
flushed every FLUSH_S and when the worker exits: lookups, hits (shadow: would-be hits), markers, stored,
stored_bytes, took_saved_ms (ES took of the answers served, or that `on` would have served), took_es_ms (ES
took of every looked-up search that went to ES), age_s (summed age of those answers), skip_partial, skip_big,
errors. Share of ES time served: shadow took_saved / took_es; on took_saved / (took_es + took_saved).
Correctness, in `on`: a sample of hits (ES_RESPONSE_CACHE_VERIFY, default 0.5%) also asks ES, serves ES's answer
and counts verify_same / verify_diff (same total, hit ids in order and aggregations) and verify_age_s.
Redis failures never fail a request: the search just goes to ES.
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
STATS_TTL_S = 14 * 24 * 3600
FLUSH_S = 10
MARKER = b"1"

APP = os.environ.get("HEROKU_APP_NAME", "local")

_client = None
_stats = Counter()
_stats_lock = threading.Lock()
_last_flush = time.monotonic()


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


def key_for(s, body):
    """The executed Search (already sliced, so from/size are in `body`) -> Redis key."""
    params = {k: v for k, v in s._params.items() if k not in ("preference", "timeout", "request_timeout")}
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
    """Add to this worker's counters; flush them to Redis at most every FLUSH_S (or now, with force)."""
    global _last_flush
    with _stats_lock:
        _stats.update(stats)
        if not _stats or (not force and time.monotonic() - _last_flush < FLUSH_S):
            return
        pending = dict(_stats)
        _stats.clear()
        _last_flush = time.monotonic()
    try:
        key = f"{STATS_PREFIX}{datetime.datetime.utcnow():%Y%m%d%H}:{APP}"
        pipe = _redis().pipeline(transaction=False)
        for f, n in pending.items():
            pipe.hincrby(key, f, int(n))
        pipe.expire(key, STATS_TTL_S)
        pipe.execute()
    except Exception:
        pass  # these counts are lost; requests are unaffected


# gunicorn recycles workers every ~500 requests (--max-requests): flush what they hold as they go.
atexit.register(lambda: _count({}, force=True))


def _view(body):
    """What a caller sees of an ES answer: the total, the hit ids in order, the aggregations."""
    hits = body.get("hits") or {}
    return (json.dumps(hits.get("total"), sort_keys=True), [h.get("_id") for h in hits.get("hits") or []],
            json.dumps(body.get("aggregations"), sort_keys=True))


def _partial(body):
    shards = body.get("_shards") or {}
    return bool(body.get("timed_out") or shards.get("failed")
                or shards.get("successful", 0) < shards.get("total", 0))


def execute(s):
    """Run Search `s` (raising as s.execute() would), from Redis when an identical search was stored."""
    mode = mode_now()
    if mode == "off" or s._params.get("request_cache") is False:
        return s.execute()
    ttl = settings.ES_RESPONSE_CACHE_SECONDS
    try:
        key = key_for(s, s.to_dict())
        pipe = _redis().pipeline(transaction=False)
        # shadow only needs to know absent (0) / marker (1) / body (>1), not to download the body
        pipe.strlen(key) if mode == "shadow" else pipe.get(key)
        pipe.ttl(key)  # a stored body's age = ttl - this
        pipe.set(key, MARKER, ex=ttl, nx=True)  # no-op unless absent
        found, left, _ = pipe.execute()
    except Exception:
        _count({"errors": 1})
        return s.execute()

    stats = {"lookups": 1}
    age = max(0, ttl - left) if isinstance(left, int) and left >= 0 else 0
    if mode == "on" and found and found != MARKER:
        try:
            body = json.loads(zlib.decompress(found))
        except Exception:
            stats["errors"] = 1
            found = None
        else:
            if random.random() >= settings.ES_RESPONSE_CACHE_VERIFY:
                stats.update(hits=1, took_saved_ms=body.get("took") or 0, age_s=age)
                body["took"] = 0
                _count(stats)
                return s._response_class(s, body)
            # a sampled hit: ask ES too, serve ES's answer, and count whether the stored one matched it
            response = s.execute()
            fresh = response.to_dict()
            if not _partial(fresh):
                same = _view(fresh) == _view(body)
                stats.update({"verify_same" if same else "verify_diff": 1},
                             verify_age_s=age, took_es_ms=getattr(response, "took", 0) or 0)
            _count(stats)
            return response

    response = s.execute()
    stats["took_es_ms"] = getattr(response, "took", 0) or 0
    if not found:
        stats["markers"] = 1
    elif found in (MARKER, 1):  # second ask: store the body
        body = response.to_dict()
        blob = None if _partial(body) else zlib.compress(json.dumps(body, separators=(",", ":")).encode(), 1)
        if blob is None:
            stats["skip_partial"] = 1
        elif len(blob) > settings.ES_RESPONSE_CACHE_MAX_BYTES:
            stats["skip_big"] = 1
        else:
            try:
                _redis().set(key, blob, ex=ttl)
                stats.update(stored=1, stored_bytes=len(blob))
            except Exception:
                stats["errors"] = 1
    else:  # shadow, a body is stored: `on` would have served it
        stats.update(hits=1, took_saved_ms=stats["took_es_ms"], age_s=age)
    _count(stats)
    return response
