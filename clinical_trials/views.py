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
from clinical_trials.contract import registry_lookup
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

# A trial's OpenAlex id: R and digits, alone or as its URL (https://openalex.org/R123, openalex:R123).
TRIAL_ID = re.compile(r"(?:(?:https?:/+)?(?:www\.)?openalex\.org/(?:clinical-trials/)?|openalex:)?R(\d+)/?", re.I)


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
    registry number with its key (nct:NCT01131676, eudract:2009-016178-33) or bare when it names its registry
    (NCT01131676, ISRCTN50189673). A number two trials both list resolves to neither (SCHEMA § 2.2)."""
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
        return redirect(_location(target), code=301)
    abort(404)
