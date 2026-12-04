"""core/es_response_cache.py (oxjob #1682, #2864): admission on the second ask, shadow vs on vs switchback, what is
never stored, and the counters the on-vs-off test reads."""
import pytest
from elasticsearch_dsl import Q, Search

import settings
from core import es_response_cache as rc
from core.sort import sort_with_sample


class FakeRedis:
    """Just the commands the cache uses: GET, STRLEN, TTL, SET (ex, nx), HINCRBY, EXPIRE, and pipelines of them.
    `now` is the fake clock TTL counts against."""

    def __init__(self, broken=False):
        self.kv, self.hashes, self.expires, self.broken, self.now = {}, {}, {}, broken, 0

    def _check(self):
        if self.broken:
            raise ConnectionError("down")

    def get(self, key):
        self._check()
        return self.kv.get(key)

    def strlen(self, key):
        self._check()
        return len(self.kv.get(key, b""))

    def ttl(self, key):
        self._check()
        if key not in self.kv:
            return -2
        return self.expires[key] - self.now if key in self.expires else -1

    def set(self, key, val, ex=None, nx=False):
        self._check()
        if nx and key in self.kv:
            return None
        self.kv[key] = val
        if ex:
            self.expires[key] = self.now + ex
        return True

    def lpush(self, key, val):
        self.kv.setdefault(key, []).insert(0, val)

    def ltrim(self, key, start, end):
        self.kv[key] = self.kv.get(key, [])[start:end + 1]

    def hincrby(self, key, field, n):
        h = self.hashes.setdefault(key, {})
        h[field] = h.get(field, 0) + n

    def expire(self, key, ttl):
        pass

    def pipeline(self, transaction=True):
        return FakePipe(self)

    def stats(self):
        out = {}
        for h in self.hashes.values():
            for f, n in h.items():
                out[f] = out.get(f, 0) + n
        return out


class FakePipe:
    def __init__(self, r):
        self.r, self.ops = r, []

    def __getattr__(self, name):
        return lambda *a, **kw: self.ops.append((name, a, kw))

    def execute(self):
        return [getattr(self.r, name)(*a, **kw) for name, a, kw in self.ops]


BODY = {"took": 37, "timed_out": False, "_shards": {"total": 72, "successful": 72, "skipped": 0, "failed": 0},
        "hits": {"total": {"value": 2, "relation": "eq"}, "max_score": 1.0,
                 "hits": [{"_index": "works-v39", "_id": "W1", "_score": 1.0, "_source": {"id": "W1"}},
                          {"_index": "works-v39", "_id": "W2", "_score": 0.5, "_source": {"id": "W2"}}]}}


def search():
    return Search(index="works-v39").query(Q("match", title="kelp")).params(timeout="5s", preference="abc")


@pytest.fixture
def cache(monkeypatch):
    """-> (set mode / ES answer, the fake Redis, list of ES calls)."""
    r, calls, answer = FakeRedis(), [], {"body": BODY}

    def fake_execute(self):
        calls.append(1)
        return self._response_class(self, dict(answer["body"]))

    monkeypatch.setattr(Search, "execute", fake_execute)
    monkeypatch.setattr(rc, "_redis", lambda: r)
    monkeypatch.setattr(rc, "FLUSH_S", 0)
    monkeypatch.setattr(settings, "ES_RESPONSE_CACHE_VERIFY", 0)
    monkeypatch.setattr(rc, "_open_until", 0.0)
    rc._stats.clear()

    def configure(mode, body=BODY, broken=False):
        monkeypatch.setattr(settings, "ES_RESPONSE_CACHE", mode)
        answer["body"], r.broken = body, broken
    return configure, r, calls


def test_off_never_touches_redis(cache):
    configure, r, calls = cache
    configure("off", broken=True)
    assert rc.execute(search()).took == 37
    assert calls == [1] and r.kv == {}


def test_on_admits_on_second_ask_and_serves_the_third(cache):
    configure, r, calls = cache
    configure("on")
    rc.execute(search())                    # 1st: marker only
    assert list(r.kv.values()) == [rc.MARKER]
    rc.execute(search())                    # 2nd: body stored
    assert list(r.kv.values()) != [rc.MARKER]
    served = rc.execute(search())           # 3rd: from Redis, ES not asked
    assert len(calls) == 2
    assert [h.meta.id for h in served] == ["W1", "W2"]
    assert served.hits.total.value == 2
    assert served.took == 0                 # db_response_time_ms stays truthful
    st = r.stats()
    assert (st["lookups"], st["hits"], st["markers"], st["stored"], st["took_saved_ms"]) == (3, 1, 1, 1, 37)


def test_shadow_counts_would_be_hits_but_always_asks_es(cache):
    configure, r, calls = cache
    configure("shadow")
    for _ in range(4):
        assert rc.execute(search()).took == 37
    assert len(calls) == 4
    assert r.stats()["hits"] == 2


def test_partial_and_failed_responses_are_never_stored(cache):
    configure, r, calls = cache
    for bad in ({**BODY, "timed_out": True},
                {**BODY, "_shards": {"total": 72, "successful": 70, "skipped": 0, "failed": 2}}):
        r.kv.clear()
        configure("on", body=bad)
        for _ in range(3):
            rc.execute(search())
        assert list(r.kv.values()) == [rc.MARKER]
    assert len(calls) == 6 and r.stats()["skip_partial"] == 4


def test_unseeded_random_sample_is_never_cached(cache):
    configure, r, calls = cache
    configure("on")
    s = sort_with_sample(Search(index="works-v39"), None)
    for _ in range(3):
        rc.execute(s)
    assert len(calls) == 3 and r.kv == {}
    assert sort_with_sample(Search(index="works-v39"), "7")._params.get("request_cache") is None


def test_key_ignores_timeout_but_not_preference_page_or_index():
    def key(s):
        return rc.key_for(s, s.to_dict())
    base = search()
    assert key(base) == key(base.params(timeout="9s"))
    assert key(base) != key(base.params(preference="_shards:0"))
    assert key(base[0:25]) != key(base[25:50])
    assert key(base) != key(base.index("works-v40"))
    assert key(base) != key(base.extra(track_total_hits=True))


def test_redis_down_falls_back_to_es(cache):
    configure, r, calls = cache
    configure("on", broken=True)
    assert rc.execute(search()).took == 37
    assert calls == [1]


def test_oversized_bodies_are_marked_and_not_serialized_again(cache, monkeypatch):
    configure, r, calls = cache
    configure("on")
    monkeypatch.setattr(settings, "ES_RESPONSE_CACHE_MAX_BYTES", 10)
    for _ in range(3):
        rc.execute(search())
    assert len(calls) == 3 and r.stats()["skip_big"] == 2
    assert list(r.kv.values()) == [rc.SKIP]
    configure("shadow")
    rc.execute(search())                    # shadow reads the SKIP's length (2) as "not stored"
    assert r.stats().get("hits", 0) == 0


def test_counters_carry_es_time_and_age_per_app(cache):
    configure, r, calls = cache
    configure("on")
    rc.execute(search())                    # marker; ES took 37
    r.now = 100
    rc.execute(search())                    # stored at t=100; ES took 37
    r.now = 340
    rc.execute(search())                    # served, 240 s old
    st = r.stats()
    assert (st["took_es_ms"], st["took_saved_ms"], st["age_s"]) == (74, 37, 240)
    assert all(k.startswith(rc.STATS_PREFIX) and k.endswith(":" + rc.APP) for k in r.hashes)


def test_switchback_alternates_hours_and_days():
    hour = 3600
    t0 = 20000 * 24 * hour                  # a UTC midnight
    day1 = [rc.is_on_hour(t0 + h * hour) for h in range(24)]
    day2 = [rc.is_on_hour(t0 + (24 + h) * hour) for h in range(24)]
    assert sum(day1) == 12 and all(a != b for a, b in zip(day1, day1[1:]))
    assert all(a != b for a, b in zip(day1, day2))     # each hour of the day gets both arms


def test_switchback_serves_in_on_hours_only(cache, monkeypatch):
    configure, r, calls = cache
    configure("switchback")
    on = {"v": False}
    monkeypatch.setattr(rc, "is_on_hour", lambda t=None: on["v"])
    for _ in range(3):
        rc.execute(search())                # shadow hour: marker, store, would-be hit
    assert len(calls) == 3 and r.stats()["hits"] == 1
    on["v"] = True
    served = rc.execute(search())           # on hour: the body stored in shadow is served
    assert len(calls) == 3 and served.took == 0


def test_flush_at_exit_writes_what_the_worker_holds(cache, monkeypatch):
    configure, r, calls = cache
    configure("on")
    monkeypatch.setattr(rc, "FLUSH_S", 3600)
    rc.execute(search())
    assert r.stats() == {}                  # buffered
    rc._count({}, force=True)               # what atexit runs
    assert r.stats()["lookups"] == 1


def test_sampled_hits_ask_es_serve_its_answer_and_count_a_match(cache, monkeypatch):
    configure, r, calls = cache
    configure("on")
    rc.execute(search())
    rc.execute(search())                    # stored
    monkeypatch.setattr(settings, "ES_RESPONSE_CACHE_VERIFY", 1)
    assert rc.execute(search()).took == 37  # verified: ES's own answer is served
    changed = {**BODY, "hits": {**BODY["hits"], "hits": BODY["hits"]["hits"][::-1]}}
    configure("on", body=changed)
    served = rc.execute(search())           # ES now orders them differently than the stored answer
    assert [h.meta.id for h in served] == ["W2", "W1"]
    st = r.stats()
    assert (len(calls), st["verify_same"], st["verify_diff"], st.get("hits", 0)) == (4, 1, 1, 0)
    assert st["verify_diff_ids"] == st["verify_diff_source"] == st["verify_diff_scores"] == 1
    assert "verify_diff_total" not in st
    assert len(r.kv[rc.DIFFS_KEY]) == 1 and "kelp" not in r.kv[rc.DIFFS_KEY][0]   # no query text kept


def test_a_redis_failure_opens_the_breaker_and_later_searches_skip_redis(cache):
    configure, r, calls = cache
    configure("on", broken=True)
    rc.execute(search())                    # Redis fails: ES answers, breaker opens
    r.broken = False
    rc.execute(search())                    # breaker open: straight to ES, Redis untouched
    assert len(calls) == 2 and r.kv == {}
    rc._open_until = 0.0                    # breaker closes
    rc.execute(search())
    st = r.stats()
    assert (st["searches"], st["errors"], st["bypassed"], st["markers"], st["took_es_ms"]) == (3, 1, 1, 1, 111)


def test_a_corrupt_entry_is_replaced_by_es_answer(cache):
    configure, r, calls = cache
    configure("on")
    rc.execute(search())
    key = next(iter(r.kv))
    r.kv[key] = b"not zlib"
    assert rc.execute(search()).took == 37  # ES answers
    assert rc.execute(search()).took == 0   # the stored replacement is served
    assert r.stats()["errors"] == 1


def test_cache_errors_after_es_never_fail_the_request(cache, monkeypatch):
    configure, r, calls = cache
    configure("on")
    rc.execute(search())
    monkeypatch.setattr(rc, "_store", lambda *a: 1 / 0)
    assert rc.execute(search()).took == 37
    assert r.stats().get("errors", 0) == 0 and rc._breaker_open()   # counted in-process, flushed later
