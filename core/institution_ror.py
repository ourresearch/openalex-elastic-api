"""An institution filter also takes the institution's ROR ID (oxjob #3396, CNRS-026).

`authorships.institutions.lineage:https://ror.org/02feahw73` answered 400: a ROR ID worked only in
`authorships.institutions.ror`, which counts the works that name the CNRS itself (1.5M) and not
those of its institutes and labs (2.9M). Here each ROR ID in an institution filter becomes the
institution's OpenAlex ID before anything reads the value, so the filter, the query echo and OQL
all see `I1294671590`. Every filter that takes an institution ID gets it, on every entity.
"""
import functools
import re
import time

from elasticsearch_dsl.connections import get_connection

import settings
from core.exceptions import APIQueryParamsError

# https://ror.org/02feahw73, ror.org/02feahw73 or ror:02feahw73, and nothing glued around it.
# ROR IDs are a 0, six characters and two check digits.
_ROR_RE = re.compile(r"(?<![\w/.:])(?:(?:https?://)?(?:www\.)?ror\.org/|ror:)(0[a-z0-9]{6}[0-9]{2})/?(?![\w/])", re.IGNORECASE)
_TTL_SECONDS = 3600  # the institutions index changes once a day


def takes_institution_ids(param):
    """True for a filter whose values are institution IDs. `lineage` is /institutions' own."""
    from core.fields import ENTITY_ID_PARAM_TYPES
    return param == "lineage" or ENTITY_ID_PARAM_TYPES.get(param) == "institutions"


@functools.lru_cache(maxsize=10_000)
def _institution_id(ror, _hour):
    hits = get_connection().search(
        index=settings.INSTITUTIONS_INDEX,
        body={"size": 1, "_source": ["id"], "sort": [{"works_count": "desc"}],
              "query": {"term": {"ids.ror": f"https://ror.org/{ror}"}}},
        request_timeout=5,
    )["hits"]["hits"]
    return hits[0]["_source"]["id"].rsplit("/", 1)[-1] if hits else None


def institution_id_for_ror(ror):
    """The short OpenAlex ID of the institution with this ROR ID (`02feahw73`), or None."""
    return _institution_id(ror.lower(), int(time.time() // _TTL_SECONDS))


def rors_to_ids(param, value):
    """`value` of filter `param` with each ROR ID written as the OpenAlex ID it names; any other
    value comes back as it is. A ROR ID no institution has is a 400 that says so."""
    if not isinstance(value, str) or "ror" not in value.lower() or not takes_institution_ids(param):
        return value

    def one(m):
        found = institution_id_for_ror(m.group(1))
        if not found:
            raise APIQueryParamsError(f"No institution in OpenAlex has the ROR ID https://ror.org/{m.group(1).lower()}.")
        return found

    return _ROR_RE.sub(one, value)


def oqo_rors_to_ids(filters):
    """The same for an OQO's filters, in place (groups and nested queries too). A ROR ID no
    institution has stays, and the validator names it."""
    for f in filters or ():
        if hasattr(f, "filters"):
            oqo_rors_to_ids(f.filters)
        elif hasattr(getattr(f, "value", None), "filter_rows"):
            oqo_rors_to_ids(f.value.filter_rows)
        elif isinstance(getattr(f, "value", None), str):
            try:
                f.value = rors_to_ids(f.column_id, f.value)
            except APIQueryParamsError:
                pass
