"""Answer a request at once when it queued too long to be finished before its caller gives up (oxjob #1682).

When searches slow down, requests pile up in front of the gunicorn workers. The api.openalex.org proxy stops waiting
after 9 s on most routes, but this app can't see that: it ran every queued request in full for nobody, so the queue
never got shorter. On 13 Dec 2026 the search app's queue was 30 s deep and every search failed while Elasticsearch
was answering; only restarting the dynos cleared it, three times.

X-Request-Start       set by Heroku's router: when it received the request, ms since epoch.
X-OpenAlex-Wait-Ms    set by the proxy (its src/originAbort.ts): how long it waits for this request.

A request is dropped when less than ANSWER_MS of that wait is left. ANSWER_MS is long on purpose: in an overload the
queue settles just under the cutoff, so with 1 s left every request that does run fails too. Simulated with searches
at a 1.2 s median and 1.5x the demand we can serve (67% answered is the most possible): 0% answered with no cutoff,
28% with 1 s left, 63% with 4 s left (EXPLORE.md of job 1682, "Dead requests").

Without a wait header the request always runs. The proxy leaves it off the routes Cloudflare caches (count probes,
/entities, /properties, /changefiles), where a 503 would be cached for every caller.

Each drop logs one line starting "stale_request_dropped". Config var STALE_REQUESTS=serve turns the check off (set it
on both Heroku apps, openalex-elastic-api and openalex-search-api).
"""
import json
import time

from flask import jsonify, request

STARTED_HEADER = "X-Request-Start"
WAIT_HEADER = "X-OpenAlex-Wait-Ms"
ANSWER_MS = 4_000


def init_stale_request_check(app):
    if (app.config.get("STALE_REQUESTS") or "").strip().lower() == "serve":
        return

    @app.before_request
    def drop_stale_request():
        # type=int: a missing or malformed header reads as None
        started = request.headers.get(STARTED_HEADER, type=int)
        wait = request.headers.get(WAIT_HEADER, type=int)
        if started is None or wait is None or wait <= ANSWER_MS:
            return None
        waited = int(time.time() * 1000) - started  # negative when the router's clock is ahead: served
        if waited < wait - ANSWER_MS:
            return None
        # app.logger, as in origin_key.py: Flask's handler writes this app's lines to the Heroku logs.
        app.logger.warning("stale_request_dropped waited_ms=%d wait_ms=%d path=%s",
                           waited, wait, json.dumps(request.path[:200]))
        response = jsonify({
            "error": "Service busy",
            "message": "The API is overloaded and couldn't start this request in time. Wait a moment and try again.",
        })
        response.status_code = 503
        response.headers["Retry-After"] = "30"
        return response
