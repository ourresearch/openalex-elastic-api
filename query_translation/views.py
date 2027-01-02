"""Flask Blueprint for the **translation** resource (`/query`) + the property catalog.

This module is PURE TRANSLATION and metadata — it NEVER touches Elasticsearch:

    GET /query/{oxurl|oql|oqo}/<q>  -> {oxurl, oql, oql_render_v2, oqo, validation}
    GET /properties[/<entity>]      -> the entity-property catalog (+ /registry alias)

Each `/query/<fmt>/<q>` route parses the query from one representation and renders
it into all of them; it validates but does not execute.

**Execution** (which DOES hit ES) lives elsewhere: the engine is in
`query_translation/execution.py` and is exposed at the application root by
`works/views.py` (`GET /?oql=`, `GET /?oqo=`, `POST /`). It was split out of this
file (oxjob #384) precisely so the translation resource no longer cohabits with the
ES-executing machinery. If you came here looking for where `/query` "runs" a query:
it doesn't — see `execution.py`.
"""

import json
import time
import urllib.parse

from flask import Blueprint, jsonify, request

from core.properties import get_entity_properties, render_properties
from core.validate import XPAC_PARAMS, xpac_flag_value
from query_translation.oqo import OQO
from query_translation.oqo_canonicalizer import canonicalize_oqo
from query_translation.oql_parser import parse_oql_to_oqo
from query_translation.oql_renderer import make_engine_resolver
from query_translation.oql_render_v2 import render_v2_and_oql
from query_translation.url_parser import parse_url_to_oqo
from query_translation.diagnostics import OQLError
from query_translation.url_renderer import URLRenderError, render_oqo_to_url
from query_translation.x_query import (
    _components_to_oxurl, safe_get_display_name, )
from query_translation.validator import (
    ValidationError, ValidationResult, validate_oqo, )


blueprint = Blueprint("query_translation", __name__)


# ---------------------------------------------------------------------------
# /properties — the entity-property catalog (#331; formerly #294's /registry)
#
# Every queryable property per entity, with its value type, valid filter
# operators, actions (filter/sort/select/group_by), and cross-type entity_type.
# Built at boot from the live `Field` objects the filter layer executes
# (core/properties.py), so it can't drift from what the server actually accepts.
# This is the same data the OQO validator consults to answer "is column X valid
# on entity Y with operator Z and value type T?".
#
# The payload is canonical (fully sorted) and carries `meta.version` +
# `meta.fingerprint`; `docs/properties-snapshot.json` is its committed mirror.
# `/registry*` remain as deprecated aliases (identical payload + `Deprecation`
# header) through a deprecation window.
#
# Per-entity form is `/properties/<entity>`, NOT `/entities/<entity>/properties`:
# the latter collides with the universal entity-by-id route
# `/entities/<entity>/<path:id>` (the `<path:id>` converter swallows "properties"
# as an id → 404). `/properties/<entity>` is an unambiguous sub-resource of the
# collection and matches the `?entity=` slice byte-for-byte.
# ---------------------------------------------------------------------------


def _deprecated(response):
    """Tag a response as a deprecated `/registry*` alias (RFC 8594)."""
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</properties>; rel="successor-version"'
    return response


def _properties_payload(entity_type):
    """Render the canonical payload for the full catalog (`entity_type=None`) or
    one entity, or an error tuple if the entity is unknown. Shared by the
    `/properties` routes and the deprecated `/registry*` aliases so they serve
    byte-identical bodies."""
    if entity_type is not None and get_entity_properties(entity_type) is None:
        return _error_response(
            f"'{entity_type}' is not a known entity type.", "invalid_entity", status=404, )
    return jsonify(render_properties(entity=entity_type)), 200


@blueprint.route("/properties", methods=["GET"])
def get_properties():
    """The full entity-property catalog, or one entity via `?entity=works`.

    `?entity=` returns the same body as `/properties/<entity>`.
    """
    return _properties_payload(request.args.get("entity"))


@blueprint.route("/properties/<entity_type>", methods=["GET"])
def get_entity_properties_route(entity_type: str):
    """The property catalog for a single entity type, e.g. `/properties/works`."""
    return _properties_payload(entity_type)


@blueprint.route("/registry", methods=["GET"])
def get_registry():
    """DEPRECATED alias of `/properties` (`?entity=` supported). Identical body;
    carries a `Deprecation` header. Use `/properties`."""
    payload, status = _properties_payload(request.args.get("entity"))
    if status != 200:
        return payload, status
    return _deprecated(payload), status


@blueprint.route("/registry/<entity_type>", methods=["GET"])
def get_registry_entity(entity_type: str):
    """DEPRECATED alias of `/properties/<entity_type>`. Identical body;
    carries a `Deprecation` header."""
    payload, status = _properties_payload(entity_type)
    if status != 200:
        return payload, status
    return _deprecated(payload), status


def _error_response(message, error_type, status=400):
    return jsonify(
        {
            "validation": {
                "valid": False, "errors": [
                    {"type": error_type, "message": message, "location": None}
                ], "warnings": [], }
        }
    ), status


# ---------------------------------------------------------------------------
# Translation resource: `/query` addressed by any one representation, returns
# all of them — {oxurl, oql, oql_render_v2, oqo, validation}. The entity type is
# embedded in every format, so no entity_type param is needed.
#
#   GET /query/oxurl/:query   (e.g. /query/oxurl/works?filter=type:article)
#   GET /query/oql/:query
#   GET /query/oqo/:query
#
# :query is accepted both un-encoded (default, readable) and urlencoded.
# ---------------------------------------------------------------------------


@blueprint.route("/query", methods=["GET"])
def get_query():
    """Descriptor for the translation resource (no segment given)."""
    return jsonify(
        {
            "msg": (
                "Translate a query: GET /query/{oxurl|oql|oqo}/<query> "
                "(un-encoded or urlencoded) → {oxurl, oql, oql_render_v2, oqo, "
                "validation}. For a query too long for a URL (gunicorn caps the "
                "request line at 8190 bytes), POST /query with a JSON body "
                "{\"oql\"|\"oqo\"|\"oxurl\": ...} — the body has no length limit. "
                "Execute a query: GET /works?filter=…, "
                "GET /?oql=…, GET /?oqo=…, or POST / with {oqo} or {oql}."
            ), "documentation_url": "/docs", }
    ), 200


@blueprint.route("/query", methods=["POST"])
def post_query():
    """Translate a query supplied in the JSON body (the POST sibling of the
    `GET /query/{oxurl|oql|oqo}/<value>` routes). Same translation-only contract —
    parses + renders {oxurl, oql, oql_render_v2, oqo, validation}; does
    NOT execute or touch ES.

    Why this exists (oxjob #428): the GET routes carry the whole query in the URL
    path, so a large Boolean query (e.g. the no-code builder re-rendering a 100-term
    OQO, whose JSON encodes to ~17 KB) blows past gunicorn's `--limit-request-line
    8190` and 400s at the edge — which made every structural EDIT of a large query in
    the builder silently fail (it re-renders through `/query/oqo/<json>` after each
    edit). The body has no such cap, so the builder POSTs here when the GET URL would
    be too long. Mirrors the GET routes' operand-order rule (decision 30, #363):
    oql/oqo preserve the user's given order (sort_operands=False); oxurl is canonical.

    Body: exactly one of {"oql": "<string>"}, {"oqo": {<dict>}}, {"oxurl": "<string>"}.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _error_response(
            "POST /query needs a JSON body with one of: oql, oqo, oxurl.",
            "bad_request", status=400)

    if body.get("oql") is not None:
        try:
            oqo = parse_oql_to_oqo(body["oql"])
        except Exception as e:  # OQLParseError and friends → 400
            return _error_response(f"Failed to parse OQL: {e}", "parse_error", status=400)
        return _translate_response(oqo, None, sort_operands=False)

    if body.get("oqo") is not None:
        oqo, err = parse_oqo_input(None, body["oqo"])
        return _translate_response(oqo, err, sort_operands=False)

    if body.get("oxurl") is not None:
        oqo, err = _parse_oxurl_value(body["oxurl"])
        return _translate_response(oqo, err)

    return _error_response(
        "POST /query needs a JSON body with one of: oql, oqo, oxurl.",
        "bad_request", status=400)


def _full_query_value(path_value: str) -> str:
    """Reconstruct the full query string from the `<path:value>` segment plus
    the real querystring, so both encodings work:

    - raw:     GET /query/oxurl/works?filter=type:article
               → path_value="works", query_string="filter=type:article"
    - encoded: GET /query/oxurl/works%3Ffilter%3Dtype%3Aarticle
               → path_value="works?filter=type:article", no query_string
    """
    qs = request.query_string.decode("utf-8")
    if qs and "?" not in path_value:
        return f"{path_value}?{qs}"
    return path_value


def _parse_oxurl_value(value: str):
    """Parse an oxurl string (`works?filter=…&sort=…`) into an OQO.

    Returns (oqo, error_string). `search.<field>[.exact]=` / `search.exact=` /
    `search.semantic=` params ride the `scoped_searches` dict into
    `parse_url_to_oqo`, which maps each to its filter-column twin via
    `scoped_search_column` (comma-safe — never folded into the filter string;
    oxjob #633 retired the #422 fold-into-filter-string shim). A bare
    `search=` is passed through.
    """
    value = value.lstrip("/")
    if "?" in value:
        entity_type, qs = value.split("?", 1)
    else:
        entity_type, qs = value, ""
    entity_type = entity_type.strip().strip("/")

    params = {}
    for k, v in urllib.parse.parse_qsl(qs, keep_blank_values=True):
        params[k] = v

    scoped_searches = {
        k: v for k, v in params.items() if k.startswith("search.") and v
    }

    input_data = {
        "filter": params.get("filter"), "sort": params.get("sort"), "search": params.get("search"), "group_by": params.get("group_by"), "select": params.get("select"), "sample": params.get("sample"), "seed": params.get("seed"), "per_page": params.get("per_page") or params.get("per-page"), "page": params.get("page"), "cursor": params.get("cursor"), "scoped_searches": scoped_searches or None, "include_xpac": params.get("include_xpac") or params.get("include-xpac"), "corpus": params.get("corpus"), }
    return parse_url_input(entity_type, input_data)


def _translate_response(oqo, parse_error, sort_operands: bool = True):
    """Shared tail for the translation routes: validate + render all formats.

    `sort_operands=False` (the OQL-text / direct-OQO routes) preserves the user's
    given operand order in the rendered output (decision 30, #363).
    """
    if parse_error:
        return _error_response(parse_error, "parse_error", status=400)

    validation_result = validate_oqo(oqo)
    if not validation_result.valid:
        return jsonify({
            "oxurl": None, "oql": None, "x_new_oql": None, "oqo": oqo.to_dict(),
            "validation": validation_result.to_dict(), }), 400

    out = render_all_formats(oqo, validation_result, sort_operands=sort_operands)
    # a pipeline query the check refuses (a limit, the time budget) is invalid: 400,
    # like a validation error, with every reason and its fix (oxjob #1530)
    return jsonify(out), (200 if out["validation"]["valid"] else 400)


@blueprint.route("/query/oxurl/<path:value>", methods=["GET"])
def translate_oxurl(value: str):
    """Translate an OpenAlex URL (`works?filter=…`) to all formats.

    Translation only — parses + renders {oxurl, oql, oql_render_v2, oqo, validation};
    does NOT execute the query or touch ES. Execution lives at the root — see
    `query_translation/execution.py`.
    """
    oqo, err = _parse_oxurl_value(_full_query_value(value))
    return _translate_response(oqo, err)


@blueprint.route("/query/oql/<path:value>", methods=["GET"])
def translate_oql(value: str):
    """Translate an OQL string to all formats (no execution / no ES).

    Unlike the oxurl route, the value here is ONLY the path segment — an OQL
    string has no `?`, so the request's own query params (`?mailto=…`,
    `?api_key=…`) must never be folded back in. Folding them made the parser
    read the querystring as OQL tokens ("two conditions with no AND/OR between
    them near '?mailto=…'") for any caller sending standard meta params (#428).
    Callers must URL-encode the OQL (the GUI does).
    """
    try:
        oqo = parse_oql_to_oqo(value)
    except Exception as e:  # OQLParseError and friends → 400
        return _error_response(f"Failed to parse OQL: {e}", "parse_error", status=400)
    # decision 30 (#363): honor the order the user wrote — don't re-sort clauses/values.
    return _translate_response(oqo, None, sort_operands=False)


@blueprint.route("/query/oqo/<path:value>", methods=["GET"])
def translate_oqo(value: str):
    """Translate an OQO (URL-encoded or raw JSON) to all formats (no execution / no ES).

    Same contract as /query/oql: the value is only the path segment; request
    query params (`?mailto=…`) are never part of the OQO JSON (#428).
    """
    oqo, err = parse_oqo_input(None, value)
    # decision 30 (#363): a builder/direct-OQO submit keeps its given operand order.
    return _translate_response(oqo, err, sort_operands=False)


def parse_url_input(entity_type: str, input_data):
    """Parse URL format input."""
    try:
        if isinstance(input_data, dict):
            # Input is already structured: {"filter": "...", "sort": "...", "group_by": "..."}
            filter_string = input_data.get("filter")
            sort_string = input_data.get("sort")
            sample = input_data.get("sample")
            group_by_string = input_data.get("group_by")
            select_string = input_data.get("select")
            seed = input_data.get("seed")
            per_page = input_data.get("per_page") or input_data.get("per-page")
            page = input_data.get("page")
            cursor = input_data.get("cursor")
            search_string = input_data.get("search")
            semantic_search_string = input_data.get("search.semantic")
            scoped_searches = input_data.get("scoped_searches")
            # Legacy corpus-expansion flag (#481 leftover, #498) → corpus="all".
            xpac_flags = [  # true in any case, as on the REST door (oxjob #2140)
                xpac_flag_value(str(input_data.get(name)), name)
                for name in XPAC_PARAMS if input_data.get(name)
            ]
            include_xpac = any(xpac_flags) if xpac_flags else None
            # First-class `corpus=` REST param (#763); beats the legacy flag.
            corpus = input_data.get("corpus")
        else:
            # Input is just the filter string
            filter_string = input_data
            sort_string = None
            sample = None
            group_by_string = None
            select_string = None
            seed = None
            per_page = None
            page = None
            cursor = None
            search_string = None
            semantic_search_string = None
            scoped_searches = None
            include_xpac = None
            corpus = None

        oqo = parse_url_to_oqo(
            entity_type=entity_type, filter_string=filter_string, sort_string=sort_string, sample=sample, group_by_string=group_by_string, select_string=select_string, seed=seed, per_page=per_page, page=page, cursor=cursor, search_string=search_string, semantic_search_string=semantic_search_string, scoped_searches=scoped_searches, include_xpac=include_xpac, corpus=corpus, )
        return oqo, None
    except Exception as e:
        return None, f"Failed to parse URL format: {str(e)}"


def parse_oqo_input(entity_type: str, input_data):
    """Parse OQO format input."""
    try:
        if isinstance(input_data, str):
            input_data = json.loads(input_data)
        
        # Ensure entity_type matches
        if "get_rows" not in input_data:
            input_data["get_rows"] = entity_type
        
        oqo = OQO.from_dict(input_data)
        return oqo, None
    except Exception as e:
        return None, f"Failed to parse OQO format: {str(e)}"


def render_all_formats(oqo: OQO, validation_result: ValidationResult, sort_operands: bool = True):
    """Render OQO to all output formats: {oxurl, oql, oql_oneline, oql_render_v2, oqo, validation}.

    `oql` is width-aware (may be multi-line, #376); `oql_oneline` is the same canonical
    grouping on a single line (no line breaks/indent) — the OQL editor shows it live as you
    type (oxjob #587).

    `sort_operands=False` preserves the user's given clause/value order in every
    rendered format (decision 30, #363) — used by the OQL-text and direct-OQO routes
    so the builder/editor echo the order the user wrote. The legacy-URL and NL routes
    keep the default (sorted/canonical), since their input order is machine-shaped.
    """
    warnings = list(validation_result.warnings)

    # Canonicalize OQO for deterministic output (order-preserving when sort_operands=False)
    canonical_oqo = canonicalize_oqo(oqo, sort_operands=sort_operands)

    # Render to oxurl (OpenAlex URL string)
    oxurl_output = None
    try:
        components = render_oqo_to_url(canonical_oqo)
        oxurl_output = _components_to_oxurl(canonical_oqo.get_rows, components)
    except URLRenderError as e:
        warnings.append(ValidationError(
            type="url_not_representable", message=str(e)
        ))

    resolver = make_engine_resolver(safe_get_display_name,
                                    entity=canonical_oqo.get_rows)

    from query_translation import oql_lang as _oql_lang
    from query_translation.x_query import effective_style, new_oql
    style = effective_style()
    from query_translation.oql_pipeline import render_pipeline_tree, stringify_pipeline
    core_text = None
    if style == "core":
        # OQL core v3 (oxjob #1555), previewed per request with ?oql_style=core
        from query_translation.oql_core import render_core
        try:
            core_text = render_core(canonical_oqo, resolver)
        except OQLError:
            core_text = None  # no core form (#3110 refuses on purpose): the legs below say so (oxjob #2348)
    # the new form beside the old until the flip (oxjob #1555, Jason 2026-10-13)
    x_new_oql = core_text or new_oql(canonical_oqo, resolver)
    if canonical_oqo.uses_pipeline:
        if core_text is not None:
            oql_output, oneline, oxurl = core_text, core_text, oxurl_output
        else:
            # The pipeline language (oxjob #1530): its own renderer; the builder tree
            # (oql_render_v2) doesn't know steps yet, so it's null and the website shows
            # the text. Plus the free check: limits, time estimate, price.
            try:
                oql_output, tree = render_pipeline_tree(canonical_oqo, resolver)
                oneline, oxurl = stringify_pipeline(tree), None
            except OQLError as e:
                # no pipeline form (one authorship's conditions say themselves only in the
                # core phrase, oxjob #2537): the core text stands in `x_new_oql`
                oql_output = oneline = oxurl = None
                warnings.append(ValidationError(type="oql_not_representable", message=e.message))
        out = {
            "oxurl": oxurl, "oql": oql_output, "oql_oneline": oneline, "x_new_oql": x_new_oql,
            "oql_render_v2": None, "oqo": canonical_oqo.to_dict(),
            "validation": {"valid": True, "errors": [], "warnings": [
                {"type": w.type, "message": w.message, "location": w.location}
                for w in warnings if w.type != "url_not_representable"]},
        }
        if canonical_oqo.uses_pipeline:
            out["check"] = _pipeline_check(canonical_oqo)
            if not out["check"]["valid"]:
                out["validation"]["valid"] = False
                out["validation"]["errors"] = [
                    {"type": x["error"], "message": f'{x["message"]} {x["fix"]}'.strip(),
                     "location": None} for x in out["check"]["limits"]]
        return out

    # ONE render walk (#566): oql_render v2 (oxjob #428) — OQO-faithful,
    # layout-bearing tree + logical `lines` projection — plus the canonical OQL
    # string it was laid out from. The v1 `oql_render` key was dropped (#566;
    # the GUI reads only `oql` + `oql_render_v2`).
    try:
        oql_render_v2, oql_output, oql_oneline = render_v2_and_oql(canonical_oqo, resolver=resolver)
    except OQLError as e:
        # No honest OQL form for this OQO (classic fuzzy `term~N`, oxjob #865):
        # omit the OQL legs and say why, as the oxurl leg does above.
        oql_render_v2, oql_output, oql_oneline = None, None, None
        if core_text is None:
            warnings.append(ValidationError(
                type="oql_not_representable", message=e.message
            ))
    if core_text is not None:
        # A plain query in the new form (oxjob #1555): only the text changes. The builder
        # tree stays (it is about the where-clause, in today's tokens), so the website's
        # no-code builder keeps working after the default flip.
        oql_output = oql_oneline = core_text
    elif _oql_lang._pipeline_style(canonical_oqo, style) and oql_output is not None:
        # A plain query in the pipeline style (or core's fallback): only the text changes. It keeps its
        # URL, the builder tree (which is about the where-clause, not the text
        # style) and today's executor, so no pipeline check.
        try:
            oql_output, tree = render_pipeline_tree(canonical_oqo, resolver)
            oql_oneline = stringify_pipeline(tree)
        except OQLError as e:
            oql_output, oql_oneline = None, None
            warnings.append(ValidationError(type="oql_not_representable", message=e.message))

    # Build response
    return {
        "oxurl": oxurl_output, "oql": oql_output, "oql_oneline": oql_oneline, "x_new_oql": x_new_oql,
        "oql_render_v2": oql_render_v2, "oqo": canonical_oqo.to_dict(), "validation": {
            "valid": True, "errors": [
                {"type": e.type, "message": e.message, "location": e.location}
                for e in validation_result.errors
            ], "warnings": [
                {"type": w.type, "message": w.message, "location": w.location}
                for w in warnings
            ]
        }
    }


def _pipeline_check(oqo: OQO) -> dict:
    """The free check for a pipeline-language OQO (oxjob #1530): every limit it hits
    with its fix, the estimated time against the 10 s budget, and the price. Runs
    cheap probes only (group counts), never the query."""
    from query_translation import analytics, walk_exec
    from query_translation.execution import _base_query_for, _resolve_entity
    from core.utils import get_data_version_connection
    try:
        connection = get_data_version_connection(request)
        if walk_exec.needs_walk(oqo):
            # walks and sets (oxjob #1535): one count per walk or set, never the walk
            return walk_exec.check(oqo, connection)
        fields_dict, index_name, _sort, _schema = _resolve_entity(oqo.get_rows, connection)
        base_query = _base_query_for(oqo, fields_dict, connection)
        return analytics.check(oqo, index_name=index_name, connection=connection,
                               fields_dict=fields_dict, base_query=base_query)
    except analytics.AnalyticsError as e:
        return {"valid": False, "limits": [e.to_dict()], "estimate": None,
                "cost": analytics.price(oqo)}
    except Exception as e:  # the check never 500s a translation
        return {"valid": True, "limits": [], "estimate": None, "cost": analytics.price(oqo),
                "note": f"the time estimate is unavailable: {e}"}


@blueprint.route("/query/natural-language/<path:natural_language_query>", methods=["GET"])
def get_natural_language_query(natural_language_query: str):
    """Translate a plain-English query to OQO via Claude tool-calling, then render
    all formats — the NL sibling of `/query/{oql,oxurl,oqo}/<q>`.

    Like the rest of this resource it is TRANSLATION ONLY (returns
    {oxurl, oql, oql_render_v2, oqo, validation} + meta); it does not execute. The
    client can run the returned `oqo` via the root execution endpoint (`/?oqo=`).

    Backed by `query_translation/nl_to_oqo.py` (oxjob #344, Claude Haiku 4.5 +
    prompt caching). Soft dependency: returns 503 if no CLAUDE_API_KEY /
    ANTHROPIC_API_KEY is configured, and 502 if the model returns no valid OQO.
    """
    import os

    if not (os.environ.get("CLAUDE_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")):
        return jsonify({"error": "natural-language translation is not configured "
                                 "(no Anthropic API key)"}), 503

    from query_translation.nl_to_oqo import nl_to_oqo

    start = time.time()
    try:
        result = nl_to_oqo(natural_language_query)
    except Exception as e:
        return jsonify({"error": f"natural-language translation failed: {e}"}), 502
    elapsed_ms = round((time.time() - start) * 1000, 1)

    if result.get("error") or not result.get("oqo"):
        # Includes the structured refusal path (e.g. collections out of scope).
        status = 422 if result.get("refused") else 502
        return jsonify({
            "oxurl": None, "oql": None, "x_new_oql": None, "oqo": None,
            "validation": {"valid": False,
                           "errors": [{"type": "nl_translation_error",
                                       "message": result.get("error") or "no OQO produced"}],
                           "warnings": []},
            "meta": {"timing": {"total_ms": elapsed_ms}},
        }), status

    oqo = OQO.from_dict(result["oqo"])
    validation_result = validate_oqo(oqo)
    response = render_all_formats(oqo, validation_result)
    response["meta"] = {"timing": {"total_ms": elapsed_ms},
                        "usage": result.get("usage")}
    return jsonify(response), 200
