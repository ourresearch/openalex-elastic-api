"""Clinical trials stay hidden until launch (oxjob #3262).

Until settings.CLINICAL_TRIALS_PUBLIC is on, clinical trials answer only admin API keys. The check sits where each
surface resolves, not on the spelling of a path:
- every route of the clinical_trials and trial_vocabularies blueprints (the endpoints, autocomplete, the
  vocabularies), whatever path reached it;
- a root trial id (/R123): ids.views.universal_get redirects it only for such a caller;
- not-found messages, OQO entities, the OQO capability and select caches, closed-vocab values and OQL names.
Everyone else gets exactly the answer the API gave before trials existed: the same body, status and headers, so a
hidden surface can't be told from a missing one (a caller with a key may notice the users-api round trip on a hidden
path; trials are unlisted until launch, not secret). An admin's answer carries Cache-Control: private, no-store.

The new /link-types and /contributor-roles values stay out of the walden indexes until launch night (oxjob #3261
publishes them right after the flip); until then the lists leave them out too, in case they arrive early.

The check is lazy: only a request that reaches a trial surface asks whether its key is an admin's (users-api
/users/me, the key the proxy forwards as a Bearer token), once per request, cached 5 minutes a key. Ordinary traffic
never calls users-api, a worker starts at most a few lookups a second, and any failure reads as "not an admin",
which only hides trials.
"""
import hashlib
import logging
import threading
import time
from collections import deque

import requests
from flask import g, has_request_context, request

import settings
from clinical_trials.vocabularies import VALUES

logger = logging.getLogger(__name__)

TRIAL_BLUEPRINTS = ("clinical_trials", "trial_vocabularies")
TRIAL_NAMES = ("clinical-trials", "trial-phases", "trial-statuses", "intervention-types")   # in not-found messages
NOT_RECOGNIZED = {"message": "OpenAlex ID format not recognized"}   # what these paths answered before trials

# Vocabulary values only clinical trials use (SCHEMA §§ 4-5): lists leave them out until launch, and OQO accepts
# them as values only from a caller who may see trials. The roles are the trial vocabulary's.
HIDDEN_VALUES = {
    "link-types": ("results", "protocol", "registration"),
    "contributor-roles": tuple(VALUES["contributor-roles"]),
}
_HIDDEN_LIST_FILTERS = {vocab: [{"id": "!" + "|".join(values)}] for vocab, values in HIDDEN_VALUES.items()}

_TTL_SECONDS = 300
_FAILURE_TTL_SECONDS = 30        # users-api down: read as "not an admin" for 30 s, not a 2 s wait per request
_TIMEOUT_SECONDS = (1, 2)        # connect, read
_LOOKUP_BUDGET = (10, 10)        # at most 10 users-api lookups a worker per 10 s; past it an unknown key is not an admin
_down_until = 0.0                # users-api failed: no lookups from this worker until then (fails closed)
_MAX_CACHED = 10_000
_cache = {}                      # sha256(key) -> (is_admin, expires_at)
_lookups = deque()               # start times of this worker's recent lookups
_lock = threading.Lock()


def _request_key():
    auth = request.headers.get("Authorization", "")
    if auth[:7].lower() == "bearer " and auth[7:].strip():
        return auth[7:].strip()
    return request.args.get("api_key") or request.args.get("api-key") or None


def _cached(digest, now):
    with _lock:
        hit = _cache.get(digest)
        if hit and hit[1] > now:
            return hit[0]
        if now < _down_until:
            return False         # users-api failed lately: an unknown key is not an admin, and is asked again later
        limit, window = _LOOKUP_BUDGET
        while _lookups and _lookups[0] < now - window:
            _lookups.popleft()
        if len(_lookups) >= limit:
            return False         # over budget (rotating keys): not an admin, and not cached, so it is asked again later
        _lookups.append(now)
    return None


def _remember(digest, admin, ttl):
    now = time.time()
    with _lock:
        if len(_cache) >= _MAX_CACHED:
            for k in [k for k, (_, expires) in _cache.items() if expires <= now]:
                del _cache[k]
            if len(_cache) >= _MAX_CACHED:
                _cache.clear()   # shortcut: past 10K live keys in 5 min, start over rather than keep an LRU
        _cache[digest] = (admin, now + ttl)


def _is_admin(key):
    if not key or not settings.USERS_API_URL or len(key) > 256 or not key.isascii() or not key.isprintable():
        return False             # no API key looks like that: not worth a lookup
    digest = hashlib.sha256(key.encode()).hexdigest()
    known = _cached(digest, time.time())
    if known is not None:
        return known
    ttl = _TTL_SECONDS
    try:
        headers = {"Authorization": f"Bearer {key}"}
        if settings.COLLECTION_RESOLVER_KEY:   # server-to-server: skips users-api's per-IP read limit, grants nothing
            headers["X-Collection-Resolver-Key"] = settings.COLLECTION_RESOLVER_KEY
        # no shared Session: nothing (a cookie, a connection's state) carries from one caller's lookup to the next
        resp = requests.get(f"{settings.USERS_API_URL.rstrip('/')}/users/me", headers=headers,
                            timeout=_TIMEOUT_SECONDS, allow_redirects=False)
        if resp.status_code == 200:
            admin = resp.json().get("is_admin") is True
        else:
            admin = False
            if resp.status_code not in (401, 403, 404):
                logger.warning("release gate: users-api /users/me answered %s", resp.status_code)
                ttl = _FAILURE_TTL_SECONDS
    except Exception as e:  # noqa: BLE001 - any failure hides trials, never shows them
        logger.warning("release gate: users-api lookup failed: %s", type(e).__name__)
        admin, ttl = False, _FAILURE_TTL_SECONDS
    if ttl == _FAILURE_TTL_SECONDS:
        _pause_lookups()
    _remember(digest, admin, ttl)
    return admin


def _pause_lookups():
    global _down_until
    with _lock:
        _down_until = time.time() + _FAILURE_TTL_SECONDS


def trials_visible():
    """May this request see clinical trials? Everyone after launch; before it, admin keys only. Asking marks the
    answer as one that must not be cached."""
    if settings.CLINICAL_TRIALS_PUBLIC:
        return True
    if not has_request_context():
        return False           # boot-time catalogs (/properties, the OQO registry) never list trials before launch
    if "trials_visible" not in g:
        g.trials_visible = _is_admin(_request_key())
    return g.trials_visible


def gate_trial_endpoints():
    """before_request: a route of the trial blueprints answers a caller who may not see trials as the API did before
    they existed. OPTIONS passes: its automatic answer (the allowed methods) is the one the old route gave."""
    if settings.CLINICAL_TRIALS_PUBLIC or request.blueprint not in TRIAL_BLUEPRINTS or request.method == "OPTIONS":
        return None
    if trials_visible():
        return None
    return dict(NOT_RECOGNIZED), 404


def hidden_name(name):
    """Is `name` (a path's entity, as in /entities/<name>/...) a trial surface this caller may not see?"""
    return name in TRIAL_NAMES and not trials_visible()


def hidden_values_filter(vocab):
    """default_filters for a /link-types or /contributor-roles list: leave out the trial values until launch."""
    return None if settings.CLINICAL_TRIALS_PUBLIC else _HIDDEN_LIST_FILTERS[vocab]


def hidden_vocab_member(namespace, value):
    """Is `value` one of the trial values of a shared vocabulary (contributor-roles, link-types), and may this caller
    see it? The OQO validator accepts it then. Asks the gate only for one of those values."""
    slug = str(value).strip().lower().rstrip("/").rsplit("/", 1)[-1]
    return slug in HIDDEN_VALUES.get(namespace, ()) and trials_visible()


def no_store_when_gated(response):
    """after_request: an answer an admin's key opened is never cached (by the proxy, Cloudflare or a browser). Other
    answers keep the headers they had before trials existed."""
    if g.get("trials_visible") and not settings.CLINICAL_TRIALS_PUBLIC:
        response.headers["Cache-Control"] = "private, no-store"
    return response


def register(app):
    app.before_request(gate_trial_endpoints)
    app.after_request(no_store_when_gated)
