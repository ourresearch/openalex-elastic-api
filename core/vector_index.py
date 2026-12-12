"""
Two-phase semantic search using dedicated vector index.

Phase 1: kNN on settings.WORKS_VECTOR_INDEX (lightweight: 8 shards, 14 filter fields)
Phase 2: fetch full docs from settings.WORKS_INDEX (re-applying the filters there), merge scores,
citation rescore

This replaces single-index kNN on the main works index (72 shards, HNSW can't stay warm).
"""

import logging
import math
from collections import OrderedDict

from elasticsearch.exceptions import ConnectionTimeout
from elasticsearch_dsl import Search, connections

import settings
from core.exceptions import APIQueryParamsError, SemanticSearchBusyError
from core.default_view import HIDDEN_PIECES_KEY, HIDDEN_PULLED_KEY
from core.filter import filter_records
from core.semantic_search import embed_query, VECTOR_FIELD
from core.merged_ids import with_winners
from core.utils import strict_openalex_id
from core.validate import validate_semantic_view

logger = logging.getLogger(__name__)

# Maps API filter param names to vector index field names.
# These are the only filters supported for semantic search.
#
# DISABLED FILTERS (data exists in index but excluded for performance):
#   "authorships.institutions.country_code" → "country_codes"
#       Matches millions of docs; kNN pre-filter scan across 96 segments/shard
#       takes 15-20s, which ties up a Heroku dyno and blocks other requests.
#   "cited_by_count" → "cited_by_count"
#       Range queries (e.g. >100) match millions of docs; same timeout issue.
#       Exact match works but is rarely useful. Disabled for consistency.
FILTER_FIELD_MAP = {
    "publication_year": "publication_year",
    "type": "type",
    "is_oa": "is_oa",
    "open_access.is_oa": "is_oa",
    "language": "language",
    "authorships.author.id": "author_ids",
    "author.id": "author_ids",
    "authorships.institutions.id": "institution_ids",
    "institution.id": "institution_ids",
    "institutions.id": "institution_ids",
    # Lineage is what the GUI's Institution chip emits (semantic mode included —
    # it's the only institution facet the GUI has). The vector index has no
    # lineage field, so this is served as DIRECT affiliation (descendant
    # institutions aren't matched). A subset beats the 400 it used to be (#862).
    "authorships.institutions.lineage": "institution_ids",
    # "authorships.institutions.country_code": "country_codes",  # DISABLED: broad filter, 15-20s kNN timeout
    "is_retracted": "is_retracted",
    "primary_location.source.id": "source_id",
    # "cited_by_count": "cited_by_count",  # DISABLED: range queries too slow for kNN pre-filter
    "funders.id": "funder_ids",
    "has_fulltext": "has_fulltext",
    "has_abstract": "has_abstract",
    "primary_location.license": "license_id",
}

SUPPORTED_VECTOR_FILTERS = set(FILTER_FIELD_MAP.keys())

# Fields that are boolean in the vector index
_BOOLEAN_FIELDS = {"is_oa", "open_access.is_oa", "is_retracted", "has_fulltext", "has_abstract"}

# Fields that support range queries (integer)
# NOTE: cited_by_count removed — range queries on broad fields cause kNN timeouts
_RANGE_FIELDS = {"publication_year"}

# Fields that contain OpenAlex IDs (need normalization to full URLs)
_ID_FIELDS = {
    "authorships.author.id", "author.id",
    "authorships.institutions.id", "institution.id", "institutions.id",
    "authorships.institutions.lineage",
    "primary_location.source.id", "funders.id",
}

# Non-ID keyword fields where values must be lowercased to match indexed data.
# (In works-v32, the .lower subfield handles case-insensitivity automatically;
# the vector index stores lowercase values and uses plain keyword type.)
# NOTE: country_code removed — disabled as a supported filter
_LOWERCASE_FIELDS = {"type", "language"}

# Fields that store license values as full URLs (e.g., "https://openalex.org/licenses/cc-by")
_LICENSE_FIELDS = {"primary_location.license"}

# Filter keys that are search operations (incompatible with semantic search)
_SEARCH_FILTER_KEYS = {
    "abstract.search", "default.search", "display_name.search",
    "fulltext.search", "keyword.search", "raw_affiliation_strings.search",
    "raw_affiliation_strings.search.exact", "raw_author_name.search", "text.search", "title.search",
    "title_and_abstract.search", "title_abstract_keywords.search",
}


# Max results for semantic search (kNN returns at most this many candidates)
MAX_SEMANTIC_RESULTS = 50


def validate_vector_filters(params):
    """Check that all filter params are supported on the vector index.

    Raises APIQueryParamsError if any unsupported filter is found, or if
    search-type filters are combined with semantic search.
    """
    if not params.get("filters"):
        return

    for f in params["filters"]:
        for key in f:
            if key in _SEARCH_FILTER_KEYS or key.endswith(".search"):
                raise APIQueryParamsError(
                    f"Cannot combine search.semantic with filter={key}. "
                    "Use only one search method per request."
                )
            if key not in SUPPORTED_VECTOR_FILTERS:
                supported_list = ", ".join(sorted(SUPPORTED_VECTOR_FILTERS))
                raise APIQueryParamsError(
                    f"Filter '{key}' is not supported with semantic search. "
                    f"Supported filters: {supported_list}"
                )


def build_vector_filter(params):
    """Build ES filter dict from params for kNN pre-filtering on the vector index.

    Returns None if no filters, otherwise a bool/must filter dict.
    Handles:
    - Boolean fields: term query with true/false
    - Range fields: range query with gt/gte/lt/lte operators or exact match
    - Keyword fields: term query (single value) or terms query (pipe-separated OR)
    - Negation: !value → must_not
    """
    if not params.get("filters"):
        return None

    must = []
    must_not = []

    for filter_dict in params["filters"]:
        for key, value in filter_dict.items():
            if key not in FILTER_FIELD_MAP:
                continue

            field_name = FILTER_FIELD_MAP[key]

            # Handle negation
            negate = False
            if isinstance(value, str) and value.startswith("!"):
                negate = True
                value = value[1:]

            clause = _build_single_filter(key, field_name, value)
            if clause:
                if negate:
                    must_not.append(clause)
                else:
                    must.append(clause)

    if not must and not must_not:
        return None

    bool_query = {}
    if must:
        bool_query["must"] = must
    if must_not:
        bool_query["must_not"] = must_not

    return {"bool": bool_query}


def _full_id(value):
    """The URL form of an OpenAlex ID filter value; a value that isn't an ID passes as typed. An ID with text after it
    is a 400, as on the other filter paths (oxjob #2075)."""
    short_id = strict_openalex_id(value)
    return f"https://openalex.org/{short_id}" if short_id else value


def _build_single_filter(key, field_name, value):
    """Build a single ES filter clause for one key-value pair."""
    if key in _BOOLEAN_FIELDS:
        bool_val = str(value).lower() in ("true", "1", "yes")
        return {"term": {field_name: bool_val}}

    if key in _RANGE_FIELDS:
        return _build_range_filter(key, field_name, value)

    # Keyword fields — handle OR (pipe-separated) values
    # Normalize OpenAlex IDs to full URLs (e.g., "S1980519" → "https://openalex.org/S1980519")
    # Normalize license values to full URLs (e.g., "cc-by" → "https://openalex.org/licenses/cc-by")
    # Lowercase non-ID keyword fields to match indexed data (vector index has no .lower subfield)
    if "|" in str(value):
        values = [v.strip() for v in str(value).split("|") if v.strip()]
        if key in _ID_FIELDS:
            values = with_winners([_full_id(v) for v in values])  # oxjob #1124
        elif key in _LICENSE_FIELDS:
            values = [_normalize_license(v) for v in values]
        elif key in _LOWERCASE_FIELDS:
            values = [v.lower() for v in values]
        return {"terms": {field_name: values}}

    str_value = str(value)
    if key in _ID_FIELDS:
        ids = with_winners([_full_id(str_value)])  # oxjob #1124
        if len(ids) > 1:
            return {"terms": {field_name: ids}}
        str_value = ids[0]
    elif key in _LICENSE_FIELDS:
        str_value = _normalize_license(str_value)
    elif key in _LOWERCASE_FIELDS:
        str_value = str_value.lower()
    return {"term": {field_name: str_value}}


def _build_range_filter(key, field_name, value):
    """Build a filter clause for an integer range field (e.g. publication_year).

    Speaks the same grammar as the classic ``RangeField.build_query``
    (core/fields.py), so every value the URL renderer / GUI Year chip can emit
    works on the vector path too (oxjob #862 — ``2025-`` from the "Since 2025"
    chip used to hit ``int('')`` and 500):

        >N  <N  >=N  <=N   strict / inclusive bounds
        N-                 gte N   (open-ended; what "Since N" emits)
        -N                 lte N
        A-B                gte A and lte B
        N                  exact match
        null               field missing
        a|b|c              OR of any of the above (bool.should)

    Negation (``!``) is stripped by ``build_vector_filter`` before we get here
    and applied as ``must_not`` around the whole clause, matching classic
    ``NOT (a or b)`` semantics. Unparseable input raises APIQueryParamsError
    (a 400) instead of leaking a ValueError (a 500).
    """
    value = str(value).strip()
    if "|" in value:
        clauses = [
            _build_single_range_clause(key, field_name, v.strip())
            for v in value.split("|")
            if v.strip()
        ]
        if not clauses:
            raise _range_error(key, value)
        if len(clauses) == 1:
            return clauses[0]
        return {"bool": {"should": clauses, "minimum_should_match": 1}}
    return _build_single_range_clause(key, field_name, value)


def _build_single_range_clause(key, field_name, value):
    """One pipe-free range term → ES clause. See _build_range_filter for grammar."""
    if value == "null":
        return {"bool": {"must_not": [{"exists": {"field": field_name}}]}}
    if value.startswith(">="):
        return {"range": {field_name: {"gte": _range_int(key, value, value[2:])}}}
    if value.startswith("<="):
        return {"range": {field_name: {"lte": _range_int(key, value, value[2:])}}}
    if value.startswith(">"):
        return {"range": {field_name: {"gt": _range_int(key, value, value[1:])}}}
    if value.startswith("<"):
        return {"range": {field_name: {"lt": _range_int(key, value, value[1:])}}}
    if value.startswith("-"):
        return {"range": {field_name: {"lte": _range_int(key, value, value[1:])}}}
    if value.endswith("-"):
        return {"range": {field_name: {"gte": _range_int(key, value, value[:-1])}}}
    if "-" in value:
        left, right = value.split("-", 1)
        return {
            "range": {
                field_name: {
                    "gte": _range_int(key, value, left),
                    "lte": _range_int(key, value, right),
                }
            }
        }
    return {"term": {field_name: _range_int(key, value, value)}}


def _range_int(key, whole_value, raw):
    """Parse one numeric piece of a range value; 400 (not 500) on garbage."""
    raw = raw.strip()
    try:
        return int(raw)
    except ValueError:
        try:
            return int(float(raw))
        except ValueError:
            raise _range_error(key, whole_value)


def _range_error(key, value):
    return APIQueryParamsError(
        f"Value for filter {key} must be a number (2020), a range (2020-2024, "
        f"2020-, -2024), or a comparison (>2020, <2024, >=2020, <=2024), "
        f"optionally OR'd with |. Problem value: {value}"
    )


def _normalize_license(value):
    """Normalize license value to full OpenAlex URL if needed."""
    if value.startswith("https://"):
        return value
    return f"https://openalex.org/licenses/{value}"


# oxjob #1433: kNN pre-filtered on a broad attribute (type, has_abstract, a year range...) takes 15-50 s on the
# disk-bound vector cluster (filtered HNSW reads 10-60x more vectors) and the proxy 504s at 9 s: 39% of filtered
# semantic requests timed out vs 1-2% unfiltered. So filters without an id clause run as an unfiltered kNN over the
# 1,000 nearest works, filtered afterwards: on 29 real queries 1.1 s median (3.3 s max) vs 14.9 s, and 98% of
# the best 25 hits vs 90% for the pre-filter. Id filters (author, source, institution, funder) stay pre-filtered:
# they match few works, so the pre-filter is an exact scan and fast. A single year (3-5% of works) often leaves fewer
# than 50 in the 1,000 nearest, so a second pool of 5,000 comes before the pre-filter: on the real queries that fell
# back it filled all 50 in 0.4-4 s vs 6-13 s pre-filtered. A pool 5x bigger keeps about 5x the matches, so it is only
# tried when the smaller one kept at least k/5; rarer filters (e.g. language:ja) go straight to the pre-filter.
POST_FILTER_POOLS = (1000, 5000)


def _has_id_filter(params):
    return any(key in _ID_FIELDS for f in (params.get("filters") or []) for key in f)


# oxjob #1649: the vector index holds core and xpac works alike (99.9% of a random xpac sample is in it) and has no
# is_xpac field, so the corpus (corpus=core is the /works default) is checked on the works index for a wider pool of
# nearest works. On 30 test queries ~20% of today's top 50 was xpac (28 of 30 had at most 19), so the 100 nearest
# hold 50 core works for nearly all of them, at today's num_candidates (300); the 1,000 nearest held 50 for all 30.
# Single-query kNN latency is flat across k (cold: 730 / 718 / 626 ms median at k = 50 / 300 / 1,000), but the
# vector cluster is disk-bound and runs near saturation, so the first pass keeps today's candidate count. The
# works-index check costs ~150 ms per 1,000 ids.
CORPUS_POOLS = (100, 1000)


def _pop_corpus_clause(params):
    """Take the is_xpac filters (the corpus, incl. the /works default is_xpac:false) out of params["filters"] and
    return the works-index query /works builds for them, or None when there are none."""
    filters = params.get("filters") or []
    # with the works default view's hidden pieces (oxjob #2065): the vector index has no parent fields either;
    # nor is_pulled (oxjob #2264), so a filter on it, and the default view's hidden pulled works, are checked on the
    # works index too
    corpus = [f for f in filters if "is_xpac" in f or HIDDEN_PIECES_KEY in f or "is_pulled" in f
              or "has_ai_disclosure" in f  # oxjob #2788
              or HIDDEN_PULLED_KEY in f]
    if not corpus:
        return None
    params["filters"] = [f for f in filters if f not in corpus]
    from works.fields import fields_dict  # here, not at the top: importing works.fields at load time is circular
    return filter_records(fields_dict, corpus, Search()).to_dict()["query"]


def _ids_query(ids, works_filter):
    return {"bool": {"filter": [{"ids": {"values": ids}}, works_filter]}}


def _passing(vector_results, works_filter, connection):
    """The vector results whose current works-index record passes works_filter, in their order."""
    if not vector_results:
        return []
    response = connections.get_connection(connection).search(index=settings.WORKS_INDEX, body={
        "query": _ids_query([r[0] for r in vector_results], works_filter),
        "_source": False,
        "size": len(vector_results),
    })
    passing = {h["_id"] for h in response["hits"]["hits"]}
    return [r for r in vector_results if r[0] in passing]


def _works_filter(filter_dict, corpus_clause):
    """The request's filters in works-index field names, the corpus clause included."""
    works_filter = _translate_filter_for_works(filter_dict)
    if corpus_clause is None:
        return works_filter
    works_filter = works_filter or {"bool": {}}
    works_filter["bool"].setdefault("must", []).append(corpus_clause)
    return works_filter


def _nearest(query_vector, filter_dict, id_filter, k, recheck, connection):
    """The k nearest works that pass the request's filters.

    Broad filters without an id clause run over a pool of nearest works, then the bigger pool, before falling back
    to the pre-filtered kNN (oxjob #1433); id filters are pre-filtered. recheck (the works-index filter, set when a
    corpus applies: only the works index knows it) is applied to every pass, and each pass is judged on the works
    that pass it, so a corpus never pushes a search onto the slow pre-filter path it would otherwise have avoided.
    """
    found = {}  # with recheck: every passing work any pass found, so a later pass never returns fewer

    def keep(results):
        if not recheck:
            return results[:k]
        for r in _passing(results, recheck, connection):
            found.setdefault(r[0], r)
        return sorted(found.values(), key=lambda r: r[1], reverse=True)[:k]

    if filter_dict and not id_filter:
        for i, pool in enumerate(POST_FILTER_POOLS):
            size = min(pool, CORPUS_POOLS[-1]) if recheck else k
            results, complete = execute_vector_search(query_vector, filter_dict, k=size, post_filter_pool=pool)
            kept = keep(results)
            if len(kept) >= k or (complete and len(results) < size):
                return kept
            bigger = POST_FILTER_POOLS[i + 1] if i + 1 < len(POST_FILTER_POOLS) else None
            if not bigger or len(kept) * bigger / pool < k:
                break
    if filter_dict:
        # shortcut: the filtered kNN stays at k, so a corpus can leave it short of k: on bbq_disk it takes 4.5 s
        # median at k=300 vs 0.4 s at k=50 (an institution with 972K works, #1649). Only the exact path, whose cost
        # doesn't depend on its size, widens. The lasting fix is an is_xpac field in the vector index.
        return keep(execute_vector_search(query_vector, filter_dict, k=k,
                                          num_candidates=max(k * 2, 75, settings.VECTOR_NUM_CANDIDATES),
                                          exact_size=CORPUS_POOLS[-1] if recheck else None))
    for size in (CORPUS_POOLS if recheck else (k,)):
        results = execute_vector_search(query_vector, None, k=size,
                                        num_candidates=max(size * 2, 75, settings.VECTOR_NUM_CANDIDATES))
        kept = keep(results)
        if len(kept) >= k or len(results) < size:
            break
    return kept


def execute_vector_search(query_vector, filter_dict, k=50, num_candidates=75, post_filter_pool=None, exact_size=None):
    """Run kNN search on settings.WORKS_VECTOR_INDEX.

    Returns list of (work_id, score, cited_by_count) tuples sorted by score descending. With post_filter_pool=N,
    filter_dict is applied to the N nearest works instead of inside the kNN, and the return is (results, complete):
    complete is False when that pool was full but kept fewer than k works, i.e. more matches may lie further out.
    exact_size: how many works the exact path (a restrictive pre-filter scored by script_score) returns; default k.
    """
    es = connections.get_connection("vector")

    knn_body = {
        "field": VECTOR_FIELD,
        "query_vector": query_vector,
        "k": k,
        "num_candidates": num_candidates,
        "similarity": 0.5,
    }
    body = {
        "knn": knn_body,
        "_source": False,
        "fields": ["cited_by_count"],
        "size": k,
    }
    if filter_dict and post_filter_pool:
        knn_body["k"] = knn_body["num_candidates"] = post_filter_pool
        body["post_filter"] = filter_dict
        body["aggs"] = {"pool": {"value_count": {"field": "id"}}}  # aggs see the kNN pool before post_filter
    elif filter_dict:
        knn_body["filter"] = filter_dict
        if settings.VECTOR_PREFILTER_VISIT_PERCENTAGE:
            knn_body["visit_percentage"] = settings.VECTOR_PREFILTER_VISIT_PERCENTAGE
        exact_max = settings.VECTOR_EXACT_MAX_MATCHES
        if exact_max:
            # bbq_disk (IVF) walks thousands of whole clusters to find the few matches of a restrictive filter
            # (an institution + a year: ~16 s), so score those matches exactly instead (oxjob #1433 Fix 4).
            count = es.search(index=settings.WORKS_VECTOR_INDEX, body={
                "query": {"bool": {"filter": filter_dict}}, "size": 0, "track_total_hits": exact_max + 1})
            if count["hits"]["total"]["value"] <= exact_max:
                body.pop("knn")
                body["size"] = exact_size or k
                body["query"] = {"script_score": {
                    "query": {"bool": {"filter": filter_dict}},
                    # kNN's cosine _score is (1 + cos) / 2, and its similarity floor 0.5 is cos >= 0.5
                    "script": {"source": "(1.0 + cosineSimilarity(params.q, '%s')) / 2.0" % VECTOR_FIELD,
                               "params": {"q": query_vector}},
                    "min_score": (1.0 + knn_body["similarity"]) / 2.0,
                }}

    response = es.search(index=settings.WORKS_VECTOR_INDEX, body=body)

    results = []
    for hit in response["hits"]["hits"]:
        work_id = hit["_id"]
        score = hit["_score"]
        cited_by = 0
        if "fields" in hit and "cited_by_count" in hit["fields"]:
            cited_by = hit["fields"]["cited_by_count"][0] or 0
        results.append((work_id, score, cited_by))

    if post_filter_pool:
        pool_size = response.get("aggregations", {}).get("pool", {}).get("value", 0)
        return results, len(results) >= k or pool_size < post_filter_pool
    return results


# Maps vector index field names to works-v33 field names (only where they differ).
# Vector index uses flat field names; works-v33 uses nested paths and .lower subfields.
_VECTOR_TO_WORKS_FIELD = {
    "is_oa": "open_access.is_oa",
    "source_id": "primary_location.source.id",
    "author_ids": "authorships.author.id",
    "institution_ids": "authorships.institutions.id",
    "funder_ids": "funders.id",
    # The vector index stores the license URL (https://openalex.org/licenses/cc-by); works-v34 keeps the
    # URL in license_id and the bare slug in license.
    "license_id": "primary_location.license_id.keyword",
    "type": "type.lower",
    "language": "language.lower",
}


def _translate_filter_for_works(filter_dict):
    """Translate a vector-index filter dict to use works-v33 field names."""
    if not filter_dict:
        return None

    def _translate_clause(clause):
        for query_type in ("term", "terms", "range"):
            if query_type in clause:
                field = next(iter(clause[query_type]))
                new_field = _VECTOR_TO_WORKS_FIELD.get(field, field)
                return {query_type: {new_field: clause[query_type][field]}}
        if "exists" in clause:
            field = clause["exists"]["field"]
            return {"exists": {"field": _VECTOR_TO_WORKS_FIELD.get(field, field)}}
        if "bool" in clause:
            # Range ORs (bool.should) and `null` (bool.must_not exists) nest one level down.
            return {"bool": {
                k: [_translate_clause(c) for c in v] if isinstance(v, list) else v
                for k, v in clause["bool"].items()
            }}
        return clause

    result = {"bool": {}}
    for key in ("must", "must_not"):
        if key in filter_dict.get("bool", {}):
            result["bool"][key] = [
                _translate_clause(c) for c in filter_dict["bool"][key]
            ]
    return result if result["bool"] else None


def _text_boost_search(query_text, k=20, connection="walden", works_filter=None):
    """Fetch top-cited works matching query text from works-v33.

    Used to inject highly cited candidates into the kNN pool for short queries,
    where embedding geometry bias causes generic low-citation works to dominate.
    works_filter: the request's filters in works-index field names (`_works_filter`).

    Returns list of (work_id, synthetic_knn_score, cited_by_count) tuples.
    """
    es = connections.get_connection(connection)

    match_query = {
        "match": {
            "display_name": {
                "query": query_text,
                "operator": "and",
            }
        }
    }

    if works_filter:
        query = {
            "bool": {
                "must": [match_query],
                "filter": [works_filter],
            }
        }
    else:
        query = match_query

    body = {
        "query": query,
        "sort": [{"cited_by_count": {"order": "desc"}}],
        "_source": False,
        "fields": ["cited_by_count"],
        "size": k,
    }

    response = es.search(index=settings.WORKS_INDEX, body=body)

    results = []
    for hit in response["hits"]["hits"]:
        work_id = hit["_id"]
        cited_by = 0
        if "fields" in hit and "cited_by_count" in hit["fields"]:
            cited_by = hit["fields"]["cited_by_count"][0] or 0
        # Placeholder score — caller overrides with median kNN score
        results.append((work_id, 0.0, cited_by))

    return results


def hydrate_results(vector_results, connection="walden", works_filter=None):
    """Fetch full work docs from works-v34, merge scores.

    Args:
        vector_results: list of (work_id, knn_score, cited_by_count) tuples
        connection: ES connection name
        works_filter: the request's filters in works-v34 field names
            (`_translate_filter_for_works`); hits whose current record fails them are dropped

    Returns:
        List of ES hit-like dicts with _source and injected meta.score
    """
    if not vector_results:
        return []

    es = connections.get_connection(connection)
    work_ids = [r[0] for r in vector_results]

    # Build score map with citation rescore.
    #
    # We use a saturation function with a relevance gate to combine kNN
    # similarity with citation count. The goal: citations should act as a
    # tiebreaker among similarly-relevant results, not override relevance.
    #
    # Formula:
    #   citation_signal = cited_by / (cited_by + PIVOT)        — bounded 0..1 (saturation)
    #   relevance_strength = (knn - FLOOR) / (1 - FLOOR)       — 0 at threshold, 1 at perfect match
    #   citation_factor = 1 + MAX_BOOST * relevance_strength * citation_signal
    #   final_score = knn_score * citation_factor
    #
    # Why saturation (not log):
    #   log(cited_by) is unbounded and steep at low values — a 45-cite paper
    #   gets a 4.8x boost, enough to outrank a more-relevant 5-cite paper.
    #   Saturation is bounded (max boost = 1 + MAX_BOOST) and flattens out,
    #   so 10K cites isn't much different from 1K.
    #
    # Why relevance-gated:
    #   Without the gate, a low-relevance/high-citation result can leapfrog a
    #   high-relevance/low-citation one. The gate scales citation influence by
    #   how far above the similarity floor the kNN score is. A result barely
    #   above threshold gets almost no citation boost regardless of cite count.
    #
    # Tuning (all env vars, no deploy needed):
    #   CITATION_PIVOT (default 100) — citation count that gives 50% of max boost.
    #       Lower = citations matter sooner. Higher = only blockbuster papers get boosted.
    #   CITATION_MAX_BOOST (default 0.5) — max multiplicative boost from citations.
    #       0.5 means a maximally-cited, maximally-relevant paper scores 1.5x its kNN score.
    #   CITATION_KNN_FLOOR (default 0.5) — kNN similarity threshold (matches ES kNN similarity param).
    #       Results at this score get zero citation boost.
    #
    # Previous formula was: `knn_score * (1 + ln(cited_by))` with a 0.5x penalty
    # for uncited works. That gave a 45-cite paper a 9.6x advantage over uncited,
    # causing ranking failures like chess papers outranking boxing papers.
    pivot = settings.CITATION_PIVOT
    max_boost = settings.CITATION_MAX_BOOST
    knn_floor = settings.CITATION_KNN_FLOOR

    score_map = {}
    for work_id, knn_score, cited_by in vector_results:
        citation_signal = cited_by / (cited_by + pivot) if cited_by > 0 else 0.0
        relevance_strength = max(0.0, min(1.0, (knn_score - knn_floor) / (1.0 - knn_floor)))
        citation_factor = 1.0 + max_boost * relevance_strength * citation_signal
        score_map[work_id] = knn_score * citation_factor

    source_excludes = ["abstract", "embeddings", "fulltext", "authorships_full", "locations_full", "vector_embedding"]
    if works_filter:
        # The vector index's filter fields are written when a work's text is embedded and are not
        # refreshed when its metadata changes (the 2026-09-27 affiliation swap left ~10% of works with
        # stale institution_ids there; oxjob #1433). So the kNN pre-filter can admit a work whose
        # current record no longer matches: re-check the filter on works-v34 while fetching.
        response = es.search(
            index=settings.WORKS_INDEX,
            body={
                "query": _ids_query(work_ids, works_filter),
                "size": len(work_ids),
                "_source": {"excludes": source_excludes},
            },
        )
        docs = [{"_id": h["_id"], "_source": h["_source"], "found": True} for h in response["hits"]["hits"]]
    else:
        docs = es.mget(
            index=settings.WORKS_INDEX,
            body={"ids": work_ids},
            _source_excludes=source_excludes,
        )["docs"]

    # Build hit objects that work with WorksSchema serialization
    hits = []
    for doc in docs:
        if not doc.get("found"):
            continue
        hit = doc["_source"]
        hit["_id"] = doc["_id"]
        hit["_score"] = score_map.get(doc["_id"], 0)
        hits.append(hit)

    # Sort by rescored score (descending)
    hits.sort(key=lambda h: h.get("_score", 0), reverse=True)

    return hits


def vector_semantic_search(params, index_name, connection):
    """Execute two-phase semantic search and return formatted result.

    This is the main entry point, called from shared_view when USE_VECTOR_INDEX
    is enabled and the search type is semantic.
    """
    # Reject group_by with semantic search on vector index
    if params.get("group_by") or params.get("group_bys"):
        raise APIQueryParamsError(
            "group_by is not supported with semantic search. "
            "Use group_by with regular search instead."
        )

    # Reject cursor pagination (not supported for semantic search)
    if params.get("cursor"):
        raise APIQueryParamsError(
            "Cursor pagination is not supported with semantic search. "
            "Use page/per_page pagination instead (max 50 results)."
        )

    # Sort and sample can't be honored (oxjob #2003): refuse them rather than drop them.
    validate_semantic_view(params)

    # Cap per_page for semantic search
    per_page = params.get("per_page", 25) or 25
    if per_page > MAX_SEMANTIC_RESULTS:
        raise APIQueryParamsError(
            f"per_page cannot exceed {MAX_SEMANTIC_RESULTS} for semantic search. "
            f"Received per_page={per_page}."
        )

    # The corpus (is_xpac, incl. the /works default is_xpac:false) is checked on the works index, not the vector
    # index, which holds both corpora and has no is_xpac field (oxjob #1649).
    corpus_clause = _pop_corpus_clause(params)

    # Validate filters
    validate_vector_filters(params)

    import time
    t0 = time.time()

    try:
        # Embed query
        query_vector = embed_query(params["search"])

        # Build filter
        filter_dict = build_vector_filter(params)
    except Exception:
        import traceback; print(f"VECTOR_ERR embed/filter: {traceback.format_exc()}", flush=True)
        raise

    # Execute kNN on vector index
    works_filter = _works_filter(filter_dict, corpus_clause)
    # With a corpus every kNN pass is checked against works_filter (vector and text-boost hits alike pass it), so
    # hydration doesn't check it again.
    recheck = works_filter if corpus_clause else None
    try:
        vector_results = _nearest(query_vector, filter_dict, _has_id_filter(params), MAX_SEMANTIC_RESULTS, recheck,
                                  connection)
    except Exception as e:
        import traceback; print(f"VECTOR_ERR kNN filter={filter_dict}: {type(e).__name__}: {e}", flush=True)
        if isinstance(e, ConnectionTimeout):
            # oxjob #1433: the vector cluster didn't answer within the 7 s client timeout (app.py); say so with a 503.
            raise SemanticSearchBusyError(
                "Semantic search is under heavy load and this search didn't finish in time. Please retry in a minute."
            ) from e
        raise

    # Text-boost injection for short queries (≤ 3 words).
    # Injects highly-cited boolean-match results into the kNN pool so that
    # landmark papers aren't drowned out by low-citation embedding neighbors.
    # We assign them the median kNN score so they start competitive and the
    # citation rescorer can push highly-cited ones to the top.
    if settings.SEMANTIC_TEXT_BOOST and len(params["search"].split()) <= 3:
        try:
            text_boost_results = _text_boost_search(params["search"], k=20, connection=connection,
                                                    works_filter=works_filter)

            # Use median kNN score so text-boost results aren't buried
            knn_scores = sorted([r[1] for r in vector_results], reverse=True)
            median_knn_score = knn_scores[len(knn_scores) // 2] if knn_scores else 0.55

            existing_ids = {r[0] for r in vector_results}
            for work_id, _, cited_by in text_boost_results:
                if work_id not in existing_ids:
                    vector_results.append((work_id, median_knn_score, cited_by))
                    existing_ids.add(work_id)
        except Exception:
            import traceback; print(f"VECTOR_ERR text_boost: {traceback.format_exc()}", flush=True)
            # Non-fatal: continue with kNN results only

    # Hydrate full docs from works-v34, re-applying the filters to the current records
    try:
        hits = hydrate_results(vector_results, connection, works_filter=None if recheck else works_filter)
    except Exception as e:
        import traceback; print(f"VECTOR_ERR hydrate: {type(e).__name__}: {e}", flush=True)
        raise

    db_response_time_ms = int((time.time() - t0) * 1000)

    # Paginate
    page = params.get("page", 1) or 1
    start = (page - 1) * per_page
    end = start + per_page
    page_hits = hits[start:end]

    # Convert raw dicts to hit-like objects for WorksSchema
    from elasticsearch_dsl.utils import AttrDict
    result_objects = []
    for hit in page_hits:
        score = hit.pop("_score", 0)
        obj = AttrDict(hit)
        obj.meta = AttrDict({"score": score, "id": hit.get("_id", hit.get("id", ""))})
        result_objects.append(obj)

    # Build response in same format as shared_view
    result = OrderedDict()
    result["meta"] = {
        "count": len(hits),
        "db_response_time_ms": db_response_time_ms,
        "page": page,
        "per_page": per_page,
        "groups_count": None,
    }
    result["group_by"] = []
    result["results"] = result_objects

    return result
