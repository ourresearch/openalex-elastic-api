"""/clinical-trials (oxjob #3262): the list, one trial by its OpenAlex id or a registry number, a random trial.

Hidden until launch by core.release_gate (admin keys only). Trials live on the walden cluster, as awards do.
"""
import re

from elasticsearch import NotFoundError
from elasticsearch_dsl import Q, Search
from flask import Blueprint, abort, redirect, request

import settings
from autocomplete.validate import validate_entity_autocomplete_params
from clinical_trials.contract import TRIAL_ID, registry_lookup
from clinical_trials.fields import fields_dict
from clinical_trials.schemas import ClinicalTrialsSchema, MessageSchema
from clinical_trials.search import registry_term, trial_text_query
from core.filter import filter_records
from core.rerank import Breaker
from core.shared_view import shared_view
from core.utils import map_filter_params, process_only_fields
from ids.utils import id_location, process_id_only_fields

blueprint = Blueprint("clinical_trials", __name__)
CONNECTION = "walden"
# {id, merge_into_id} per merged-away trial, as merge-awards; also per number a registry itself retired for the trial
# (ClinicalTrials.gov's nctIdAliases), keyed `<ids key>:<number in capitals>` (`nct:NCT00000123`), SCHEMA § 3.1
MERGE_INDEX = "merge-clinical-trials"
# A work that was only a copy of a trial's registry record leaves works for its trial (SCHEMA § 1, as grants left works
# for awards): one doc per removed work, keyed by its URL, and one per copy's DOI, keyed by its https://doi.org/ URL in
# lower case, each {clinical_trial_id: R URL} (written by oxjob #3317)
REGISTRY_COPIES_INDEX = "clinical-trials-registry-copies"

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
    return id_location("clinical_trials.clinical_trials_id_get", short_id)


def _trial_named(index, keys, target_field):
    """The trial (short R id) that `index`'s doc for one of `keys` (its _id or its `id` field) names in
    `target_field`."""
    response = Search(index=index, using=CONNECTION).filter(
        Q("ids", values=keys) | Q("terms", id=keys)).params(request_timeout=1).execute()
    for hit in response:
        target = getattr(hit, target_field, None)
        if isinstance(target, str) and re.fullmatch(r"https://openalex\.org/R\d+", target) and target not in keys:
            return target.rsplit("/", 1)[-1]
    return None


def _redirect_target(*keys):
    """The trial a merged-away id or a registry's own retired number redirects to (short id), or None."""
    try:
        return _trial_named(MERGE_INDEX, list(keys), "merge_into_id")
    except NotFoundError:
        return None            # no merges yet: the merge index is made with the first one


CANDIDATES = 25


def _citing_trials(id, number):
    """A number of no registration OpenAlex holds, which trials only cite (SCHEMA § 3.1: a claim, not an alias): a
    404 listing those trials as search candidates, never a redirect; the plain 404 when none cites it."""
    search = fields_dict["secondary_ids.search"]
    response = Search(index=settings.CLINICAL_TRIALS_INDEX, using=CONNECTION).filter(
        trial_text_query(number, search.search_fields)).source(["id", "display_name"]).extra(
        size=CANDIDATES, track_total_hits=True).execute()
    if not response:
        abort(404)
    count = response.hits.total.value
    return {"error": "Not Found",
            "message": f"{id} isn't the number of a registration OpenAlex holds. {count} clinical "
                       f"{'trial cites' if count == 1 else 'trials cite'} it: candidates, not a match. "
                       f"https://api.openalex.org/clinical-trials?filter=secondary_ids.search:{number} lists them",
            "candidates": [{"id": hit.id, "display_name": getattr(hit, "display_name", None)} for hit in response],
            }, 404


# every work-id and DOI miss asks: after repeated failures (no index before the first removal, walden slow), skip a
# minute
_copies_breaker = Breaker(failures=3, window_s=30, open_s=60)


def trial_of_registry_copy(url):
    """The trial (short R id) a removed registry-copy work became, by the work's URL or its DOI's, or None. Asked only
    when a work lookup misses, so a failure answers the plain 404."""
    if not _copies_breaker.allow():
        return None
    try:
        trial = _trial_named(REGISTRY_COPIES_INDEX, [url], "clinical_trial_id")
    except Exception:
        _copies_breaker.record(False)
        return None
    _copies_breaker.record(True)
    return trial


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
        response = s.filter(registry_term(key, number)).extra(size=2).execute()
        if len(response) == 1:
            return schema.dump(response[0])
        if len(response) > 1:
            abort(404, description=f"{id} names more than one clinical trial; "
                                   f"/clinical-trials?filter=ids.{key}:{number} lists them")
        target = _redirect_target(f"{key}:{number}", f"{key}:{number.upper()}")
        if target:
            return redirect(_location(target))   # the registry's own alias, as a merged trial's id (SCHEMA § 3.1)
        return _citing_trials(id, number)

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


AUTOCOMPLETE_SOURCE = ["id", "display_name", "registration_number", "cited_by_count", "sponsors.is_lead",
                       "sponsors.institution.display_name", "sponsors.raw_institution_name", "phases", "start_year"]


def _hint(hit):
    """The lead sponsor, the phases and the start year (SCHEMA § 10): "Boehringer Ingelheim · Phase 3 · 2010".
    Phases are numbers 0-4 (0: ClinicalTrials.gov's Early Phase 1); a combined phase reads "Phase 1/2"."""
    lead = next((sp for sp in (getattr(hit, "sponsors", None) or []) if getattr(sp, "is_lead", False)), None)
    phases = [str(p) for p in (getattr(hit, "phases", None) or []) if isinstance(p, int)]
    parts = [getattr(getattr(lead, "institution", None), "display_name", None)
             or getattr(lead, "raw_institution_name", None),
             "Phase " + "/".join(phases) if phases else None,
             getattr(hit, "start_year", None)]
    return " · ".join(str(p) for p in parts if p) or None


@blueprint.route("/autocomplete/clinical-trials")
def autocomplete_clinical_trials():
    """Trials by title, acronym or registry number as typed (q=), most cited first among equal matches. A whole
    registry number finds its trial; a partial one (NCT0113) matches numbers that start with it."""
    validate_entity_autocomplete_params(request)
    q = (request.args.get("q") or "").strip()
    s = Search(index=settings.CLINICAL_TRIALS_INDEX, using=CONNECTION).source(AUTOCOMPLETE_SOURCE).extra(
        size=10, track_total_hits=True)
    filter_params = map_filter_params(request.args.get("filter"))
    if filter_params:
        s = filter_records(fields_dict, filter_params, s)
    found = registry_lookup(q) if q else None
    if found:
        key, number = found
        s = s.filter(registry_term(key, number))
    elif q:
        s = s.query(Q("bool", should=[
            Q("match_phrase_prefix", display_name={"query": q, "boost": 3}),
            Q("match_phrase_prefix", acronym={"query": q, "boost": 3}),
            Q("match_phrase_prefix", scientific_title={"query": q}),
            Q("prefix", **{"registration_number.lower": {"value": q.lower(), "boost": 5}}),
        ], minimum_should_match=1))
    s = s.sort("_score", "-cited_by_count", "id")
    response = s.params(timeout="5s").execute()
    results = [{
        "id": hit.id,
        "short_id": "clinical-trials/" + hit.id.rsplit("/", 1)[-1],
        "display_name": getattr(hit, "display_name", None),
        "hint": _hint(hit),
        "cited_by_count": getattr(hit, "cited_by_count", None),
        "works_count": None,
        "entity_type": "clinical-trial",
        "external_id": getattr(hit, "registration_number", None),
        "filter_key": "clinical_trials.id",
    } for hit in response]
    return {"meta": {"count": response.hits.total.value, "db_response_time_ms": getattr(response, "took", None),
                     "page": 1, "per_page": 10},
            "results": results}
