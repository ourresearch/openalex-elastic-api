"""Clinical trials stay hidden until launch (oxjob #3262).

Until settings.CLINICAL_TRIALS_PUBLIC is on, every clinical-trials surface answers only admin API keys: the
/clinical-trials endpoints and their vocabularies, a root trial id (/R123), and the new values in /link-types and
/contributor-roles (lists leave them out for everyone until launch). Everyone else gets exactly the answer
the API gave before trials existed (a 404 "OpenAlex ID format not recognized", or "Nothing found at <path>" under
/entities/), so a hidden surface can't be told from a missing one, and every answer that depended on the check carries
Cache-Control: private, no-store, so no cache keeps an admin's answer or a pre-launch 404.

The check is lazy: only a request that touches a trial surface asks whether its key is an admin's (users-api
/users/me, the key the proxy forwards as a Bearer token), once per request, cached 5 minutes a key. Ordinary traffic
never calls users-api, and any failure there reads as "not an admin", which only hides trials.
"""
import hashlib
import logging
import re
import threading
import time

import requests
from flask import abort, g, has_request_context, request

import settings
from clinical_trials.contract import TRIAL_ID

logger = logging.getLogger(__name__)

TRIAL_PATH = re.compile(
    r"^/(?:entities/|v2/)?(?:clinical-trials|trial-phases|trial-statuses|intervention-types)(?:/|$)"
    r"|^/autocomplete/clinical-trials(?:/|$)", re.I)
# A root trial id: /R123, /https://openalex.org/R123, /openalex:R123
ROOT_TRIAL_ID = re.compile("^/" + TRIAL_ID.pattern + "$", re.I)

# Vocabulary values only clinical trials use (SCHEMA §§ 4-5): until launch, /link-types and /contributor-roles lists
# leave them out for everyone, and looking one up answers admins only.
HIDDEN_VALUES = {
    "link-types": ("results", "protocol", "registration"),
    "contributor-roles": ("principal-investigator", "study-chair", "study-director", "sub-investigator",
                          "scientific-contact"),
}
HIDDEN_VALUE_PATH = re.compile(
    r"^/(?:entities/)?(?:link-types|relationships|contributor-roles)/(?:https?:/+(?:www\.)?openalex\.org/)?"
    r"(?:link-types/|relationships/|contributor-roles/)?(?:" + "|".join(v for vs in HIDDEN_VALUES.values() for v in vs)
    + r")/?$", re.I)

_TTL_SECONDS = 300
_TIMEOUT_SECONDS = 2
_cache = {}                      # sha256(key) -> (is_admin, expires_at)
_lock = threading.Lock()


def _request_key():
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and auth[7:].strip():
        return auth[7:].strip()
    return request.args.get("api_key") or request.args.get("api-key") or None


def _is_admin(key):
    if not key or not settings.USERS_API_URL:
        return False
    digest = hashlib.sha256(key.encode()).hexdigest()
    now = time.time()
    with _lock:
        hit = _cache.get(digest)
        if hit and hit[1] > now:
            return hit[0]
    try:
        headers = {"Authorization": f"Bearer {key}"}
        if settings.COLLECTION_RESOLVER_KEY:   # server-to-server: skips users-api's per-IP read limit, grants nothing
            headers["X-Collection-Resolver-Key"] = settings.COLLECTION_RESOLVER_KEY
        resp = requests.get(f"{settings.USERS_API_URL.rstrip('/')}/users/me", headers=headers, timeout=_TIMEOUT_SECONDS)
        if resp.status_code in (401, 403, 404):
            admin = False
        elif resp.status_code == 200:
            admin = resp.json().get("is_admin") is True
        else:
            logger.warning("release gate: users-api /users/me answered %s", resp.status_code)
            return False          # not cached: the next request asks again
    except Exception as e:  # noqa: BLE001 - any failure hides trials, never shows them
        logger.warning("release gate: users-api lookup failed: %s", e)
        return False
    with _lock:
        if len(_cache) > 10_000:
            _cache.clear()
        _cache[digest] = (admin, now + _TTL_SECONDS)
    return admin


def trials_visible():
    """May this request see clinical trials? Everyone after launch; before it, admin keys only. Asking marks the
    answer as one that must not be cached."""
    if settings.CLINICAL_TRIALS_PUBLIC:
        return True
    if not has_request_context():
        return False           # boot-time catalogs (/properties, the OQO registry) never list trials before launch
    g.trials_gate_touched = True
    if "trials_visible" not in g:
        g.trials_visible = _is_admin(_request_key())
    return g.trials_visible


def gate_trial_paths():
    """before_request: a trial path answers a caller who may not see trials as if it didn't exist."""
    if settings.CLINICAL_TRIALS_PUBLIC:
        return None
    path = request.path
    if not (TRIAL_PATH.match(path) or ROOT_TRIAL_ID.match(path) or HIDDEN_VALUE_PATH.match(path)):
        return None
    if trials_visible():
        return None
    if path.lower().startswith("/entities/"):
        abort(404)             # "Nothing found at <path>", as any unknown /entities/ path
    return {"message": "OpenAlex ID format not recognized"}, 404


def hidden_values_filter(vocab):
    """default_filters for a /link-types or /contributor-roles list: leave out the trial values until launch."""
    if settings.CLINICAL_TRIALS_PUBLIC:
        return None
    return [{"id": "!" + "|".join(HIDDEN_VALUES[vocab])}]


def no_store_when_gated(response):
    """after_request: an answer that depended on the gate is never cached (by the proxy, Cloudflare or a browser)."""
    if not settings.CLINICAL_TRIALS_PUBLIC and g.get("trials_gate_touched"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


def register(app):
    app.before_request(gate_trial_paths)
    app.after_request(no_store_when_gated)
