"""/clinical-trials (oxjob #3262): the list, one trial by its OpenAlex id or a registry number, a random trial.

Hidden until launch by core.release_gate (admin keys only). Trials live on the walden cluster, as awards do.
"""
import logging
import re
from urllib.parse import quote

from elasticsearch import NotFoundError
from elasticsearch_dsl import Q, Search
from flask import Blueprint, abort, redirect, request, url_for

import settings
from clinical_trials.contract import TRIAL_ID, registry_lookup
from clinical_trials.fields import fields_dict
from clinical_trials.schemas import ClinicalTrialsSchema, MessageSchema
from core.shared_view import shared_view
from core.utils import process_only_fields
from ids.utils import process_id_only_fields

logger = logging.getLogger(__name__)
blueprint = Blueprint("clinical_trials", __name__)
CONNECTION = "walden"
MERGE_INDEX = "merge-clinical-trials"    # {id, merge_into_id} per merged-away trial, as merge-awards

# The default order: most cited first, as works; then the newest registered, so the order means something before
# paper links fill cited_by_count; then id (oxjob #3262). The OQO execution path reads this list.
DEFAULT_SORT = ["-cited_by_count", "-registration_date", "id"]



@blueprint.route("/clinical-trials")
def clinical_trials():
    only_fields = process_only_fields(request, ClinicalTrialsSchema)
    result = shared_view(request, fields_dict, settings.CLINICAL_TRIALS_INDEX, DEFAULT_SORT, CONNECTION)
    return MessageSchema(only=only_fields).dump(result)


@blueprint.route("/clinical-trials/random")
@blueprint.route("/clinical-trials/RANDOM")
def clinical_trials_random():
    only_fields = process_id_only_fields(request, ClinicalTrialsSchema)
    s = Search(index=settings.CLINICAL_TRIALS_INDEX, using=CONNECTION)
    s = s.query(Q("function_score", functions={"random_score": {}})).extra(size=1)
    response = s.execute()
    if not response:
        abort(404)
    return ClinicalTrialsSchema(context={"display_relevance": False}, only=only_fields).dump(response[0])


def _location(short_id):
    location = url_for("clinical_trials.clinical_trials_id_get", id=short_id)
    if request.query_string:
        raw = request.query_string.decode("latin-1")
        location += "?" + quote(raw, safe="%=&+;,/?:@!$'()*[]~-._", encoding="latin-1")
    return location


def _redirect_target(full_id):
    """The surviving trial a merged-away id redirects to (short id), or None."""
    try:
        response = Search(index=MERGE_INDEX, using=CONNECTION).filter("ids", values=[full_id]).execute()
    except NotFoundError:
        return None            # no merges yet: the merge index is made with the first one
    for hit in response:
        target = getattr(hit, "merge_into_id", None)
        if isinstance(target, str) and re.fullmatch(r"https://openalex\.org/R\d+", target) and target != full_id:
            return target.rsplit("/", 1)[-1]
    return None


@blueprint.route("/clinical-trials/<path:id>")
def clinical_trials_id_get(id):
    """One trial: by its id (R123 in any form; other forms redirect to it, a merged-away id to the survivor), or by a
    registry number with its key (nct:NCT01131676, eudract:2009-016178-33) or bare when its form names its registry
    (NCT01131676, ISRCTN50189673, 2009-016178-33). A number two trials both list resolves to neither (SCHEMA § 2.2)."""
    only_fields = process_id_only_fields(request, ClinicalTrialsSchema)
    schema = ClinicalTrialsSchema(context={"display_relevance": False}, only=only_fields)
    s = Search(index=settings.CLINICAL_TRIALS_INDEX, using=CONNECTION)

    found = registry_lookup(id)
    if found:
        key, number = found
        response = s.filter(Q("term", **{f"ids.{key}.lower": number.lower()})).extra(size=2).execute()
        if len(response) == 1:
            return schema.dump(response[0])
        if len(response) > 1:
            abort(404, description=f"{id} names more than one clinical trial; "
                                   f"/clinical-trials?filter=ids.{key}:{number} lists them")
        abort(404)

    m = TRIAL_ID.fullmatch(id.strip())
    if not m:
        abort(404)
    short_id = f"R{int(m.group(1))}"
    if id != short_id:
        return redirect(_location(short_id))
    full_id = f"https://openalex.org/{short_id}"
    response = s.filter(Q("term", id=full_id)).execute()
    if response:
        return schema.dump(response[0])
    target = _redirect_target(full_id)
    if target:
        return redirect(_location(target))   # 302: a merge can be undone by a split (SCHEMA § 2.3)
    abort(404)


AUTOCOMPLETE_SOURCE = ["id", "display_name", "registration_number", "cited_by_count", "lead_sponsor", "phases",
                       "start_year"]


def _hint(hit):
    """The lead sponsor, the phases and the start year (SCHEMA § 10): "Boehringer Ingelheim · Phase 3 · 2010"."""
    sponsor = getattr(getattr(hit, "lead_sponsor", None), "institution", None)
    parts = [getattr(sponsor, "display_name", None) or getattr(getattr(hit, "lead_sponsor", None),
                                                                 "raw_institution_name", None),
             "/".join(p.display_name for p in (getattr(hit, "phases", None) or []) if getattr(p, "display_name", None)),
             getattr(hit, "start_year", None)]
    return " · ".join(str(p) for p in parts if p) or None


@blueprint.route("/autocomplete/clinical-trials")
def autocomplete_clinical_trials():
    """Trials by title, acronym or registry number as typed (q=), most cited first among equal matches. A whole
    registry number finds its trial; a partial one (NCT0113) matches numbers that start with it."""
    from core.filter import filter_records
    from core.utils import map_filter_params

    q = (request.args.get("q") or "").strip()
    s = Search(index=settings.CLINICAL_TRIALS_INDEX, using=CONNECTION).source(AUTOCOMPLETE_SOURCE).extra(size=10)
    filter_params = map_filter_params(request.args.get("filter"))
    if filter_params:
        s = filter_records(fields_dict, filter_params, s)
    found = registry_lookup(q) if q else None
    if found:
        key, number = found
        s = s.filter(Q("term", **{f"ids.{key}.lower": number.lower()}))
    elif q:
        s = s.query(Q("bool", should=[
            Q("match_phrase_prefix", display_name={"query": q, "boost": 3}),
            Q("match_phrase_prefix", acronym={"query": q, "boost": 3}),
            Q("match_phrase_prefix", scientific_title={"query": q}),
            Q("prefix", **{"registration_number.lower": {"value": q.lower(), "boost": 5}}),
        ], minimum_should_match=1))
    s = s.sort("_score", "-cited_by_count", "id")
    response = s.execute()
    results = [{
        "id": hit.id,
        "short_id": "clinical-trials/" + hit.id.rsplit("/", 1)[-1],
        "display_name": hit.display_name,
        "hint": _hint(hit),
        "cited_by_count": getattr(hit, "cited_by_count", None),
        "works_count": None,
        "entity_type": "clinical-trial",
        "external_id": getattr(hit, "registration_number", None),
        "filter_key": "clinical_trials.id",
    } for hit in response]
    took = response.took if hasattr(response, "took") else None
    return {"meta": {"count": response.hits.total.value, "db_response_time_ms": took, "page": 1, "per_page": 10},
            "results": results}
