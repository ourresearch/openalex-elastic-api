"""The clinical-trials vocabularies (oxjob #3262, SCHEMA § 4): /trial-phases, /trial-statuses, /intervention-types,
and the investigator roles added to /contributor-roles.

Their ids are the contract's enums; names, descriptions and standard_terms are in vocabularies.json. Each list is
served from here, in the /study-designs shape, with live counts from the trials index (one terms aggregation), so it
needs no index of its own.
"""
import json
import os

from elasticsearch_dsl import Search
from flask import Blueprint, abort, request

import settings
from clinical_trials.contract import FIELDS, param_of

ID_PREFIX = "https://openalex.org/"

_DATA = json.load(open(os.path.join(os.path.dirname(__file__), "vocabularies.json")))
VALUES = {vocab: {row["slug"]: row for row in rows} for vocab, rows in _DATA.items() if not vocab.startswith("_")}
NAMES = {vocab: {slug: row["display_name"] for slug, row in rows.items()} for vocab, rows in VALUES.items()}

# The trials field each vocabulary counts on, and the contract row whose enum lists its ids
COUNTED_BY = {"trial-phases": "phases.id", "trial-statuses": "status.id", "intervention-types": "interventions.type.id",
              "contributor-roles": "investigators.contributor_roles.id"}
_ENUMS = {param_of(row["path"]): row.get("enum") for row in FIELDS if row.get("enum")}


def _ids(vocab):
    """The vocabulary's slugs in the contract's order (its enum), each with a name here."""
    enum = _ENUMS.get(COUNTED_BY[vocab]) or [ID_PREFIX + f"{vocab}/{slug}" for slug in NAMES[vocab]]
    return [e.rsplit("/", 1)[-1] for e in enum if e.rsplit("/", 1)[-1] in NAMES[vocab]]


def display_names(ids, connection="default"):
    """group_by key -> name, for any trial vocabulary id (core.group_by.display_names)."""
    out = {}
    for full_id in ids:
        vocab, _, slug = str(full_id).replace(ID_PREFIX, "").partition("/")
        name = NAMES.get(vocab, {}).get(slug)
        if name:
            out[full_id] = name
    return out


def _counts(vocab):
    field = COUNTED_BY[vocab]
    s = Search(index=settings.CLINICAL_TRIALS_INDEX, using="walden").extra(size=0, track_total_hits=False)
    s.aggs.bucket("n", "terms", field=field, size=100)
    return {b.key: b.doc_count for b in s.execute().aggregations.n.buckets}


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
    if slug not in NAMES[vocab]:
        abort(404)
    return _record(vocab, slug, _counts(vocab))


@blueprint.route("/trial-phases")
def trial_phases():
    return _list("trial-phases")


@blueprint.route("/trial-phases/<path:id>")
def trial_phase(id):
    return _one("trial-phases", id)


@blueprint.route("/trial-statuses")
def trial_statuses():
    return _list("trial-statuses")


@blueprint.route("/trial-statuses/<path:id>")
def trial_status(id):
    return _one("trial-statuses", id)


@blueprint.route("/intervention-types")
def intervention_types():
    return _list("intervention-types")


@blueprint.route("/intervention-types/<path:id>")
def intervention_type(id):
    return _one("intervention-types", id)
