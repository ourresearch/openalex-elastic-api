from flask import Blueprint, jsonify, redirect, request

from combined_config import all_entities_config
from core.entities import get_entity_type
from core.exceptions import APIQueryParamsError
from core.default_corpus import PREVIEW_PARAM, unnamed_corpus
from core.export import export_group_by, is_group_by_export
from core.filters_view import shared_filter_view
from core.semantic import semantic_search
from core.schemas import FiltersWrapperSchema, StatsWrapperSchema
from core.shared_view import shared_view
from core.stats_view import shared_stats_view
from core.default_view import (HIDE_PIECES_FILTER, HIDE_PULLED_FILTER, PARTS_PARAMS, PULLED_PARAMS,
                               default_view_query, hides_pieces, hides_pulled, include_parts_param,
                               pulled_redirect_location, request_filter_params, shows_pieces)
from core.validate import xpac_controls
from core.utils import (get_data_version_connection, get_entity_counts,
                        get_flattened_fields, get_valid_fields, process_only_fields)
from settings import WORKS_INDEX
from works.fields import fields_dict
from works.schemas import MessageSchema, WorksSchema

blueprint = Blueprint("works", __name__)

# Top-level `corpus=` selector (oxjob #763): the first-class REST spelling of
# the 3-state corpus choice (#481). Works-only — every other endpoint keeps
# rejecting it as an unknown param.
VALID_CORPUS_VALUES = ("core", "expansion", "all")


def resolve_corpus_default_filters(corpus, xpac_param_present, xpac_in_filter,
                                   include_xpac):
    """Decide the works corpus default filter from the request's corpus controls.

    Pure function (unit-tested without the app): returns the `default_filters`
    list for `shared_view` — `[{'is_xpac': ...}]` or None — or raises
    APIQueryParamsError.

    Args:
        corpus: raw `corpus=` param value, or None if absent
        xpac_param_present: `include_xpac`/`include-xpac` appears in the query
            string (any value)
        xpac_in_filter: the raw `filter=` string contains `is_xpac:`/`is-xpac:`
        include_xpac: the legacy param is present AND true
    """
    if corpus is None:
        # The default corpus (core/default_corpus.py, oxjob #1437), unless the
        # deprecated escape hatches say otherwise.
        if xpac_in_filter or include_xpac or unnamed_corpus() == "all":
            return None
        return [{"is_xpac": "false"}]

    # `corpus=` never combines with the legacy xpac controls — even when the
    # values agree, mixing the two vocabularies is a footgun (oxjob #763).
    if xpac_param_present or xpac_in_filter:
        raise APIQueryParamsError(
            "corpus cannot be combined with include_xpac or the is_xpac filter. "
            "Those are deprecated legacy controls for the same choice; use the "
            "corpus parameter by itself instead: corpus=core (default, curated "
            "works only), corpus=expansion (expansion works only), or "
            "corpus=all (both)."
        )

    corpus_value = corpus.strip().lower()
    if corpus_value not in VALID_CORPUS_VALUES:
        raise APIQueryParamsError(
            f"corpus must be one of: {', '.join(VALID_CORPUS_VALUES)}. "
            "corpus=core (default) returns curated works only, "
            "corpus=expansion returns expansion works only, and corpus=all "
            "returns both."
        )
    if corpus_value == "core":
        return [{"is_xpac": "false"}]
    if corpus_value == "expansion":
        return [{"is_xpac": "true"}]
    return None  # "all": no corpus constraint


@blueprint.route("/", methods=["GET", "POST"])
def index():
    """Root: API descriptor + query execution (oxjob #372).

    oql/oqo embed the entity type, so they execute at the root (next to
    `/works?filter=…`), not under `/query/...` (the pure translation resource):

      GET  /?oql=<oql>
      GET  /?oqo=<urlencoded_json>
      POST /  body {"oqo": {...}} or {"oql": "..."}   (for queries over the
              proxy's ~4 KB URL cap — the proxy skips the cap for POST bodies)

    Query/view split (oxjob #661): the OQO/OQL describes WHICH ROWS only.
    View/presentation parameters — sort, column projection, pagination — travel
    as siblings of the query, in the classic URL syntax: query-string params
    (`?sort=cited_by_count:desc&select=id,doi&page=2&per_page=50&cursor=…`) on
    either verb, or top-level sibling body keys on POST
    (`{"oqo": …, "sort": "…", "select": "…", "page": 2, …}`).

    A bare `GET /` (no oql/oqo) still returns the "Don't panic" descriptor.
    """
    # Lazy import: avoids any import-time coupling between the works and
    # query_translation blueprints (both are fully loaded by request time).
    from query_translation.execution import (
        execute_oql_string,
        execute_oqo_dict,
        execute_oqo_json_string,
    )
    from query_translation.views import _error_response

    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _error_response(
                "Request body must be a JSON object with exactly one 'oql' or "
                "'oqo' key.",
                "invalid_body",
                status=400,
            )
        # Strict body (#631): permitted top-level keys are the query (`oql` /
        # `oqo`) plus the sibling VIEW params (#661 query/view split): `sort`,
        # `select`, `page`, `per_page`, `cursor`. Anything else is rejected —
        # we used to silently ignore unknown keys, the classic OQL-adjacent
        # footgun. Reject with a message that names them + the allowed set.
        view_param_keys = ("sort", "select", "page", "per_page", "cursor")
        # rerank (oxjob #1521) rides beside the view params but isn't one: it is read
        # from flask.g by query_translation/execution.py, not folded into the OQO.
        # format ("csv": a pipeline result as a CSV, oxjob #1530) and table ("groups"
        # or "summary": which CSV, oxjob #1550) ride the same way, and split (one split of
        # the summary on its own, oxjob #1598).
        # set_slice: one exact slice of a set too big for one request, for an export (oxjob #1930)
        allowed_keys = ("oql", "oqo", "rerank", "format", "table", "split", "set_slice") + view_param_keys
        extra_keys = [k for k in body if k not in allowed_keys]
        if extra_keys:
            return _error_response(
                "Unexpected top-level key(s) in request body: "
                f"{', '.join(sorted(extra_keys))}. The body may contain one of "
                "'oql'/'oqo' plus the sibling view params "
                "(sort/select/page/per_page/cursor), rerank, format, table, split and set_slice. sample/seed belong inside "
                "the OQO.",
                "invalid_body",
                status=400,
            )
        if "oql" in body and "oqo" in body:
            return _error_response(
                "Request body must contain exactly one of 'oql' or 'oqo', not "
                "both.",
                "invalid_body",
                status=400,
            )
        view_params = {
            k: body[k] for k in view_param_keys if body.get(k) is not None
        }
        from flask import g
        for name in ("rerank", "format", "table", "split", "set_slice"):
            if body.get(name) is not None:
                setattr(g, f"{name}_param", body[name])
        if "oqo" in body:
            return execute_oqo_dict(body["oqo"], view_params=view_params)
        if "oql" in body:
            return execute_oql_string(body["oql"], view_params=view_params)
        return _error_response(
            "Request body must contain an 'oql' or 'oqo' key.",
            "invalid_body",
            status=400,
        )

    # GET: execute if oql/oqo present, else return the descriptor.
    oql = request.args.get("oql")
    if oql is not None:
        return execute_oql_string(oql)
    oqo = request.args.get("oqo")
    if oqo is not None:
        return execute_oqo_json_string(oqo)

    return jsonify(
        {
            "version": "0.1",
            "documentation_url": "/docs",
            "msg": "Don't panic",
        }
    )


@blueprint.route("/works")
@blueprint.route("/entities/works")
def works():
    """
    List and search works.

    Supports multiple search modes via dot notation:
        GET /works?search=machine+learning                    (text search)
        GET /works?search.semantic=machine+learning            (vector search)
        GET /works?search.semantic=climate+change&filter=is_oa:true  (vector + filters)
    """
    default_sort = ["-cited_by_percentile_year.max", "-cited_by_count", "id"]
    only_fields = process_only_fields(request, WorksSchema)

    connection = get_data_version_connection(request)
    index_name = WORKS_INDEX
    include_parts = include_parts_param(request.args)  # include_parts=banana answers a 400 here

    default_filters = None
    if connection == 'walden':
        if redirect_response := _pulled_redirect():
            return redirect_response
        current_filter = request.args.get('filter', '')
        filter_params = request_filter_params(current_filter)
        # the include_xpac parameter or an include_xpac:true filter clause (oxjob #2140)
        include_xpac, xpac_named = xpac_controls(request)
        default_filters = resolve_corpus_default_filters(
            corpus=request.args.get('corpus'),
            xpac_param_present=xpac_named,
            xpac_in_filter='is_xpac:' in current_filter or 'is-xpac:' in current_filter,
            include_xpac=include_xpac,
        )
        # oxjob #2065: the core corpus also leaves out pieces of other works, unless include_parts=true, a
        # parent-child filter or an identifier lookup brings them back (core/default_view.py, oxjob #2724)
        if hides_pieces(request.args.get('corpus'), include_xpac, filter_params, include_parts):
            default_filters = (default_filters or []) + [HIDE_PIECES_FILTER]
        # oxjob #2264: pulled works are left out whatever the corpus, unless include_pulled=true
        if hides_pulled(request.args, filter_params):
            default_filters = (default_filters or []) + [HIDE_PULLED_FILTER]

    result = shared_view(request, fields_dict, index_name, default_sort, connection, default_filters=default_filters,
                         extra_valid_params=("corpus", "rerank", PREVIEW_PARAM) + PARTS_PARAMS + PULLED_PARAMS)
    if is_group_by_export(request):
        return export_group_by(result, request)
    message_schema = MessageSchema(only=only_fields)
    return message_schema.dump(result)


def _shows_pieces(filter_string):
    """/v2/works, /works/filters and /works/stats have no corpus default: pieces of other works come
    back with include_parts=true, a parent-child filter or an identifier lookup (oxjob #2065, #2724)."""
    return shows_pieces(include_parts_param(request.args), request_filter_params(filter_string))


def _default_view_query(filter_string):
    """What /works/filters and /works/stats leave out: pieces of other works (oxjob #2065) and pulled works
    (oxjob #2264), each unless its include parameter or a filter naming it brings them back."""
    return default_view_query(not _shows_pieces(filter_string),
                              hides_pulled(request.args, request_filter_params(filter_string)))


def _pulled_redirect():
    """oxjob #2264: the redirect a filter or group_by naming is_pulled / is_retracted / a pull notice gets on /works,
    /v2/works and /works/stats (to the same URL plus include_pulled=true, so the URL says what added the works), or
    None."""
    location = pulled_redirect_location(request.path, request.query_string.decode(), request.args)
    return redirect(location, code=302) if location else None


@blueprint.route("/v2/works")
def v2_works():
    index_name = WORKS_INDEX
    default_sort = ["-cited_by_percentile_year.max", "-cited_by_count", "id"]
    only_fields = process_only_fields(request, WorksSchema)
    if redirect_response := _pulled_redirect():
        return redirect_response
    # No corpus default here (expansion works are listed); pieces of other works are left out as
    # on /works, unless include_parts=true or a filter brings them back (oxjob #2065, #2724).
    default_filters = [] if _shows_pieces(request.args.get('filter')) else [HIDE_PIECES_FILTER]
    # and pulled works, unless include_pulled=true (oxjob #2264)
    if hides_pulled(request.args, request_filter_params(request.args.get('filter'))):
        default_filters.append(HIDE_PULLED_FILTER)
    result = shared_view(request, fields_dict, index_name, default_sort, connection='walden',
                         default_filters=default_filters,
                         extra_valid_params=(PREVIEW_PARAM,) + PARTS_PARAMS + PULLED_PARAMS)
    message_schema = MessageSchema(only=only_fields)
    return message_schema.dump(result)


@blueprint.route("/works/filters/<path:params>")
def works_filters(params):
    index_name = WORKS_INDEX
    # counts as the default /works view gives them: pieces of other works and pulled works left out unless
    # include_parts=true / include_pulled=true or a filter naming them asks for them (oxjob #2065, #2264)
    base_query = _default_view_query(params)
    results = shared_filter_view(request, params, fields_dict, index_name, base_query=base_query)
    filters_schema = FiltersWrapperSchema()
    return filters_schema.dump(results)


@blueprint.route("/works/stats/")
def works_stats():
    stats_fields = [
        "apc_paid.value_usd",  # was apc_payment.price_usd, a field the index no longer has (oxjob #1513)
        "authors_count",
        "cited_by_count",
        "referenced_works_count",
    ]
    index_name = WORKS_INDEX
    entity_name = "works"
    if redirect_response := _pulled_redirect():
        return redirect_response
    base_query = _default_view_query(request.args.get("filter"))
    result = shared_stats_view(
        request, fields_dict, index_name, stats_fields, entity_name, base_query=base_query
    )
    stats_schema = StatsWrapperSchema()
    return stats_schema.dump(result)


@blueprint.route("/works/valid_fields")
def works_valid_fields():
    valid_fields = get_valid_fields(fields_dict)
    return jsonify(valid_fields)


@blueprint.route("/works/flattened_schema")
def works_flattened_schema():
    flattened_schema = get_flattened_fields(WorksSchema())
    return jsonify(flattened_schema)


@blueprint.route("/works/filters_docstrings")
def works_filters_doctrings():
    ret = {}
    for param, f in fields_dict.items():
        ret[param] = {
            "key": f.param,
            "entityType": "works",
            "docstring": f.docstring,
            "documentationLink": f.documentation_link,
            "alternateNames": f.alternate_names,
        }
    return jsonify(ret)


@blueprint.route("/works/semantic")
def works_semantic():
    text = request.args.get("q")
    response = semantic_search(text)
    return jsonify(
        response
    )


@blueprint.route("/works/config")
def works_config():
    return jsonify(all_entities_config["works"])


@blueprint.route("/entities")
def entities():
    """
    Returns a list of all entity types with their name, description, and count.
    """
    # Get counts from Elasticsearch using shared function
    es_counts = get_entity_counts(request)

    entities_list = []

    # Define entity types we want to include (in order)
    entity_types = [
        "works",
        "authors",
        "sources",
        "institutions",
        "topics",
        "publishers",
        "funders",
        "domains",
        "fields",
        "subfields",
        "concepts",
        "keywords",
        "continents",
        "countries",
        "institution-types",
        "languages",
        "licenses",
        "sdgs",
        "source-types",
        "work-types",
    ]

    for entity_type in entity_types:
        # Entity identity (id / display name / description) comes from THE entity
        # registry (core.entities, fed by config/*.yaml), not a second read of the
        # raw config dict — one source of truth (oxjob #405). The curated display
        # order above stays here; it's a presentation concern, not registry data.
        ent = get_entity_type(entity_type)
        if ent is not None:
            entity_info = {
                "id": ent.name,
                "display_name": ent.display_name or entity_type,
                "description": ent.description or "",
            }

            # Map entity_type to the key used in es_counts
            # (e.g., "sdgs" -> "sustainable_development_goals")
            es_key = entity_type
            if entity_type == "sdgs":
                es_key = "sustainable_development_goals"

            # Get count from Elasticsearch if available, otherwise from the
            # closed-vocabulary `values` length.
            if es_key in es_counts:
                entity_info["count"] = es_counts[es_key]
            elif ent.values is not None:
                entity_info["count"] = len(ent.values)
            else:
                entity_info["count"] = None

            entities_list.append(entity_info)

    return jsonify({
        "meta": {
            "count": len(entities_list)
        },
        "results": entities_list
    })
