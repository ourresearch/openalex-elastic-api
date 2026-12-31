"""Works whose Elasticsearch record is ahead of Lakebase's copy (oxjob #4379).

When somebody fixes their profile, users-api's instant_fixes_worker.py writes the fix into Elasticsearch at once; Lakebase
gets it from the nightly. Until then GET /works/{id} has to answer such a work from Elasticsearch, or the work's page
would disagree with every list. The worker keeps the ids in one small document, written before it changes a record. Each
process looks at the document's version at most every CHECK_S, and reads the ids again only when that moved.

Elasticsearch is always a right answer, so a check that fails keeps the ids it had. No document = no such works: deleting
it (`DELETE instant-fixes/_doc/works`) turns this off without a deploy.
"""
import logging
import time

from elasticsearch_dsl import connections

INDEX, DOC_ID = "instant-fixes", "works"
CHECK_S = 15
TIMEOUT_S = 0.5  # the request that does the check waits for it

logger = logging.getLogger(__name__)
_ids, _version, _next_check = frozenset(), None, 0.0


def _refresh():
    global _ids, _version
    es = connections.get_connection("walden").options(request_timeout=TIMEOUT_S, max_retries=0, ignore_status=404)
    head = es.get(index=INDEX, id=DOC_ID, source=False)
    if not head.get("found"):
        _ids, _version = frozenset(), None
        return
    version = (head["_seq_no"], head["_primary_term"])
    if version != _version:
        doc = es.get(index=INDEX, id=DOC_ID)
        _ids = frozenset(doc["_source"]["works"]) if doc.get("found") else frozenset()
        _version = version


def is_patched(work_url):
    """Whether `work_url` (https://openalex.org/W123) has a fix in Elasticsearch that Lakebase may not hold yet."""
    global _next_check
    if time.monotonic() >= _next_check:
        _next_check = time.monotonic() + CHECK_S  # first, so that a slow check isn't made by every thread at once
        try:
            _refresh()
        except Exception as e:
            logger.warning("patched works: check failed, keeping %d ids: %s", len(_ids), type(e).__name__)
    return bool(_ids) and int(work_url.rsplit("/W", 1)[1]) in _ids
