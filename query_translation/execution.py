"""OQO / OQL **execution** engine for the root query surface (#306, #372 Phase 3).

This module HITS ELASTICSEARCH. It is the back end of the *execution* routes that
live at the application root in `works/views.py`:

    GET  /?oql=<oql>          POST /  {"oql": "..."}
    GET  /?oqo=<oqo-json>     POST /  {"oqo": {...}}

`works/views.py` lazily imports the public `execute_*` wrappers below and calls
them; nothing here registers a route of its own.

NOT to be confused with the **translation** resource in `query_translation/views.py`
(`GET /query/{oxurl|oql|oqo}/<q>`), which only parses + renders the query into all
formats and NEVER touches ES. Execution was split out of `views.py` (oxjob #384) so
the translation module no longer cohabits with the ES-executing machinery — a
recurring source of "does /query run the query?" confusion.
"""
from functools import partial
import importlib
from typing import Optional
import json
from dataclasses import replace

from elasticsearch_dsl import Q, Search
from flask import jsonify, request

import settings
from core.cursor import handle_cursor
from core.search_variants import follow_cursor
from core.exceptions import APIError, APIQueryParamsError
from core.paginate import get_per_page
from core.preference import (
    PREFERENCE_SEARCH_FILTERS,
    clean_preference,
    combine_preferences,
    paged_list_key,
    pin_paged_list,
)
from core.shared_view import (
    add_semantic_search,
    apply_grouping,
    apply_sorting,
    execute_search,
    format_response,
    set_source,
)
from core.utils import get_data_version_connection, map_filter_params, map_sort_params
from core.default_corpus import default_corpus
from core.default_view import (HIDE_PIECES_FILTER, HIDE_PULLED_FILTER, include_parts_param,
                               include_pulled_param, lifts_hiding, names_ids, not_pulled_query, pulled_hidden,
                               visible_works_query)
from core.validate import validate_sample_view, xpac_controls
from core.vector_index import vector_semantic_search
from query_translation import analytics as analytics_mod
from query_translation.oqo import OQO, BranchFilter, LeafFilter, SortBy, canonicalize_oqo_column_ids
from query_translation.url_parser import split_metric_sort_column
from query_translation.oqo_to_es import (
    OQOTranslationError,
    filters_on_lists,
    oqo_to_search_and_filter_q,
)
from query_translation.oql_parser import OQLParseError, parse_oql_to_oqo
from query_translation.url_renderer import (
    URLRenderError,
    _extract_semantic,
    render_filters,
)
from query_translation.validator import validate_oqo, _has_search_clause

# Shared response/render helpers. `build_x_query` lives in the dependency-light
# `x_query` module (shared with `core.shared_view`, #378); `_error_response` stays
# with the translation resource. No cycle either way.
from query_translation.x_query import build_x_query
from query_translation.views import _error_response

# ---------------------------------------------------------------------------
# Entity dispatch — maps OQO `get_rows` to (fields_dict, index_name, default_sort).
#
# Kept as a function (not a static dict) so we can lazily import per-entity
# modules and pick walden vs legacy indexes based on request data version.
# ---------------------------------------------------------------------------


# get_rows -> (entity module, settings index constant). Every entity here uses
# the standard ["-works_count", "id"] default sort unless listed in
# _DEFAULT_SORT_OVERRIDES. works / authors / locations need bespoke handling
# (walden-vs-legacy index split, index constant outside settings) and stay
# spelled out in _resolve_entity.
_ENTITY_DISPATCH = {
    "institutions": ("institutions", "INSTITUTIONS_INDEX"),
    "sources": ("sources", "SOURCES_INDEX"),
    "publishers": ("publishers", "PUBLISHERS_INDEX"),
    "funders": ("funders", "FUNDERS_INDEX"),
    "topics": ("topics", "TOPICS_INDEX"),
    "keywords": ("keywords", "KEYWORDS_INDEX"),
    "concepts": ("concepts", "CONCEPTS_INDEX"),
    "sdgs": ("sdgs", "SDGS_INDEX"),
    "domains": ("domains", "DOMAINS_INDEX"),
    "fields": ("fields", "FIELDS_INDEX"),
    "subfields": ("subfields", "SUBFIELDS_INDEX"),
    "countries": ("countries", "COUNTRIES_INDEX"),
    "continents": ("continents", "CONTINENTS_INDEX"),
    "languages": ("languages", "LANGUAGES_INDEX"),
    "licenses": ("licenses", "LICENSES_INDEX"),
    "indexes": ("indexes", "INDEXES_INDEX"),
    "oa-statuses": ("oa_statuses", "OA_STATUSES_INDEX"),
    "source-lists": ("source_lists", "SOURCE_LISTS_INDEX"),
    "source-types": ("source_types", "SOURCE_TYPES_INDEX"),
    "study-designs": ("study_designs", "STUDY_DESIGNS_INDEX"),
    "contributor-roles": ("contributor_roles", "CONTRIBUTOR_ROLES_INDEX"),
    "author-types": ("author_types", "AUTHOR_TYPES_INDEX"),  # oxjob #2437
    "relationships": ("relationships", "WORK_RELATIONSHIPS_INDEX"),  # oxjob #2065
    "link-types": ("link_types", "LINK_TYPES_INDEX"),  # oxjob #2481
    "institution-types": ("institution_types", "INSTITUTION_TYPES_INDEX"),
    "work-types": ("work_types", "WORK_TYPES_INDEX"),
    "types": ("work_types", "WORK_TYPES_INDEX"),
    "awards": ("awards", "AWARDS_INDEX"),
    "clinical-trials": ("clinical_trials", "CLINICAL_TRIALS_INDEX"),   # oxjob #3262: admins only until launch
}

# get_rows -> the view module whose DEFAULT_SORT is the entity's default order, for the
# entities that don't default to most works first. Awards: newest start year first
# (oxjob #2168), one list shared with the classic /awards view, imported when the query
# runs (as the locations view is). oql_core._THINGS_DEFAULT_SORT names its first key.
_DEFAULT_SORT_OVERRIDES = {
    "awards": "awards.views",
    "clinical-trials": "clinical_trials.views",
}


def _resolve_entity(entity_type: str, connection: str):
    """Return (fields_dict, index_name, default_sort, MessageSchema) for an OQO `get_rows`.

    Raises APIQueryParamsError on unknown entity types so the caller surfaces a 400.
    """
    et = entity_type
    if et == "works":
        from works.fields import fields_dict
        from works.schemas import MessageSchema
        from settings import WORKS_INDEX

        index_name = WORKS_INDEX
        return fields_dict, index_name, [
            "-cited_by_percentile_year.max",
            "-cited_by_count",
            "id",
        ], MessageSchema
    if et == "authors":
        from authors.fields import fields_dict
        from authors.schemas import MessageSchema
        from settings import AUTHORS_INDEX_LEGACY, AUTHORS_INDEX_WALDEN

        index_name = (
            AUTHORS_INDEX_WALDEN
            if connection == "walden"
            else AUTHORS_INDEX_LEGACY
        )
        return fields_dict, index_name, ["-works_count", "id"], MessageSchema
    if et == "locations":
        # locations live only in walden; the legacy view hardcodes connection='walden'
        # and its index constant lives in the view, not settings.py. Mirror both,
        # including its locations-specific ascending default sort (#334).
        from locations.fields import fields_dict
        from locations.schemas import MessageSchema
        from locations.views import LOCATIONS_INDEX

        return fields_dict, LOCATIONS_INDEX, ["work_id", "native_id"], MessageSchema

    entry = _ENTITY_DISPATCH.get(et)
    from core.properties import ENTITY_FIELDS_MODULES
    if et in ENTITY_FIELDS_MODULES.hidden and et not in ENTITY_FIELDS_MODULES:
        entry = None   # hidden until launch, for this caller as unknown as any other name (oxjob #3262)
    if entry is None:
        raise APIQueryParamsError(
            f"OQO get_rows='{entity_type}' is not a supported entity type."
        )
    module_name, index_attr = entry
    fields_mod = importlib.import_module(f"{module_name}.fields")
    schemas_mod = importlib.import_module(f"{module_name}.schemas")
    override = _DEFAULT_SORT_OVERRIDES.get(et)
    default_sort = (importlib.import_module(override).DEFAULT_SORT if override
                    else ["-works_count", "id"])
    return (
        fields_mod.fields_dict,
        getattr(settings, index_attr),
        default_sort,
        schemas_mod.MessageSchema,
    )


# ---------------------------------------------------------------------------
# Synthetic params dict — mirrors what core/params.py:parse_params would produce
# from a URL request, so we can reuse the downstream shared_view stages
# (apply_sorting, apply_grouping, execute_search, format_response) untouched.
# ---------------------------------------------------------------------------


def _set_int_arg(request, name, default):
    raw = request.args.get(name) or request.args.get(name.replace("-", "_"))
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise APIQueryParamsError(f"Param {name} must be an integer.")


def _build_params_from_oqo(oqo: OQO, request):
    """Synthesize the params dict that shared_view stages expect, from the OQO.

    Logistics layer (#318): pagination (`per_page`/`page`/`cursor`) and the
    sample `seed` are read FROM THE OQO so the object is self-contained — the
    cacheable `/query/oqo/<json>` form then carries everything with no
    side-channel query string. For back-compat with callers that still pass them
    on the query string, the request args remain a fallback when the OQO omits
    a value (the OQO always wins when it carries one).

    `filters` is set to None because filters are applied directly via the
    pre-built Q (returned by the translator). `search`, `searches`, etc. are
    None — the OQO surface doesn't expose ?search yet; that's a deliberate
    follow-up.
    """
    sort = None
    if oqo.sort_by:
        # Rebuild the legacy ordered {column: direction} sort dict from the
        # ordered sort-key list. This is faithful to legacy
        # core/utils.py:map_sort_params: insertion order is preserved (Py3.7+
        # dict) so multi-column tiebreakers apply primary→secondary, and a
        # duplicate column collapses to its last direction (same as legacy).
        # "asc" default matches legacy for a directionless sort (#323 Pattern F1).
        # A metric-aggregate group sort (oxjob #389) carries `aggregate`; rebuild
        # the dotted pseudo-field key (`<column>.<metric>`) the legacy group_by
        # path parses (core.group_by.buckets.parse_metric_sort_key /
        # core.sort.get_sort_fields), so the OQO path orders buckets identically.
        sort = {
            (f"{s.column_id}.{s.aggregate}" if s.aggregate else s.column_id): (
                s.direction or "asc"
            )
            for s in oqo.sort_by
        }

    # Search-awareness for sorting (#323 2b/2c). `apply_sorting` decides the
    # implicit default sort and gates `relevance_score` via
    # `check_is_search_query(params["filters"], params["search"])`. The OQO path
    # applies the actual search via the pre-built Q (not params), so we signal a
    # search clause by setting params["search"] truthy when any `*.search` leaf
    # is present (incl. `default.search`, which is where a top-level `?search=`
    # lands). With a search clause + no explicit sort, legacy `apply_sorting`
    # then applies `_score, publication_date, id` for works (order parity); and
    # `relevance_score` sort maps to ES `_score` instead of 400-ing. No other
    # stage the OQO executor runs reads params["search"], so this only affects
    # sort — there is no second search application.
    has_search = _has_search_clause(oqo.filter_rows)

    # group_by flows to the shared_view stages as the legacy comma-joined string.
    # A single column → single-dim (unchanged). Multiple columns → the NESTED
    # multi-dim path (oxjob #387): apply_grouping/format_response detect the comma
    # and build/format nested buckets. This is the execution half of corpus case
    # 48 ("top topics each year") — render already worked; this makes it run.
    group_by = None
    if oqo.group_by and not oqo.runs_as_analytics:  # pipeline splits run in analytics.py
        group_by = ",".join(g.column_id for g in oqo.group_by)

    # OQO value wins; request arg is the back-compat fallback.
    cursor = oqo.cursor if oqo.cursor is not None else request.args.get("cursor")
    page = oqo.page if oqo.page is not None else _set_int_arg(request, "page", 1)
    per_page = oqo.per_page if oqo.per_page is not None else get_per_page(request)
    seed = oqo.seed if oqo.seed is not None else request.args.get("seed")

    return {
        "apc_sum": None,
        "cited_by_count_sum": None,
        "cursor": cursor,
        "format": None,
        "filters": None,
        "group_by": group_by,
        "group_bys": None,
        "page": page,
        "paged_list_key": paged_list_key(
            cursor, oqo.page or request.args.get("page"),
            replace(_echo_oqo(oqo), cursor=None, page=None, per_page=None).to_dict()),
        "per_page": per_page,
        "sample": oqo.sample,
        "seed": seed,
        "select": oqo.select,
        "q": None,
        "search": "<oqo-search>" if has_search else None,
        "search_type": None,
        "search_scope": None,
        "searches": [],
        "sort": sort,
    }


# Execution moved to the root in #372 Phase 3 (`GET /?oql=…`, `GET /?oqo=…`,
# `POST /` with `{oqo}`/`{oql}`) — oql/oqo embed the entity type, so they belong
# at the root next to `/works?filter=…`, not under `/query/...` (which is now the
# pure *translation* resource). The works-blueprint root handler
# (`works/views.py`) dispatches to the public `execute_*` wrappers below. The old
# `POST /query` and `GET /query/oqo/<path>` execute forms are removed (the GET
# path-form now translates; both had zero consumers — see #372 EXPLORE).


def execute_oqo_dict(oqo_dict, view_params=None):
    """Public entry point: execute an OQO given as a dict → Flask response.

    Response shape mirrors /works, /authors, etc.: {meta, group_by, results},
    plus a canonicalized `oqo` echo for round-trip introspection.

    `view_params` (#661 query/view split) is the dict of sibling view keys the
    POST body carried (sort/select/page/per_page/cursor); None/{} for the GET
    forms, whose siblings arrive on the query string instead.
    """
    if not isinstance(oqo_dict, dict):
        return _error_response(
            "OQO must be a JSON object.", "invalid_body", status=400
        )
    return _execute_oqo(oqo_dict, view_params=view_params)


def execute_oqo_json_string(oqo_str):
    """Public entry point: execute an OQO given as a (URL-decoded) JSON string."""
    try:
        oqo_dict = json.loads(oqo_str)
    except (ValueError, TypeError) as e:
        return _error_response(
            f"Could not parse OQO JSON: {e}", "invalid_oqo", status=400
        )
    return execute_oqo_dict(oqo_dict)


def execute_oql_string(oql_str, view_params=None):
    """Public entry point: execute an OQL string → Flask response."""
    if not oql_str or not oql_str.strip():
        return _error_response("Empty OQL query.", "invalid_oql", status=400)
    try:
        oqo = parse_oql_to_oqo(oql_str)
    except OQLParseError as e:  # surface position + context (#373)
        return _oql_parse_error_response(e)
    except Exception as e:  # any other parse failure → 400, never 500
        return _error_response(
            f"Failed to parse OQL: {e}", "parse_error", status=400
        )
    return _execute_oqo(oqo, view_params=view_params)


def _sort_column(col: str, word: str, oqo: OQO) -> str:
    """A sort key as written: a column id (`cited_by_count`), or the OQL words for a
    column (`h-index`, `citation count`) or for a calculation the query makes
    (`percent open access`, `mean FWCI`): what agents write (#1494's log: 63 of 119
    run-stage failures, oxjob #1555). Returns the column id or calculation key; an
    unknown word comes back as typed, for the validator to refuse."""
    from core.properties import get_entity_capabilities
    from query_translation import oql_lang as L
    from query_translation.oqo import result_entity
    entity = result_entity(oqo)
    caps = get_entity_capabilities(entity) or {}
    if col in caps or not word:
        return col
    text = " ".join(word.split()).lower()
    if oqo.calculate:
        from query_translation.oql_pipeline import measure_text, measure_words
        for m in oqo.calculate:   # the column label, or the older field words
            if text in (measure_words(m, "works").lower(), measure_text(m, "works").lower(),
                        m.key.lower()):
                return m.key
        if text in ("count", "works", "count of those works"):
            return "count"
    toks = L.lex(word)
    m = L.match_entity_fallback(toks, 0, entity) if entity != "works" else None
    if m is None:
        m = L.match_field(toks, 0)
    if m is not None and m[2] == len(toks):
        return L._entity_resolve_field(m[1], entity).column
    return col


def _merge_view_params(oqo: OQO, request, body_params=None) -> OQO:
    """Fold the sibling VIEW params into the OQO's internal view fields (#661).

    The query/view split: the public OQO describes WHICH ROWS only; sort, column
    projection (`select`), and pagination are *view* concerns that travel as
    siblings of the query — top-level POST-body keys (`body_params`) or classic
    query-string params (`?sort=…&select=…&page=…&per_page=…&cursor=…`), same
    syntax either way. The OQO *dataclass* keeps sort_by/select/page/per_page/
    cursor as the internal execution struct, so folding the siblings in here
    means they flow through the SAME machinery as before: `validate_oqo`
    (structured 400s on a bad column), `canonicalize_oqo_column_ids` (alias
    spellings like `is_oa`), the `select` projection in
    `_finalize_oqo_response`, and the `meta.x_query` echo — one code path, no
    downstream special-casing, semantic path included.

    Precedence: **body sibling > query-string sibling > value embedded in the
    OQO dict**. Embedded view keys are the pre-#661 shape — still accepted as a
    transition so in-flight callers (today's GUI) keep working — but a sibling
    always wins over them. (Pre-#661 the OQO won; the flip is deliberate: the
    sibling is now the documented surface.)

    `map_sort_params` raises `APIQueryParamsError` on a malformed `sort` — the
    caller wraps this so that surfaces as a clean 400, never a 500.
    """
    body = body_params or {}
    updates = {}

    raw_sort = body.get("sort")
    if raw_sort is not None and not isinstance(raw_sort, str):
        raise APIQueryParamsError(
            "Body param 'sort' must be a string like 'cited_by_count:desc[,…]'."
        )
    if raw_sort is None:
        raw_sort = request.args.get("sort")
    sort_map = map_sort_params(raw_sort)  # may raise
    if sort_map:
        # Insertion order preserved (Py3.7+ dict) → multi-column tiebreaker
        # priority survives, exactly like the legacy URL path.
        words = [p.split(":")[0].strip() for p in raw_sort.split(",")]
        sort_by = []
        for (col, direction), word in zip(sort_map.items(), words):
            # `cited_by_count.mean:desc` sorts the groups by a metric, as on the URL
            # path (it reached the validator as a column, oxjob #1513)
            metric_col, aggregate = split_metric_sort_column(col)
            if aggregate and oqo.group_by:
                sort_by.append(SortBy(metric_col, direction, aggregate))
            else:
                sort_by.append(SortBy(column_id=_sort_column(col, word, oqo), direction=direction))
        updates["sort_by"] = sort_by

    raw_select = body.get("select")
    if raw_select is None:
        raw_select = request.args.get("select")
    if raw_select is not None:
        # Classic comma-string is the canonical syntax; a JSON list of column
        # names is accepted on the POST body as a natural-JSON convenience.
        if isinstance(raw_select, str):
            cols = [c.strip() for c in raw_select.split(",") if c.strip()]
        elif isinstance(raw_select, list) and all(
            isinstance(c, str) for c in raw_select
        ):
            cols = [c.strip() for c in raw_select if c.strip()]
        else:
            raise APIQueryParamsError(
                "Param 'select' must be a comma-separated string of column "
                "names (or a JSON list of strings in a POST body)."
            )
        if cols:
            updates["select"] = cols

    # Pagination siblings. Body values are typed already (JSON); query-string
    # values go through the usual int coercion. Only explicit values are folded
    # in — defaults (page 1, per_page 25/200) stay applied at execution so
    # canonical OQOs remain minimal.
    for body_key, arg_name in (("page", "page"), ("per_page", "per-page")):
        val = body.get(body_key)
        if val is not None:
            if not isinstance(val, int) or isinstance(val, bool):
                raise APIQueryParamsError(
                    f"Body param '{body_key}' must be an integer."
                )
        else:
            val = _set_int_arg(request, arg_name, None)  # may raise
        if val is not None:
            updates[body_key] = val

    cursor = body.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise APIQueryParamsError("Body param 'cursor' must be a string.")
    if cursor is None:
        cursor = request.args.get("cursor")
    if cursor is not None:
        updates["cursor"] = cursor

    if not updates:
        return oqo

    # Re-canonicalize the merged OQO so injected sort aliases normalize to one
    # identity (idempotent for the already-canonical filter tree; `select` is
    # intentionally left uncanonicalized, matching legacy `?select=`).
    return canonicalize_oqo_column_ids(replace(oqo, **updates))


def _calculation_refusal(what):
    return f"Calculations and the new splits don't combine with {what} yet. Drop it, or run the calculation on the whole set."


def _execute_oqo(oqo_or_dict, view_params=None):
    """Shared body for the POST and GET-path-form handlers. Accepts a parsed
    OQO (the OQL path — already canonicalized at the parse boundary) or a raw
    dict (the OQO-JSON paths). `view_params` = sibling view keys from a POST
    body (#661); the GET forms pass None and rely on query-string args."""
    if isinstance(oqo_or_dict, OQO):
        oqo = oqo_or_dict
    else:
        # Parse the OQO from the raw dict. KeyError / TypeError / ValueError
        # here are surface-level shape errors — return 400, not 500.
        try:
            oqo = OQO.from_dict(oqo_or_dict)
        except (KeyError, TypeError, ValueError) as e:
            return _error_response(
                f"Could not parse OQO: {e}",
                "invalid_oqo",
                status=400,
            )

    # Fold the sibling view params (sort/select/page/per_page/cursor — POST
    # body first, then query string) into the OQO's internal view fields so
    # they're honored, validated, and echoed through the one code path (#661).
    try:
        oqo = _merge_view_params(oqo, request, view_params)
    except APIQueryParamsError as e:
        return _error_response(str(e), "invalid_params", status=400)

    # Validate the OQO against the field registry (including per-leaf operator
    # validity). Returns structured errors.
    validation = validate_oqo(oqo)
    if not validation.valid:
        return jsonify(
            {
                "oqo": oqo.to_dict(),
                "validation": validation.to_dict(),
            }
        ), 400

    # What a sample combines with, checked on the query as written before anything runs (oxjob #2033): a walk
    # answers on its own and used to drop a sample without a word (`then, sample 100 of those works; then, get
    # authors of those works; finally, summarize ...` counted the authors of every match).
    if oqo.sample and oqo.calculates:
        return _error_response(_calculation_refusal("sample"), "invalid_params", status=400)
    try:
        validate_sample_view(_build_params_from_oqo(oqo, request), door="oql-website" if _website() else "oql")
    except APIQueryParamsError as e:
        return _error_response(str(e), "invalid_params", status=400)

    # Dispatch to per-entity fields_dict + index_name + serialization schema.
    connection = get_data_version_connection(request)

    # Walks and sets defined by a whole query (oxjob #1535): resolved here into ids,
    # so the rest of this path runs a plain works query (or answers outright). The
    # echo (`meta.x_query`) stays the query as written.
    from query_translation import walk_exec
    if walk_exec.needs_walk(oqo):
        resolved = _run_walks(oqo, connection)
        if not isinstance(resolved, OQO):
            return resolved
        oqo = resolved

    try:
        fields_dict, index_name, default_sort, MessageSchema = _resolve_entity(
            oqo.get_rows, connection
        )
    except APIQueryParamsError as e:
        return _error_response(str(e), "invalid_entity", status=400)

    # Build the synthetic params dict that downstream shared_view stages expect.
    try:
        params = _build_params_from_oqo(oqo, request)
        # again on the query a set in parentheses resolved to: its plain group by is only a group by now (#2033)
        validate_sample_view(params, door="oql")  # the URL door runs it in parse_params (oxjob #2003)
        follow_cursor(params)  # a cursor page runs the query its walk started with (oxjob #4131)
    except APIQueryParamsError as e:
        return _error_response(str(e), "invalid_params", status=400)

    # Semantic (vector) search routing (oxjob #363 — follow-up to Case 30).
    # A `*.search.semantic` leaf is a two-phase kNN over the dedicated vector
    # index, NOT an ordinary `Q` match. Mirror core/shared_view.shared_view:
    # detect it and route to the vector path, feeding it the SAME params the
    # legacy URL path would. Without this an OQO carrying a semantic clause
    # silently runs a plain single-pass match (Case 30 fixed only the OQO→URL
    # render direction; OQO-native execution diverged — same class as the
    # cross-type collection fix). `_extract_semantic` (shared with the renderer)
    # raises URLRenderError for the shapes the single vector param can't carry
    # (negated / >1 / nested), so render and execute agree on what's a valid
    # semantic query.
    try:
        semantic_value, _ = _extract_semantic(oqo.filter_rows)
    except URLRenderError as e:
        return _error_response(str(e), "translation_error", status=400)
    if oqo.runs_as_analytics and (semantic_value is not None or oqo.sample):
        return _error_response(
            _calculation_refusal("semantic search" if semantic_value is not None else "sample"),
            "invalid_params", status=400)
    if analytics_mod.PRICE_ALL_OQL and not oqo.runs_as_analytics:
        # priced like the same query as a URL (Jason, 2026-10-03); refuse up front
        # when it doesn't fit (rerank counted when asked; it's charged only if it runs)
        refused = _credit_refusal(
            analytics_mod.plain_price(
                oqo, reranked=_rerank_asked() and index_name.lower().startswith("works"),
                grandfathered=_grandfathered(), website=_website()),
            "use a filter instead of a search")
        if refused is not None:
            return refused
    if semantic_value is not None:
        if not index_name.lower().startswith("works"):
            return _error_response(
                "Semantic search is only supported on works.",
                "invalid_params",
                status=400,
            )
        if _rerank_asked():
            from core import rerank
            return _error_response(rerank.SEMANTIC_REFUSAL, "invalid_params", status=400)
        return _execute_semantic_oqo(
            oqo, params, index_name, connection, fields_dict, default_sort,
            MessageSchema,
        )

    # Translate the OQO filter tree, splitting `.search` (scoring) clauses from
    # exact filters so search runs in *query* context (relevance scoring) and
    # filters in *filter* context — exactly like legacy construct_query. Applying
    # search via s.filter() would leave _score uniform and silently break
    # relevance ordering (#323). When sampling, legacy applies search via
    # s.filter(), so we pass scoring=False to keep parity.
    try:
        search_q, filter_q = oqo_to_search_and_filter_q(
            oqo, fields_dict, scoring=not oqo.sample
        )
    except OQOTranslationError as e:
        return _error_response(str(e), "translation_error", status=400)

    # Corpus selection for works-walden (#481). The OQO `corpus` field is the
    # first-class signal; map it to the is_xpac base constraint:
    #   core      → is_xpac:false (curated only — the historical default)
    #   expansion → is_xpac:true  (the expansion corpus alone)
    #   all       → no constraint (core + expansion)
    # Precedence lives in _effective_corpus (shared with the semantic path).
    extra_qs = _corpus_qs(oqo, connection)

    # Mirror the /authors works_count>0 default (authors/views.py, #287): hide
    # curation-emptied (0-works) authors unless the OQO explicitly references
    # works_count. Without this the OQO over-counts authors vs legacy (#323
    # Pattern B). Applies on every connection, matching the legacy view.
    if oqo.get_rows == "authors":
        if not _oqo_mentions_column(oqo.filter_rows, "works_count"):
            extra_qs.append(Q("range", works_count={"gt": 0}))

    # Custom group_by results (continent / version / best_open_version) are
    # computed at format time by core/group_by/custom_results.py, which rebuilds a
    # fresh Search from params["filters"]/params["search"] via search_and_filter().
    # The OQO path leaves those params unset (it applies filters/search via the
    # pre-built Qs above), so without this those sub-searches would run UNFILTERED
    # → global bucket counts (#323 Pattern G2). Stash the exact query/filter
    # contexts of the main search so the custom path can replicate them. extra_qs
    # (the is_xpac:false default) is folded into the filter list so bucket totals
    # match meta.count. Plain dict keys; legacy never sets them, so it's untouched.
    params["_oqo_search_q"] = search_q
    params["_oqo_filter_qs"] = ([filter_q] if filter_q is not None else []) + extra_qs
    if params["group_by"]:   # a group on a nested list counts within the entries these match (core.group_by.buckets)
        params["_oqo_on_lists"] = filters_on_lists(oqo, fields_dict)

    # The pipeline language's analytics (oxjob #1530): splits by listed values,
    # searches, bins or conditions, group filters, calculations. One ES request
    # (plus a lookup for group filters on a group's own fields), its own response
    # shape: group rows with measures and a summary (the whole set, each split alone).
    if oqo.runs_as_analytics:
        return _execute_analytics(oqo, index_name, connection, fields_dict,
                                  search_q, filter_q, extra_qs, params)

    def build_search(p, sq=search_q, fq=filter_q):
        s = Search(index=index_name, using=connection)
        s = set_source(index_name, s, p["select"])
        s = _set_size(p, s)
        s = _set_cursor_pagination(p, s)
        if sq is not None:
            s = s.query(sq)
        if fq is not None:
            s = s.filter(fq)
        for extra in extra_qs:
            s = s.filter(extra)
        s = _apply_search_preference(oqo, s)
        s = apply_sorting(p, fields_dict, default_sort, index_name, s)
        return pin_paged_list(s, p)

    # rerank=true (oxjob #1521), the same feature as the /works URL door (core/rerank.py):
    # a query-string `rerank=` (GET) or the POST body's `rerank` key (stashed on flask.g by
    # works/views.py). A rerank cursor ("rr.") implies it.
    from flask import g
    import settings
    from core import rerank
    rerank_value = getattr(g, "rerank_param", None)
    if rerank_value is None:
        rerank_value = request.args.get("rerank")
    if rerank_value is not None and str(rerank_value).lower() not in ("true", "false"):
        return _error_response("rerank must be true or false.", "invalid_params", status=400)
    rerank_on = index_name.lower().startswith("works") and (
        str(rerank_value).lower() == "true" or rerank.is_rerank_cursor(params.get("cursor"))
    )
    from query_translation import walk_exec
    sample = walk_exec.sample_of(oqo)
    if sample is not None:
        # its set in parentheses was too big to hold: the page answers from a sample of it (oxjob #1930)
        try:
            result = _sampled_list(oqo, sample, params, build_search, fields_dict, index_name, connection)
        except analytics_mod.AnalyticsError as e:
            return jsonify(dict(e.to_dict(), oqo=_echo_oqo(oqo).to_dict())), e.status
        if rerank_on:
            result["meta"]["reranked"] = False
        return _finalize_oqo_response(result, oqo, MessageSchema)
    if rerank_on:
        rerank_query = rerank.oqo_query_text(oqo.filter_rows)
        try:
            rerank.validate(params, index_name, query=rerank_query)
        except APIQueryParamsError as e:
            return _error_response(str(e), "invalid_params", status=400)
        got = None
        if getattr(settings, "RERANK_ENABLED", True):
            got = rerank.reranked_response(
                request, params, index_name, lambda p: build_search(p).params(timeout="5s"),
                query=rerank_query, key_extra=oqo.to_dict(),
            )
        if got is not None:
            response, meta_overrides = got
            result = format_response(response, params, index_name, fields_dict, None, connection)
            result["meta"].update(meta_overrides)
            return _finalize_oqo_response(result, oqo, MessageSchema)
        if rerank.is_rerank_cursor(params.get("cursor")):
            return _error_response(
                "This cursor came from a reranked search, and rerank is off right now. Start again with cursor=*.",
                "invalid_params", status=400,
            )

    s = Search(index=index_name, using=connection)
    s = set_source(index_name, s, params["select"])
    s = _set_size(params, s)
    s = _set_cursor_pagination(params, s)
    if search_q is not None:
        s = s.query(search_q)
    if filter_q is not None:
        s = s.filter(filter_q)
    for extra in extra_qs:
        s = s.filter(extra)
    s = _apply_search_preference(oqo, s)
    s = apply_sorting(params, fields_dict, default_sort, index_name, s)
    s = apply_grouping(params, fields_dict, s)

    # Execute + format.
    try:
        response = execute_search(s, params)
    except APIError:
        raise
    except Exception as e:  # pragma: no cover — defensive
        return _error_response(
            f"Elasticsearch error: {e}",
            "es_error",
            status=500,
        )

    result = format_response(response, params, index_name, fields_dict, s, connection)
    if rerank_on:
        result["meta"].update(reranked=False, rerank_reason=rerank.skip_reason(params))
    return _finalize_oqo_response(result, oqo, MessageSchema)


def _sampled_list(oqo: OQO, sample: dict, params, build_search, fields_dict, index_name, connection):
    """A list whose set in parentheses was too big to hold, answered from a sample of the set (oxjob #1930, step 2).
    Without the set, a list of up to walk_exec.WHOLE_CHECK_MAX works is checked whole against the set's works: exact.
    Else the count is the sample's, scaled up, and the rows are the list's own first works when the set cites enough
    of its first walk_exec.CANDIDATES (each checked), or else the first works of a thinned sample in the list's
    order."""
    from concurrent.futures import ThreadPoolExecutor
    from flask import g
    from query_translation import walk_exec
    deadline = getattr(g, "oql_deadline", None) or analytics_mod.Deadline()
    page, per_page = params["page"] or 1, params["per_page"]
    first = dict(params, page=1, cursor=None)
    sq, fq = oqo_to_search_and_filter_q(walk_exec.without_sample(oqo), fields_dict, scoring=True)

    def listed(size, total=False):
        got = build_search(first, sq, fq).source(False).extra(
            **{"from": 0, "size": size, "track_total_hits": walk_exec.WHOLE_CHECK_MAX + 1 if total else False}
        ).params(request_timeout=deadline.timeout("listing the list's first works")).execute()
        return [h.meta.id for h in got], (got.hits.total.value if total else None)

    def run(rows, p):
        return format_response(execute_search(rows, p), params, index_name, fields_dict, rows, connection)

    def page_of(hits):
        # the page's works, in the list's order (its sort, run again on just them)
        return run(build_search(first, sq, fq).filter("terms", id=hits[(page - 1) * per_page:page * per_page]), first)

    check = walk_exec.set_check(sample)   # the set cites them (cited by), or they cite it (cites)
    ids, total = listed(walk_exec.CANDIDATES, total=True)
    if total <= walk_exec.WHOLE_CHECK_MAX:
        if total > len(ids):
            ids = listed(total)[0]   # in one request: a sort with no tiebreaker could repeat or skip across two
        hits = check(connection, deadline, sample["set_query"], ids)
        result = page_of(hits)
        result["meta"]["count"] = len(hits)
        return result
    # the sample's count (its id filter in routed pieces), beside the check of the list's first works and the rows
    count_body = {"size": 0, "track_total_hits": True, "query": _base_query_for(oqo, fields_dict, connection)}
    thinned = None
    with ThreadPoolExecutor(1) as pool:
        counting = pool.submit(analytics_mod._search, index_name, connection, count_body, deadline,
                               "counting the sample")
        hits = walk_exec.cited_first(connection, deadline, sample["set_query"], ids, page * per_page, check)
        if hits is not None:
            result = page_of(hits)
        else:
            # the sample's first works in the list's order, from fewer of its ids (a sorted page of 83K ids: 2.6 s)
            thin, thinned = walk_exec.thin_sample(oqo, walk_exec.LIST_ROWS_IDS)
            sq, fq = oqo_to_search_and_filter_q(thin, fields_dict, scoring=True)
            result = run(build_search(params, sq, fq), params)
        count = counting.result()["hits"]["total"]["value"]
    walk_exec.label_list(result["meta"], sample, count, thinned)
    return result


def _run_walks(oqo: OQO, connection):
    """Resolve an OQO's walks and sets (oxjob #1535). Returns the OQO to run on the
    works path, or a finished Flask response. One deadline covers the whole query."""
    from flask import g
    from query_translation import analytics, walk_exec
    g.oql_echo_oqo = oqo
    g.oql_deadline = deadline = analytics.Deadline()
    try:
        csv_export = _format_asked() == "csv"
        kind, val = walk_exec.prepare(oqo, connection, deadline, export=oqo.cursor is not None or csv_export,
                                      slice=walk_exec.parse_slice(_param("set_slice")) if csv_export else None)
    except analytics.AnalyticsError as e:
        return jsonify(dict(e.to_dict(), oqo=oqo.to_dict())), e.status
    if kind == "oqo":
        # an export's slice sends its sums unrounded, so the slices add up exactly (oxjob #1930). shortcut: a
        # request flag read in analytics._measure_value; the root fix rounds where cells are written, not computed
        g.oql_exact_sums = walk_exec.slice_of(val) is not None
        return val
    val["meta"]["x_query"] = build_x_query(oqo, sort_operands=False, name_new_form=True)
    val["meta"]["cost_usd"] = val["meta"]["cost"]["usd"]
    response = jsonify(val)
    response.headers["X-Credits-Cost"] = str(val["meta"]["cost"]["credits"])
    return response, 200


def _echo_oqo(oqo: OQO) -> OQO:
    """The query as written, for `meta.x_query`: a walk's OQO, not the resolved one
    it ran as (oxjob #1535)."""
    from flask import g
    echo = getattr(g, "oql_echo_oqo", None) or oqo
    # include_xpac=true runs the query on all corpora (_effective_corpus); say so in the echo, or
    # running the echoed OQL back returns only the core (oxjob #3353)
    if (echo.get_rows == "works" and echo.corpus in (None, default_corpus())
            and not _oqo_mentions_column(echo.filter_rows, "is_xpac") and xpac_controls(request)[0]):
        echo = replace(echo, corpus="all")
    return echo


def _extra_qs(oqo, connection):
    """The implicit filters every executed OQO carries: the corpus (is_xpac) and the
    /authors works_count > 0 default."""
    extra = _corpus_qs(oqo, connection)
    if oqo.get_rows == "authors" and not _oqo_mentions_column(oqo.filter_rows, "works_count"):
        extra.append(Q("range", works_count={"gt": 0}))
    return extra


def _base_query_for(oqo, fields_dict, connection) -> dict:
    """The starting set as one filter-context ES query (the analytics path and its
    check; no scoring needed)."""
    _search_q, filter_q = oqo_to_search_and_filter_q(oqo, fields_dict, scoring=False)
    filters = [q for q in [filter_q] + _extra_qs(oqo, connection) if q is not None]
    return Q("bool", filter=filters).to_dict() if filters else {"match_all": {}}


def _execute_analytics(oqo, index_name, connection, fields_dict, search_q, filter_q,
                       extra_qs, params):
    """Run a pipeline-language OQO (oxjob #1530) and answer with its own shape:
    `group_by` rows with one key per measure, a `total` row, `meta.measures`."""
    from query_translation import analytics

    filters = [q for q in [search_q, filter_q] + list(extra_qs) if q is not None]
    base_query = Q("bool", filter=filters).to_dict() if filters else {"match_all": {}}
    sort = None
    if oqo.sort_by:
        s0 = oqo.sort_by[0]
        sort = (s0.column_id, s0.direction or "desc")
    # Priced from the plan (Jason, 2026-10-03).
    cost = analytics.price(oqo)
    refused = _credit_refusal(cost, "narrow it (fewer listed searches)")
    if refused is not None:
        return refused
    csv_export = _format_asked() == "csv"
    if csv_export and _table_refusal() is not None:
        return _table_refusal()
    from query_translation import walk_exec
    sliced = walk_exec.slice_of(oqo)
    if _param("set_slice") and not (csv_export and sliced):
        # never the whole answer to a caller adding up slices (oxjob #1930, step 4)
        return jsonify({"error": "invalid_slice",
                        "message": "set_slice applies to the CSV export of a query whose works are cited by a set in "
                                   "parentheses too big for one request; this one has none to slice.",
                        "fix": "Drop set_slice."}), 400
    split = _split_asked()
    if split is not None:
        refused = _split_refusal(oqo, split, csv_export)
        if refused is not None:
            return refused
        split = int(split)
    whole_oqo = oqo
    # a split of the summary on its own answers like the groups table of that split alone
    table = "groups" if split is not None else _table_asked()
    paging = False
    per_page, page = oqo.per_page, oqo.page
    if csv_export:
        from dataclasses import replace
        if split is not None:
            # one split of the summary on its own, a single split over the whole set: it pages
            # like one (oxjob #1598, step 6), priced as the query asked
            oqo = analytics.split_alone(oqo, split)
        # An export (#1550) pages through every group: with a cursor, a single split by a
        # column comes CSV_PAGE_GROUPS groups at a time in key order (follow X-Next-Cursor);
        # everything else has all its groups in one answer, so the cursor is dropped. With
        # no cursor, a single split holds its first MAX_PAGE_DEPTH groups.
        # Nested splits by columns page the same way once they pass what one answer holds
        # (oxjob #1598); within the limits they come whole, in their sort.
        paging = (table == "groups" and oqo.cursor is not None
                  and analytics.pages_by_cursor(oqo, fields_dict, index_name))
        if paging:
            if len(oqo.group_by) == 1:
                sort = None   # cursor pages go in key order
            per_page, page = analytics.CSV_PAGE_GROUPS, 1
        else:
            oqo = replace(oqo, cursor=None)
            per_page, page = analytics.MAX_PAGE_DEPTH, 1
    from flask import g
    # a walk's one deadline covers its lookups and this request (oxjob #1535); the
    # baseline (oxjob #1555) shares it too, so it never stretches the answer's budget
    deadline = getattr(g, "oql_deadline", None) or analytics.Deadline()

    run = partial(analytics.run, oqo, index_name=index_name, connection=connection, fields_dict=fields_dict,
                  per_page=per_page, page=page, sort=sort, deadline=deadline,
                  summary_only=csv_export and table == "summary")
    try:
        try:
            body = run(base_query=base_query)
        except analytics.AnalyticsError as e:
            # a page view that can't run in pieces on a set of 450K-1M cited works: once more, on a sample of the set
            # small enough to send whole (oxjob #2016), scaled and labeled below. shortcut: the first run's requests
            # are thrown away (~2 s near 1M); predicting it would copy id_split's rules (_piece_aggs)
            if not (e.sample and walk_exec.thin_set(oqo)):
                raise
            deadline.whole_refusal = None
            body = run(base_query=_base_query_for(oqo, fields_dict, connection))
    except analytics.AnalyticsError as e:
        # an export whose set must come in slices learns how many here too (#2016: a request too big to send whole)
        return jsonify(dict(e.to_dict(), oqo=_echo_oqo(whole_oqo).to_dict())), e.status
    except APIError:
        raise
    if _echo_oqo(oqo) is not oqo:
        # a walk ran as this works query (oxjob #1535): price the walk as written
        from query_translation import walk_exec
        cost = walk_exec.walk_price(_echo_oqo(oqo), body["meta"].get("es_calls"))
        body["meta"]["cost"] = cost
        sample = walk_exec.sample_of(oqo)
        if sample:
            # its set was too big to hold: the answer comes from a sample of it (oxjob #1930)
            walk_exec.scale_estimate(body, oqo, sample)
    if csv_export:
        return _csv_response(whole_oqo, body, cost, paging, split=split, sliced=sliced)
    _add_baseline(body, _echo_oqo(oqo), index_name, connection, fields_dict, per_page, deadline)
    body["meta"]["x_query"] = build_x_query(_echo_oqo(oqo), sort_operands=False, name_new_form=True)
    body["meta"]["cost_usd"] = cost["usd"]
    response = jsonify(body)
    # the proxy reconciles what it charged up front against this (as for the
    # content worker's X-Credits-Cost)
    response.headers["X-Credits-Cost"] = str(cost["credits"])
    return response, 200


BASELINE_MIN_SECONDS = 3.0   # skip the baseline when less of the answer's budget is left


def _add_baseline(body, oqo, index_name, connection, fields_dict, per_page, deadline):
    """OQL core v3's all-works baseline (oxjob #1555, Jason 2026-10-11): a breakdown
    narrowed by one named thing also gets `baseline`, the same breakdown over all works
    (that one filter removed, every other condition kept), as shares. Held: only with
    `?baseline=true` (Jason 2026-10-12: off for users until he decides). Free: not
    priced, one aggregation the search engine's request cache mostly answers (0.1-0.75 s
    measured 2026-10-12). Best effort, inside the answer's own deadline: skipped when
    little of it is left, and on any error the key is simply absent."""
    from query_translation.x_query import baseline_wanted
    if not baseline_wanted():
        return
    from query_translation import analytics
    from query_translation.oql_core import baseline_oqo
    b = baseline_oqo(oqo)
    if b is None:
        return
    if deadline.remaining() < BASELINE_MIN_SECONDS:
        body.setdefault("meta", {})["baseline_unavailable"] = "no time left"
        return
    boqo, star = b
    boqo = _baseline_on_page_groups(boqo, body.get("group_by") or [])
    try:
        bbody = analytics.run(boqo, index_name=index_name, connection=connection,
                              fields_dict=fields_dict,
                              base_query=_base_query_for(boqo, fields_dict, connection),
                              per_page=per_page, page=1, sort=None, deadline=deadline)
        body["baseline"] = {"label": "all works", "without": star.to_dict(),
                            "summary": bbody.get("summary"), "group_by": bbody.get("group_by")}
    except Exception as e:  # noqa: BLE001 (best effort; the main answer stands)
        body.setdefault("meta", {})["baseline_unavailable"] = type(e).__name__


def _baseline_on_page_groups(boqo, groups):
    """The baseline split by the groups the answer shows, level by level, so every row
    on the page has its all-works share beside it (the baseline's own top groups can
    miss most of them: kelp in Nature by year, 22 of 25 years). A level with a group
    the parser can't name again (no key, `unknown`) or more than a list holds stays open.
    Keys go sorted, so the same groups make the same request (the search engine's cache).
    shortcut: listed values run as a `filters` aggregation, which costs more per document
    than `terms` when nested (all works by year x 25 countries: +0.4-0.75 s cold, measured
    2026-10-12); a `terms` split with `include` is the upgrade if that grows."""
    from dataclasses import replace
    from query_translation.oql_lang import MAX_LIST_ITEMS
    from query_translation.oqo_canonicalizer import _short_entity_id
    group_by, frontier = [], groups
    for g in boqo.group_by:
        keys = [r.get("key") for r in frontier]
        frontier = [c for r in frontier for c in (r.get("groups") or [])]
        if g.values is None and keys and all(isinstance(k, str) and k and k != "unknown" for k in keys):
            keys = sorted({_short_entity_id(k, g.column_id) for k in keys})
            if len(keys) <= MAX_LIST_ITEMS:
                g = replace(g, values=keys)
        group_by.append(g)
    return replace(boqo, group_by=group_by)


def _credit_refusal(cost: dict, narrow: str):
    """The proxy charged its list price up front (X-Cost-USD) and says what the
    caller has left (X-Credits-Remaining): a 429 with the price when the rest of it
    doesn't fit, before anything runs; else None."""
    remaining = request.headers.get("X-Credits-Remaining")
    if remaining is None:
        return None
    try:
        charged = round(float(request.headers.get("X-Cost-USD") or 0) / 0.0001)
        if cost["credits"] - charged <= int(remaining):
            return None
        return jsonify({
            "error": "not_enough_credits",
            "message": (f"This query costs {cost['credits']} credits (${cost['usd']}); "
                        f"you have {int(remaining) + charged} left today."),
            "fix": f"Run it tomorrow, add credits, or {narrow}.",
            "cost": cost}), 429
    except (TypeError, ValueError):
        return None


def _grandfathered() -> bool:
    """The proxy marks requests from grandfathered keys (a URL search costs them 1);
    it sets the header itself on every forwarded request (#1533)."""
    return request.headers.get("X-Credits-Grandfathered") == "1"


def _param(name: str) -> Optional[str]:
    """A param that rides beside the query: `<name>=` on GET, or the POST body's `<name>`
    (stashed on flask.g as `<name>_param` by works/views.py)."""
    from flask import g
    value = getattr(g, f"{name}_param", None)
    if value is None:
        value = request.args.get(name)
    return str(value).strip() if value is not None else None


def _format_asked() -> Optional[str]:
    value = _param("format")
    return value.lower() if value is not None else None


def _table_asked() -> str:
    """Which CSV: `groups` (the default) or `summary`, oxjob #1550."""
    return (_param("table") or "groups").lower()


def _split_asked() -> Optional[str]:
    """With table=summary, one split of a nested query on its own, 1 for the first (oxjob #1598)."""
    return _param("split")


def _split_refusal(oqo, value: str, csv_export: bool):
    """A 400 for a `split=` that names no split of this query's summary, checked before
    the query runs (and is paid for); else None."""
    n = len(oqo.group_by)
    if not (csv_export and _table_asked() == "summary"):
        message = "split= picks one table of the summary: it works with format=csv&table=summary."
        fix = "Add format=csv&table=summary, or drop split."
    elif n < 2:
        message = "split= picks one split of a query with two or more; this query's summary is one file."
        fix = "Drop split."
    elif not value.isdigit() or not 1 <= int(value) <= n:
        message = f"split must be a number from 1 to {n} (this query's splits, in order)."
        fix = f"Ask for split=1 to split={n}."
    else:
        return None
    return jsonify({"error": "invalid_split", "message": message, "fix": fix}), 400


def _table_refusal():
    """A 400 for an unknown `table=`, checked before the query runs (and is paid for);
    else None."""
    from query_translation import analytics_csv
    if _table_asked() in analytics_csv.TABLES:
        return None
    return jsonify({"error": "invalid_table",
                    "message": f"table must be one of: {', '.join(analytics_csv.TABLES)}.",
                    "fix": "Drop table for the groups, or ask for table=summary."}), 400


def _download_text(oqo) -> str:
    """The text a download's file is named for: the query as the echo writes it (the
    sentence under the core style, #1555) and as written (a walk's, not the works query it
    ran as, #1535). No name lookups: links stay bare IDs."""
    from query_translation.oql_pipeline import render_pipeline
    from query_translation.x_query import effective_style, new_oql
    echo = _echo_oqo(oqo)
    return (new_oql(echo) if effective_style() == "core" else None) or render_pipeline(echo)


def _csv_response(oqo, body: dict, cost: dict, paging: bool = False, split: Optional[int] = None,
                  sliced: Optional[tuple] = None):
    """A pipeline result as a download (oxjob #1550): the groups as one flat CSV (with a
    cursor, one page of them and `X-Next-Cursor` for the next), or with table=summary
    the summary, one CSV or (with several tables) a zip of them; with split=<n> too, that
    split's by-<split>.csv alone (`body` is that split's answer; it pages like the groups,
    oxjob #1598). Priced per row, like works exports: the query's price for every 100
    rows; refused (and free) when the caller can't pay for what came back. `sliced`:
    (s, S), an export's slice of a set too big to hold (oxjob #1930, step 4): it says how
    the exporter adds the slices up (X-Set-Merge) and costs 1/S of its rows' price."""
    from flask import Response
    from query_translation import analytics, analytics_csv
    table = _table_asked()
    data, name, mimetype, rows = analytics_csv.build_download(
        body, oqo, _download_text(oqo), table, split=split)
    price = analytics.export_price(cost, rows, slices=sliced[1] if sliced else 1)
    refused = _credit_refusal(price, "narrow the query, or export fewer groups")
    if refused is not None:
        return refused
    headers = {"Content-Disposition": f'attachment; filename="{name}"',
               "X-Credits-Cost": str(price["credits"]), "X-Rows": str(rows)}
    meta = body["meta"]
    # the rows the export writes (the worker's progress total): a nested split's combinations (oxjob #1598)
    rows_total = meta.get("rows_count", meta.get("groups_count"))
    if rows_total is not None:
        headers["X-Groups-Count"] = str(rows_total)
    if paging:
        if meta.get("next_cursor"):
            headers["X-Next-Cursor"] = meta["next_cursor"]
    elif (table == "groups" or split is not None) and meta.get("more_groups"):
        headers["X-Groups-Note"] = (
            f"the first {analytics.MAX_PAGE_DEPTH:,} groups only"
            + (f" of about {rows_total:,}" if rows_total else "")
            + "; add cursor=* and follow X-Next-Cursor for every group")
    splits = meta.get("splits") or []
    capped = [i for i, part in enumerate((body.get("summary") or {}).get("splits") or [])
              if i < len(splits) and (part or {}).get("more_groups")]
    if sliced:
        headers["X-Set-Merge"] = json.dumps(
            analytics_csv.merge_rules(body, oqo, _echo_oqo(oqo).calculate, sliced), separators=(",", ":"))
    if table == "summary" and split is None and capped:
        # the one-call summary lists each split's biggest groups; split=<n> pages every group of
        # split n (the exporter does, replacing that file in its zip: `n:<file>:<its groups,
        # about; empty when not known>` each, oxjob #1598)
        names = analytics_csv.summary_names(splits, oqo.get_rows)
        parts = body["summary"]["splits"]
        headers["X-More-Groups-Splits"] = ",".join(
            f"{i + 1}:{names[i + 1]}:{analytics_csv._cell(parts[i].get('groups_count'))}" for i in capped)
        headers["X-Groups-Note"] = (
            f"the biggest groups only for {' and '.join(splits[i].get('oql') for i in capped)}; "
            f"add split={capped[0] + 1}&cursor=* (for each split named in X-More-Groups-Splits) and "
            f"follow X-Next-Cursor for every group")
    return Response(data, mimetype=mimetype, headers=headers), 200


def _website() -> bool:
    """The proxy marks the website's requests (UI token or openalex.org origin), whose
    facet group-bys stay cheap (Jason, 2026-10-03); a caller can't set it (#1533)."""
    return request.headers.get("X-Credits-Website") == "1"


def _rerank_asked() -> bool:
    return (_param("rerank") or "").lower() == "true"


def _finalize_oqo_response(result, oqo: OQO, MessageSchema):
    """Serialize an execution result dict and return the Flask response.

    Shared tail of both the normal and the semantic (vector) execution paths.
    Marshalls the ES response objects into JSON-serializable dicts via the
    entity's MessageSchema — the same path the per-entity views use. Applies the
    OQO `select` projection (#318) the same way `core.utils.process_only_fields`
    does for the URL `?select=`: marshmallow `only` of `results.<field>` plus the
    always-present `meta`/`group_by` envelope. select columns were already
    validated against the entity's selectable fields, so they're safe here.

    Attaches the private `meta.x_query` triple {oql, oqo, url} so clients can
    confirm what we executed and rehydrate from it (#373) — injected after
    marshmallow `.dump()` (which would drop an unknown `meta` key), only on this
    execute path (keeps `x_query` off `/works?filter=` and out of
    `/properties`/docs). No entity resolver: `x_query.oql` is canonical bare-ID
    OQL (decision 14, #378 S3) — this hot path does NO per-submit ES
    display-name lookups. NB (#603 round 26b→26c, 2026-07-15): this was briefly
    flipped to annotated (`441b112`) to align with the render canonical after
    the keyword either/or draft-wipe (the #464 Phase 2a URL projection writes
    this string, and its divergence from the annotated render canonical made the
    GUI builder mistake its own query echo for an external change). Jason chose
    the opposite alignment the same day — URLs are BARE: the GUI strips
    annotations at its single URL-serialization point (openalex-gui
    `oqlSerialize.js`), and its `props.oql` watcher recognises the projection
    via `lastExecutedOql`, so bare-vs-annotated can no longer wipe drafts AND
    this path stays lookup-free. Don't re-add a resolver here for display
    reasons; the readable annotated OQL comes from the render endpoints
    (`/query/*`), which the GUI calls per user action, not per execute.
    """
    only_fields = None
    if oqo.select:
        only_fields = (
            ["meta"]
            + [f"results.{f}" for f in oqo.select]
            + ["group_by"]
        )
    message_schema = MessageSchema(only=only_fields) if only_fields else MessageSchema()
    serialized = message_schema.dump(result)
    if "reranked" not in serialized.setdefault("meta", {}):
        from core import rerank
        serialized["meta"].update(rerank.shed_note(request) or {})  # the proxy shed rerank (oxjob #2003)
    # Honor the user's authored operand order (charter decision 30, #363/#475): this
    # is the OQL/builder execute path, and the SERP rebuilds `?oql=` from x_query, so
    # sorting commutative value-bag members here would silently alphabetize the user's
    # values. Sorting stays on the legacy-URL path (shared_view) and dedup hash-keys.
    serialized.setdefault("meta", {})["x_query"] = build_x_query(_echo_oqo(oqo),
                                                                 sort_operands=False,
                                                                 name_new_form=True)
    cost = None
    if _echo_oqo(oqo) is not oqo:
        # a walk or set ran as this list (oxjob #1535): its price from the plan
        from flask import g
        from query_translation import walk_exec
        deadline = getattr(g, "oql_deadline", None)
        cost = walk_exec.walk_price(_echo_oqo(oqo), (deadline.calls + 1) if deadline else None)
    elif analytics_mod.PRICE_ALL_OQL and not oqo.runs_as_analytics:
        # priced like the same query as a URL; the proxy settles against this header
        cost = analytics_mod.plain_price(
            oqo, reranked=serialized["meta"].get("reranked") is True,
            grandfathered=_grandfathered(), website=_website())
    if cost is not None:
        serialized["meta"]["cost"] = cost
        serialized["meta"]["cost_usd"] = cost["usd"]
        response = jsonify(serialized)
        response.headers["X-Credits-Cost"] = str(cost["credits"])
        return response, 200
    return jsonify(serialized), 200


def _execute_semantic_oqo(
    oqo: OQO, params, index_name, connection, fields_dict, default_sort,
    MessageSchema,
):
    """Execute a semantic (vector) OQO, mirroring the legacy URL semantic path.

    The non-semantic filters are rendered to the URL `filter=` string and parsed
    back into the legacy `params["filters"]` list-of-dicts via the SAME helpers
    the URL path uses (`render_filters` + `map_filter_params`) — so OQO-native
    execution feeds the vector index byte-identical filters to the rendered-URL
    path and the two can't diverge (the parity guarantee, same as the cross-type
    collection fix). `_extract_semantic` already validated the semantic clause's
    shape; re-run it here to split off the value + the remaining filter rows.

    Routes exactly like `core/shared_view.shared_view`: the two-phase
    `vector_semantic_search` when `USE_VECTOR_INDEX` is on (the prod path), else
    the single-index `add_semantic_search` kNN fallback.
    """
    semantic_value, remaining_rows = _extract_semantic(oqo.filter_rows)

    params = dict(params)
    params["search"] = semantic_value
    params["search_type"] = "semantic"
    params["searches"] = [
        {"search": semantic_value, "search_type": "semantic", "search_scope": None}
    ]

    # Render the remaining (non-semantic) OQO filters to the URL filter string,
    # then parse to the params list-of-dicts form the vector / kNN pre-filter
    # builders consume. Raises for filter shapes the URL surface (hence the
    # vector path) can't carry (e.g. cross-field OR, nested boolean).
    try:
        filter_string = render_filters(remaining_rows)
    except URLRenderError as e:
        return _error_response(str(e), "translation_error", status=400)
    filters = map_filter_params(filter_string) if filter_string else []
    if filters is None:
        filters = []

    # Corpus selection on the semantic path (#481) — same _effective_corpus
    # precedence as the normal path, rendered to the params filter-dict form.
    # The vector index holds both corpora but has no is_xpac field, so the prod
    # vector path checks this filter on the works index (core/vector_index.py,
    # oxjob #1649); the single-index fallback honors it in the kNN pre-filter.
    corpus = _effective_corpus(oqo, connection)
    if corpus is not None:
        filters = filters + [{"is_xpac": "false" if corpus == "core" else "true"}]
    if _hides_pieces(oqo, connection):  # the works default view (oxjob #2065), also checked there
        filters = filters + [HIDE_PIECES_FILTER]
    if _hides_pulled(oqo, connection):  # and its pulled works (oxjob #2264)
        filters = filters + [HIDE_PULLED_FILTER]
    params["filters"] = filters or None

    # Two-phase vector index (the prod path: USE_VECTOR_INDEX=true). Builds and
    # returns the result dict directly, same as shared_view does.
    if settings.USE_VECTOR_INDEX:
        try:
            result = vector_semantic_search(params, index_name, connection)
        except APIQueryParamsError as e:
            return _error_response(str(e), "invalid_params", status=400)
        return _finalize_oqo_response(result, oqo, MessageSchema)

    # Fallback: single-index kNN on the works index (USE_VECTOR_INDEX off),
    # mirroring construct_query's `add_semantic_search` sub-path. Reuses the OQO
    # executor's own pipeline stages (set_source / size / cursor / sort / group)
    # for parity with the normal OQO path rather than legacy's extra stages.
    s = Search(index=index_name, using=connection)
    s = set_source(index_name, s, params["select"])
    s = _set_size(params, s)
    s = _set_cursor_pagination(params, s)
    try:
        s = add_semantic_search(params, fields_dict, s)
    except APIQueryParamsError as e:
        return _error_response(str(e), "invalid_params", status=400)
    s = apply_sorting(params, fields_dict, default_sort, index_name, s)
    s = apply_grouping(params, fields_dict, s)
    try:
        response = execute_search(s, params)
    except APIError:
        raise
    except Exception as e:  # pragma: no cover — defensive
        return _error_response(f"Elasticsearch error: {e}", "es_error", status=500)
    result = format_response(response, params, index_name, fields_dict, s, connection)
    return _finalize_oqo_response(result, oqo, MessageSchema)


def _oql_parse_error_response(exc: OQLParseError):
    """Structured 400 for an OQL parse failure, surfacing per-error position +
    context (oxjob #373, minimal hints — richer named diagnostics are #357's)."""
    errors = []
    for pe in (exc.errors or []):
        errors.append(
            {
                "type": "parse_error",
                "message": pe.message,
                "position": pe.position,
                "context": pe.context,
                "location": None,
            }
        )
    if not errors:
        errors.append(
            {
                "type": "parse_error",
                "message": str(exc),
                "position": None,
                "context": None,
                "location": None,
            }
        )
    return jsonify(
        {"validation": {"valid": False, "errors": errors, "warnings": []}}
    ), 400


# The search clauses legacy pins ES shard routing on (#323 Pattern C). Legacy sets
# preference=clean_preference(<value>) for a `?search=` query (which lands in the
# OQO as a `default.search` filter) and for the `*.search` filters that
# core/shared_view.set_preference_for_filter_search inspects: every lexical search
# filter since oxjob #1035 (ZD 4463: unpinned title_and_abstract.search pages repeated
# and dropped works). semantic.search gets none in either path, for parity.
PREFERENCE_SEARCH_COLUMNS = {"default.search", *PREFERENCE_SEARCH_FILTERS}


def _collect_preference_search_values(filter_rows):
    """The search-clause values legacy would pin shard `preference` on, in order."""
    vals = []
    for f in filter_rows:
        if hasattr(f, "filters"):
            vals.extend(_collect_preference_search_values(f.filters))
        elif (
            getattr(f, "column_id", None) in PREFERENCE_SEARCH_COLUMNS
            and isinstance(getattr(f, "value", None), str)
        ):
            vals.append(f.value)
    return vals


def _apply_search_preference(oqo, s):
    """Pin ES shard routing the way legacy does for search queries (#323 Pattern C).

    The OQO executor otherwise sets no `preference`, so legacy (preference pinned by
    the search string) and the OQO path route to different shards → divergent score
    tie-breaks among near-equal-relevance docs. Mirror legacy: single search clause →
    clean_preference(value); multiple → combine_preferences (legacy's multi-search
    path). No eligible search clause → no preference here: pin_paged_list pins such a list when
    it is paged, in both doors (oxjob #3344).
    """
    values = _collect_preference_search_values(oqo.filter_rows)
    if len(values) == 1:
        return s.params(preference=clean_preference(values[0]))
    if len(values) > 1:
        return s.params(preference=combine_preferences(values))
    return s


def _oqo_mentions_column(filter_rows, column_id):
    for f in filter_rows:
        if hasattr(f, "column_id") and f.column_id == column_id:
            return True
        if hasattr(f, "filters") and _oqo_mentions_column(f.filters, column_id):
            return True
    return False


def _effective_corpus(oqo, connection):
    """The corpus constraint to enforce for this execution: "core", "expansion",
    or None for no is_xpac constraint. Shared by the normal and semantic paths
    so their precedence can't diverge.

    Only works-on-walden has a corpus split (#481). Precedence (transitional
    back-compat): an explicit is_xpac filter still in the OQO wins (legacy
    escape hatch — inject nothing); else a non-default `corpus`; else the legacy
    `include_xpac=true` URL param maps to "all" until #464 drops it; else the
    default corpus (core/default_corpus.py, oxjob #1437).
    "all" (core + expansion) needs no constraint, so it also returns None.
    """
    if oqo.get_rows != "works" or connection != "walden":
        return None
    if _oqo_mentions_column(oqo.filter_rows, "is_xpac"):
        return None
    if oqo.corpus and oqo.corpus != default_corpus():
        corpus = oqo.corpus
    elif xpac_controls(request)[0]:  # true in any case, or an include_xpac:true filter (oxjob #2140)
        corpus = "all"
    else:
        corpus = default_corpus()
    return corpus if corpus in ("core", "expansion") else None


def _oqo_columns(filter_rows):
    """Every column a filter tree names, at any depth."""
    for f in filter_rows or []:
        if hasattr(f, "column_id"):
            yield f.column_id
        if hasattr(f, "filters"):
            yield from _oqo_columns(f.filters)


def _hides_pieces(oqo, connection, works_filters=True):
    """Whether this execution leaves out pieces of other works (core/default_view.py, oxjob #2065):
    the core corpus does (any corpus, once the default is "all", oxjob #1437), unless the request says include_parts=true, a filter on a parent-child
    column, at any depth, asks for them, or the query looks works up by identifier (oxjob #2724; not
    when include_parts is given as false). Mirrors works/views.py. `works_filters=False`: the filters
    are another entity's (a walk back to works from institutions, whose own `lineage` is not the
    works column), so none lifts it; include_parts=true still does.

    include_parts is read from the request, as include_xpac is in _effective_corpus: the OQO has no
    field for it yet, so an OQL query can't say it and the x_query echo leaves it out (#2264 adds
    include_pulled the same way; a first-class OQO field for both can follow)."""
    if oqo.get_rows != "works" or connection != "walden":
        return False
    if default_corpus() == "core" and _effective_corpus(oqo, connection) != "core":
        return False
    asked = include_parts_param(request.args)
    if asked:
        return False
    if works_filters and asked is None and _names_works_by_id(oqo.filter_rows):
        return False
    return not (works_filters and lifts_hiding(_oqo_columns(oqo.filter_rows)))


def _oqo_works_columns(oqo):
    """Every works column an OQO names: its filters at any depth, its splits and its measures."""
    yield from _oqo_columns(oqo.filter_rows)
    yield from (g.column_id for g in oqo.group_by)
    yield from (m.column_id for m in oqo.calculate)


def _hides_pulled(oqo, connection, works_filters=True):
    """Whether this execution leaves out pulled works (core/default_view.py, oxjob #2264): every works execution on
    walden does, whatever the corpus, unless the request says include_pulled=true or the query names is_pulled or
    is_retracted in a filter, a split or a measure (`percent retracted`): the OQO has no URL to redirect, so naming
    the field is the shortcut itself. `works_filters=False` as in _hides_pieces. include_pulled is read from the
    request, like include_parts."""
    if oqo.get_rows != "works" or connection != "walden":
        return False
    if works_filters and include_pulled_param(request.args) is None and _names_works_by_id(oqo.filter_rows):
        return False
    return pulled_hidden(request.args, _oqo_works_columns(oqo) if works_filters else [])


def _names_works_by_id(filter_rows):
    """A lookup by identifier brings its pulled works back (core/default_view.py names_works_by_id, oxjob #2264): true
    when one of an OQO's top-level filters (they are ANDed) can only match works it names by an identifier."""
    return any(_bounded_by_ids(f) for f in filter_rows or [])


def _bounded_by_ids(f):
    """A positive leaf on an identifier column with plain ids (`doi is X`), an AND holding one, or an OR of only such
    filters. A negated filter, a nested query as the value, or any other column is not."""
    if isinstance(f, LeafFilter):
        return f.operator == "is" and not f.is_negated and names_ids(f.column_id, f.value)
    if isinstance(f, BranchFilter) and not f.is_negated and f.filters:
        bounded = [_bounded_by_ids(child) for child in f.filters]
        join = str(f.join or "").lower()
        if join == "and":
            return any(bounded)
        if join == "or":
            return all(bounded)
    return False


def _corpus_qs(oqo, connection, works_filters=True):
    """The corpus as filter queries: is_xpac for core / expansion, core's hidden pieces, and pulled works."""
    qs = []
    corpus = _effective_corpus(oqo, connection)
    if corpus is not None:
        qs.append(Q("term", is_xpac="false" if corpus == "core" else "true"))
    if _hides_pieces(oqo, connection, works_filters):
        qs.append(visible_works_query())
    if _hides_pulled(oqo, connection, works_filters):
        qs.append(not_pulled_query())
    return qs


def _set_size(params, s):
    if params["group_by"]:
        return s.extra(size=0, track_total_hits=True)
    return s.extra(size=params["per_page"], track_total_hits=True)


def _set_cursor_pagination(params, s):
    if not params["group_by"]:
        return handle_cursor(params["cursor"], params["page"], s)
    return s
