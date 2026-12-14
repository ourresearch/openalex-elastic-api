"""Requests that queued too long to answer in time get a 503 without running (oxjob #1682).

Needs no app context: runs under --noconftest.
"""
import logging
import time

import pytest
from flask import Flask

from core.stale_requests import STARTED_HEADER, WAIT_HEADER, init_stale_request_check


def get(age_ms=None, wait=None, started=None, mode=None):
    """One GET /works that reached Heroku's router `age_ms` ago; returns the response and whether the view ran."""
    app = Flask(__name__)
    app.config["STALE_REQUESTS"] = mode
    init_stale_request_check(app)
    ran = []

    @app.route("/works")
    def works():
        ran.append(True)
        return {"ok": True}

    headers = {}
    if age_ms is not None:
        started = str(int(time.time() * 1000) - age_ms)
    if started is not None:
        headers[STARTED_HEADER] = started
    if wait is not None:
        headers[WAIT_HEADER] = str(wait)
    return app.test_client().get("/works", headers=headers), bool(ran)


@pytest.mark.parametrize("age_ms,wait", [
    (0, 9000),
    (4500, 9000),       # still time to answer
    (7500, 12000),      # an OQL call: the proxy waits 12 s
    (40000, None),      # a cached route: the proxy sends no header
    (-5000, 9000),      # the router's clock is ahead of the dyno's
    (40000, "soon"),    # malformed: as if missing
    (40000, 0),
    (40000, -9000),
])
def test_served(age_ms, wait):
    response, ran = get(age_ms, wait)
    assert response.status_code == 200 and ran


@pytest.mark.parametrize("started", [None, "", "yesterday", "t=1700000000.1"])
def test_unreadable_start_is_served(started):
    response, ran = get(started=started, wait=9000)
    assert response.status_code == 200 and ran


@pytest.mark.parametrize("age_ms,wait", [(5000, 9000), (30000, 9000), (8000, 12000)])
def test_dropped_without_running(age_ms, wait, caplog):
    with caplog.at_level(logging.WARNING):
        response, ran = get(age_ms, wait)
    assert response.status_code == 503 and not ran
    assert response.headers["Retry-After"] == "30"
    assert response.get_json()["error"] == "Service busy"
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("stale_request_dropped ")]
    assert len(lines) == 1 and 'path="/works"' in lines[0]


def test_switched_off():
    response, ran = get(40000, 9000, mode="serve")
    assert response.status_code == 200 and ran
