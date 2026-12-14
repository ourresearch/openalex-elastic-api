"""An institution filter also takes the institution's ROR ID (oxjob #3396).

`authorships.institutions.lineage:https://ror.org/02feahw73` answered 400: a ROR ID worked only in
`authorships.institutions.ror`, which counts the works that name the CNRS itself (1.5M) and not
those of its institutes and labs (2.9M). Here each ROR ID in an institution filter becomes the
institution's OpenAlex ID before anything reads the value, so the filter, the query echo and OQL
all see `I1294671590`. Every filter that takes an institution ID gets it, on every entity.
"""
import re
import threading
import time

from elasticsearch_dsl.connections import get_connection

import settings
from core.exceptions import APIQueryParamsError, QueryTimeoutError

# https://ror.org/02feahw73, ror.org/02feahw73 or ror:02feahw73: a 0, six characters and two check
# digits, standing alone or between a filter's own marks (`!`, `|`, `+`, a quote, a parenthesis).
_ROR_RE = re.compile(r"""(?<![^\s|!+,"'(])(?:(?:https?://)?(?:www\.)?ror\.org/|ror:)(0[a-z0-9]{6}[0-9]{2})/?(?![^\s|+,"')])""", re.I)
_INSTITUTION_PARAM_RE = re.compile(r"(?:^|\.)institutions?\.(?:id|lineage)$|^lineage$")

_TTL_SECONDS = 3600  # the institutions index changes once a day
_CACHE_SIZE = 10_000
_cache = {}  # ROR -> (institution's short ID, expires_at); only RORs that were found
_lock = threading.Lock()


def takes_institution_ids(param):
    """True for a filter whose values are institution IDs. `lineage` is /institutions' own;
    /publishers has one too, where a ROR ID finds nothing, as an institution's OpenAlex ID does."""
    from core.fields import ENTITY_ID_PARAM_TYPES
    return ENTITY_ID_PARAM_TYPES.get(param) == "institutions" or bool(_INSTITUTION_PARAM_RE.search(param))


def institution_ids(rors):
    """{ROR: the institution's short OpenAlex ID} for the RORs (`02feahw73`) an institution has,
    in one lookup."""
    now = time.time()
    with _lock:
        out = {ror: hit[0] for ror in rors if (hit := _cache.get(ror)) and hit[1] > now}
    missing = [ror for ror in rors if ror not in out]
    if not missing:
        return out
    prefix = "https://ror.org/"
    res = get_connection().search(
        index=settings.INSTITUTIONS_INDEX,
        body={"size": len(missing), "_source": ["id", "ids.ror"],
              "query": {"terms": {"ids.ror": [prefix + ror for ror in missing]}}},
        request_timeout=5,
    )
    if res.get("timed_out") or res.get("_shards", {}).get("failed"):
        # never "no such institution" from half an answer
        raise QueryTimeoutError("The ROR ID lookup didn't finish. Please try again.")
    found = {hit["_source"]["ids"]["ror"].removeprefix(prefix): hit["_source"]["id"].rsplit("/", 1)[-1]
             for hit in res["hits"]["hits"]}
    with _lock:
        if len(_cache) + len(found) > _CACHE_SIZE:
            _cache.clear()
        _cache.update({ror: (sid, now + _TTL_SECONDS) for ror, sid in found.items()})
    return {**out, **found}


def _translate(param, value):
    """(`value` with each ROR ID an institution has written as its OpenAlex ID, the RORs none has)."""
    if not isinstance(value, str) or "ror" not in value.lower() or not takes_institution_ids(param):
        return value, []
    rors = list(dict.fromkeys(ror.lower() for ror in _ROR_RE.findall(value)))
    if not rors or len(rors) > settings.MAX_IDS_IN_FILTER:  # too many values is the filter's own 400
        return value, []
    ids = institution_ids(rors)
    return (_ROR_RE.sub(lambda m: ids.get(m.group(1).lower(), m.group(0)), value),
            [ror for ror in rors if ror not in ids])


def unknown_ror_message(value):
    """Why `value`, a ROR ID left in an institution filter, names nothing; None for any other value."""
    rors = _ROR_RE.findall(value) if isinstance(value, str) else []
    return f"No institution in OpenAlex has the ROR ID https://ror.org/{rors[0].lower()}." if rors else None


def rors_to_ids(param, value):
    """`value` of filter `param` with each ROR ID written as the OpenAlex ID it names; any other
    value comes back as it is. A ROR ID no institution has is a 400 that says so."""
    value, unknown = _translate(param, value)
    if unknown:
        raise APIQueryParamsError(unknown_ror_message(f"ror:{unknown[0]}"))
    return value


def oqo_rors_to_ids(filters):
    """The same for an OQO's filters, in place (groups and nested queries too). A ROR ID no
    institution has stays, and the validator names it."""
    for f in filters or ():
        if hasattr(f, "filters"):
            oqo_rors_to_ids(f.filters)
        elif hasattr(getattr(f, "value", None), "filter_rows"):
            oqo_rors_to_ids(f.value.filter_rows)
        else:
            f.value, _ = _translate(f.column_id, f.value)
