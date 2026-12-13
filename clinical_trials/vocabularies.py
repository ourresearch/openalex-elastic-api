"""The clinical-trials vocabularies (oxjob #3262, SCHEMA § 4): /trial-statuses, /intervention-types, and the
investigator roles added to /contributor-roles. Phases are numbers 0-4, not a vocabulary (contract v2, SCHEMA § 14).

Their ids are the contract's enums; names, descriptions, standard_terms and dates are in vocabularies.json, copied
from the schema contract by scripts/sync_clinical_trials_contract.py. Each list is
served from here, in the /study-designs shape, with live counts from the trials index (one terms aggregation), so it
needs no index of its own.
"""
import json
import os
import time

from elasticsearch import ApiError, TransportError
from elasticsearch_dsl import Search
from flask import Blueprint, abort

import settings
from clinical_trials.contract import FIELDS, param_of

ID_PREFIX = "https://openalex.org/"

_DATA = json.load(open(os.path.join(os.path.dirname(__file__), "vocabularies.json")))
VALUES = {vocab: {row["id"].rsplit("/", 1)[-1]: row for row in rows}
          for vocab, rows in _DATA.items() if not vocab.startswith("_")}

# The trials field each vocabulary counts on, and the contract row whose enum lists its ids
COUNTED_BY = {"trial-statuses": "status.id", "intervention-types": "interventions.type.id",
              "contributor-roles": "investigators.contributor_roles.id"}
_ENUMS = {param_of(row["path"]): row.get("enum") for row in FIELDS if row.get("enum")}


def _ids(vocab):
    """The vocabulary's slugs in the contract's order (its enum)."""
    return [e.rsplit("/", 1)[-1] for e in _ENUMS[COUNTED_BY[vocab]] if e.rsplit("/", 1)[-1] in VALUES[vocab]]


def display_names(ids):
    """group_by key -> name, for any trial vocabulary id (core.group_by.display_names)."""
    out = {}
    for full_id in ids:
        vocab, _, slug = str(full_id).replace(ID_PREFIX, "").partition("/")
        row = VALUES.get(vocab, {}).get(slug)
        if row:
            out[full_id] = row["display_name"]
    return out


_COUNTS_TTL_SECONDS = 600
_counts_cache = {}   # vocab -> (counts, expires_at); three keys


def _counts(vocab):
    """{value id: trials holding it}, one terms aggregation, kept 10 minutes (the index changes nightly)."""
    hit = _counts_cache.get(vocab)
    if hit and hit[1] > time.time():
        return hit[0]
    s = Search(index=settings.CLINICAL_TRIALS_INDEX, using="walden").extra(size=0, track_total_hits=False)
    s.aggs.bucket("n", "terms", field=COUNTED_BY[vocab], size=100)
    counts = {b.key: b.doc_count for b in s.execute().aggregations.n.buckets}
    _counts_cache[vocab] = (counts, time.time() + _COUNTS_TTL_SECONDS)
    return counts


_FAILURE_TTL_SECONDS = 60
_counts_down_until = {}   # vocab -> when to ask again


def trials_count(vocab, value_id):
    """Trials holding one value, for a list another entity serves (/contributor-roles); null when the trials index
    doesn't answer, so that list never fails with it, and a list of 21 asks a failing index once, not 21 times."""
    if not value_id or _counts_down_until.get(vocab, 0) > time.time():
        return None
    try:
        return _counts(vocab).get(value_id, 0)
    except (ApiError, TransportError):
        _counts_down_until[vocab] = time.time() + _FAILURE_TTL_SECONDS
        return None


def _record(vocab, slug, counts):
    row = VALUES[vocab][slug]
    full_id = f"{ID_PREFIX}{vocab}/{slug}"
    return {
        "id": full_id,
        "display_name": row["display_name"],
        "description": row.get("description"),
        "standard_terms": row.get("standard_terms") or [],
        "clinical_trials_count": counts.get(full_id, 0),
        "created_date": row.get("created_date"),
        "updated_date": row.get("updated_date"),
    }


blueprint = Blueprint("trial_vocabularies", __name__)


def _list(vocab):
    counts = _counts(vocab)
    results = [_record(vocab, slug, counts) for slug in _ids(vocab)]
    return {"meta": {"count": len(results), "page": 1, "per_page": len(results)}, "results": results}


def _one(vocab, id):
    slug = id.strip().lower().replace(ID_PREFIX, "").replace(f"{vocab}/", "").strip("/")
    if slug not in VALUES[vocab]:
        abort(404)
    return _record(vocab, slug, _counts(vocab))


for _vocab in ("trial-statuses", "intervention-types"):
    _name = _vocab.replace("-", "_")
    blueprint.add_url_rule(f"/{_vocab}", f"{_name}_list", lambda v=_vocab: _list(v))
    blueprint.add_url_rule(f"/{_vocab}/<path:id>", f"{_name}_one", lambda id, v=_vocab: _one(v, id))
