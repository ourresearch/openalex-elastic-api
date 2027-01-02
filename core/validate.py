import logging
from urllib.parse import quote_plus

import settings
from core.default_corpus import PREVIEW_PARAM, default_corpus
from core.exceptions import APIQueryParamsError
from core.utils import is_field_class, map_filter_params, select_fields


# Search parameter prefixes that are accepted via dot notation
SEARCH_PARAM_PREFIX = "search."
VALID_SEARCH_TYPES = [
    "search", "search.semantic", "search.exact",
    "search.title", "search.title.exact",
    "search.title_and_abstract", "search.title_and_abstract.exact",
    "search.title_abstract_keywords", "search.title_abstract_keywords.exact",
]


def validate_params(request, extra_valid_params=()):
    # `extra_valid_params` lets a view accept endpoint-specific top-level params
    # (e.g. `corpus` is works-only, oxjob #763) without loosening the shared
    # allowlist — every other endpoint keeps the stock "not a valid parameter"
    # 400 for those spellings.
    # NOTE: an upstream edge-validation layer in the `openalex-api-proxy`
    # Cloudflare Worker (src/f1Validation.ts, oxjob #194) fast-fails a few
    # request shapes BEFORE they ever reach this code — e.g. the `limit=`
    # param typo and raw (unescaped) commas in `filter=...search:` values.
    # Those requests 400 at the edge with `error_source: openalex-api-proxy`
    # and an `x-openalex-edge-reject` header, so if a "should-work" request is
    # being rejected and you can't find why here, check the proxy. The Worker
    # is the source of truth for that list; it intentionally mirrors only a
    # subset of the rules below (the edge may only reject what this origin
    # would also reject), and this `valid_params` allowlist WILL drift from it.
    valid_params = [
        "apc_sum",
        "api-key",
        "api_key",
        "cited_by_count_sum",
        "cursor",
        "data_version",
        "data-version",
        "filter",
        "format",
        "include_xpac",
        "include-xpac",
        "group_by",
        "group-by",
        "group_bys",
        "group-bys",
        "mailto",
        "page",
        "per_page",
        "per-page",
        "q",
        "sample",
        "seed",
        "search",
        "select",
        "sort",
        "warm",
    ]
    valid_params = sorted(set(valid_params) | set(extra_valid_params))
    hidden_valid_params = ["bypass_cache"]
    for arg in request.args:
        # Accept any search.* param (dot notation)
        if arg.startswith(SEARCH_PARAM_PREFIX):
            if arg not in VALID_SEARCH_TYPES:
                raise APIQueryParamsError(
                    f"'{arg}' is not a valid search parameter. "
                    f"Valid search parameters are: {', '.join(VALID_SEARCH_TYPES)}."
                )
            continue
        if arg not in valid_params and arg not in hidden_valid_params:
            # Catch deprecated semantic=true parameter
            if arg == "semantic":
                raise APIQueryParamsError(
                    "The semantic=true parameter is deprecated. "
                    "Use search.semantic=your+query instead."
                )
            raise APIQueryParamsError(
                f"{arg} is not a valid parameter. Valid parameters are: {', '.join(valid_params)}."
            )
    data_version = request.args.get('data_version') or request.args.get('data-version')
    if data_version == '1':
        raise APIQueryParamsError(
            "data-version=1 is deprecated and no longer supported. "
            "Please remove the data-version parameter to use the current version of the API."
        )
    if any(
        [
            "host_venue" in value or "alternate_host_venues" in value
            for value in request.args.values()
        ]
    ):
        raise APIQueryParamsError(
            "host_venue and alternate_host_venues are deprecated in favor of locations. "
            "Read more here: https://groups.google.com/g/openalex-users/c/rRf34GRr-Oo"
        )
    validate_filter_param(request)
    validate_select_param(request)
    validate_sample_param(request)
    validate_search_param(request)
    validate_q_param(request)
    xpac_controls(request)  # include_xpac=banana answers a 400 on every endpoint (oxjob #2140)
    if PREVIEW_PARAM in request.args:
        default_corpus()  # preview=banana answers a 400 (oxjob #1437)


def validate_q_param(request):
    """`q` narrows the group_by keys; without group_by it did nothing and the list answered every
    record (oxjob #2140). Say what to use instead."""
    q = (request.args.get("q") or "").strip()
    has_group_by = any(request.args.get(p) for p in ("group_by", "group-by", "group_bys", "group-bys"))
    if q and q != "''" and not has_group_by:
        entity = request.path.strip("/").split("/")[-1] or "works"
        quoted = quote_plus(q)
        raise APIQueryParamsError(
            f"q only filters the keys of a group_by, and this request has no group_by. "
            f"To search {entity}, use search= (/{entity}?search={quoted}); for type-ahead, use "
            f"/autocomplete/{entity}?q={quoted}."
        )


XPAC_PARAMS = ("include_xpac", "include-xpac")


def xpac_flag_value(value, name="include_xpac"):
    """True or False for an include_xpac value, in any case; a JSON 400 for anything else
    (oxjob #2140: `include_xpac=True` read as false and `include_xpac:banana` as nothing)."""
    v = (value or "").strip().strip('"').lower()
    if v == "true":
        return True
    if v in ("false", ""):
        return False
    raise APIQueryParamsError(
        f"{name} takes true or false, not '{value}'. include_xpac=true adds expansion works "
        f"to the results; corpus=all does the same and is the preferred spelling."
    )


def has_xpac_clause(filter_string):
    """True when a filter string may hold an include_xpac clause (cheap test before parsing it)."""
    return "include_xpac:" in filter_string or "include-xpac:" in filter_string


def xpac_controls(request):
    """(requested, named): whether the request asks for expansion works too, and whether it names
    include_xpac at all, as the parameter or as an `include_xpac:` filter clause (oxjob #2140: the
    clause was accepted with any value and did nothing)."""
    pairs = [(name, value) for name in XPAC_PARAMS if (value := request.args.get(name)) is not None]
    filter_string = request.args.get("filter") or ""
    if has_xpac_clause(filter_string):  # map_filter_params spells include-xpac as include_xpac
        pairs += [(key, value) for clause in map_filter_params(filter_string)
                  for key, value in clause.items() if key == "include_xpac"]
    flags = [xpac_flag_value(value, name) for name, value in pairs]  # every value is checked
    return any(flags), bool(pairs)


def xpac_choice(request):
    """True or False as the request's include_xpac says (either spelling, or the filter clause; true wins over false),
    None when it gives none or an empty one. False asks for expansion works to be left out (oxjob #1437)."""
    requested, named = xpac_controls(request)
    if requested or not named:
        return requested or None
    said = [request.args.get(name) for name in XPAC_PARAMS] + [
        value for clause in map_filter_params(request.args.get("filter")) or [] for key, value in clause.items()
        if key == "include_xpac"]
    return False if any((value or "").strip().strip('"') for value in said) else None


def validate_filter_param(request):
    if request.url.count("?filter=") + request.url.count("&filter=") > 1:
        raise APIQueryParamsError(
            "Only one filter parameter is allowed. "
            "Your URL contains filters like: /works?filter=publication_year:2020&filter=is_open_access:true. "
            "Combine and separate filters with a comma, like: /works?filter=publication_year:2020,is_open_access:true."
        )


def validate_select_param(request):
    if (
        "group_by" in request.args or "group-by" in request.args
    ) and select_fields(request):  # an empty select= is no select (oxjob #1913)
        raise APIQueryParamsError("select does not work with group_by.")


def validate_sample_param(request):
    if "sample" in request.args:
        try:
            int(request.args.get("sample"))
        except ValueError:
            raise APIQueryParamsError("sample must be an integer.")

    if "sample" in request.args and int(request.args.get("sample")) > 10000:
        raise APIQueryParamsError("Sample size must be less than or equal to 10,000.")

    if "seed" in request.args and "sample" not in request.args:
        raise APIQueryParamsError(
            "You must include the sample parameter when using a seed value."
        )
    if "sample" in request.args:
        # before the seed check below, so a grouped sample isn't first told to add a seed (oxjob #2033)
        args = request.args
        validate_sample_group_by({
            "sample": int(args.get("sample")),
            "group_by": args.get("group_by") or args.get("group-by"),
            "group_bys": args.get("group_bys") or args.get("group-bys"),
            "apc_sum": args.get("apc_sum"),
            "cited_by_count_sum": args.get("cited_by_count_sum"),
        }, door="url")
        validate_sample_sort({"sample": int(args.get("sample")), "sort": args.get("sort")}, door="url")

    if (
        "sample" in request.args
        and ("page" in request.args and int(request.args.get("page")) > 1)
        and "seed" not in request.args
    ):
        raise APIQueryParamsError(
            "A seed value is required when paginating through samples of results. "
            "Without a seed value, you may receive duplicate results between pages. Add a seed value like this: "
            "/works?sample=100&seed=123&page=2"
        )


def validate_sample_cursor(params):
    """sample with a cursor bigger than one page (oxjob #2003): a random sample's hits carry no sort values, so the
    first page can't hand out a next cursor, and a cursor walk stopped after one page with nothing saying so. Both
    doors call this (parse_params for URLs, the OQL executor for OQL). A sample that fits on one page is fine."""
    sample, cursor = params.get("sample"), params.get("cursor")
    per_page = params.get("per_page") or 25
    if sample and cursor and sample > per_page:
        raise APIQueryParamsError(
            f"cursor paging doesn't work with sample: the walk would stop after the first {per_page} of the {sample} "
            f"sampled results. Page through the sample with a seed and page numbers instead: "
            f"sample={sample}&seed=42&per_page={min(sample, 200)}&page=1, then page=2 and so on."
        )


def validate_sample_group_by(params, door):
    """A sample with a group by, or with the citation and APC sums (oxjob #2033). A sample is a random order with the
    count cut to N; groups and sums always count every match. Together they answered count N beside groups adding up
    to the whole set: the URL door refused group_by, the OQL door refused nothing."""
    sample = params.get("sample")
    if sample and any(params.get(k) for k in ("group_by", "group_bys", "apc_sum", "cited_by_count_sum")):
        # one line per refusal, so the count after shipping can be read in the logs (OQL bodies aren't logged)
        logging.getLogger(__name__).warning("sample with group_by refused (oxjob #2033) door=%s", door)
        raise APIQueryParamsError(
            f"sample doesn't work with group_by: the groups would count every match, not the {sample} sampled "
            f"results. Drop sample to group every match, or drop group_by to get the {sample} sampled results "
            f"themselves."
        )


def validate_sample_sort(params, door):
    """A sample with a sort (oxjob #2444). A sample is a random order, so a sort beside it was dropped: the URL door
    refused it, the OQL door (a `sort` beside the query, or the OQO's sort_by) answered in random order while its echo
    named the sort."""
    sample, sort = params.get("sample"), params.get("sort")
    if sample and sort:
        # one line per refusal, so the count after shipping can be read in the logs (OQL bodies aren't logged); the
        # sort says whether a caller sends a default-looking order (relevance_score:desc) or one a person picked
        said = ",".join(f"{k}:{v}" for k, v in sort.items()) if isinstance(sort, dict) else str(sort)
        logging.getLogger(__name__).warning("sample with sort refused (oxjob #2444) door=%s sort=%s", door, said[:80])
        raise APIQueryParamsError(
            f"sample doesn't work with sort: a sample comes back in random order, so the sort would be ignored. "
            f"Drop sort to get the {sample} sampled results in random order, or drop sample to sort every match."
        )


def validate_sample_view(params, door="url"):
    """What a sample can be combined with, for both doors (parse_params for URLs, the OQL executor for OQL)."""
    validate_sample_group_by(params, door)
    validate_sample_sort(params, door)
    validate_sample_cursor(params)


def validate_semantic_view(params):
    """Semantic search returns the closest matches by meaning, in that order (oxjob #2003): a sort or a sample used to
    be dropped without a word. Called by vector_semantic_search, which both doors (URL and OQL) end in."""
    sort = params.get("sort")
    if sort and sort != {"relevance_score": "desc"}:
        raise APIQueryParamsError(
            "sort doesn't work with search.semantic, which always lists the closest matches by meaning first. "
            "Drop sort, or use search= (or search.title_and_abstract=) to sort matches by another field."
        )
    if params.get("sample"):
        raise APIQueryParamsError(
            "sample doesn't work with search.semantic, which returns the closest matches by meaning (at most 50). "
            "Drop sample, or use search= with sample to get a random sample of matches."
        )


def validate_search_param(request):
    # Collect all search params present in the request
    search_params_present = []
    if "search" in request.args:
        search_params_present.append("search")
    for arg in request.args:
        if arg.startswith(SEARCH_PARAM_PREFIX):
            search_params_present.append(arg)

    # Note: duplicate param names (e.g. search.title=X&search.title=Y) are
    # deduplicated by the Cloudflare API proxy before reaching Flask, so
    # Flask only ever sees one value per param name. No validation needed here.

    # Cap at one per valid search type
    if len(search_params_present) > len(VALID_SEARCH_TYPES):
        raise APIQueryParamsError(
            f"Maximum {len(VALID_SEARCH_TYPES)} search parameters per request. "
            f"You provided {len(search_params_present)}."
        )

    # Semantic search cannot be combined with other search types
    if "search.semantic" in search_params_present and len(search_params_present) > 1:
        raise APIQueryParamsError(
            "search.semantic cannot be combined with other search parameters. "
            "Use search.semantic alone."
        )

    # Same scope with different types not allowed
    # (e.g. search.title + search.title.exact)
    scopes_seen = {}
    for param in search_params_present:
        scope, search_type = _parse_search_param_name(param)
        if scope in scopes_seen and scopes_seen[scope][0] != search_type:
            raise APIQueryParamsError(
                f"Cannot use both stemmed and exact search on the same scope: "
                f"'{scopes_seen[scope][1]}' and '{param}'."
            )
        scopes_seen[scope] = (search_type, param)

    # Validate each search value
    for param in search_params_present:
        search_value = request.args.get(param)
        if search_value:
            # `!` was rejected here too until oxjob #633. A LEADING `!` is now the
            # negation operator on this door as well (`?search.title=!dog`), matching the
            # filter door so the two spellings of one query stop disagreeing; it is peeled
            # in core/shared_view.py before the query is built. A mid-value `!` is literal
            # text (escape_undocumented_lucene).
            #
            # `|` (OR) was rejected here until #633 item 1 — kept banned only so the
            # filter door's empty-OR-operand bug (`…search:cancer|` = the whole index)
            # would not spread to a second door. Both doors now 400 the empty operand
            # instead, and this door composes OR in
            # core/shared_view.py:build_search_value_query, so `?search.title=dog|cat`
            # means the same query as `filter=display_name.search:dog|cat`.
            # `search.semantic` is excluded: it is a natural-language door with no value
            # operators — a `|` there is literal text.
            if param != "search.semantic" and "|" in search_value:
                for operand in search_value.split("|"):
                    if operand.startswith("!"):
                        operand = operand[1:]
                    if not operand.strip():
                        raise APIQueryParamsError(
                            f"Search value contains an empty OR operand "
                            f"('{search_value}'). Remove the stray | (or supply a "
                            f"value on each side of it)."
                        )


def _parse_search_param_name(param_name):
    """Extract (scope, search_type) from a search parameter name.

    search                          -> ("bare", "default")
    search.exact                    -> ("bare", "exact")
    search.semantic                 -> ("semantic", "semantic")
    search.title                    -> ("title", "default")
    search.title.exact              -> ("title", "exact")
    search.title_and_abstract       -> ("title_and_abstract", "default")
    search.title_and_abstract.exact -> ("title_and_abstract", "exact")
    search.title_abstract_keywords  -> ("title_abstract_keywords", "default")
    """
    if param_name == "search":
        return "bare", "default"
    if param_name == "search.exact":
        return "bare", "exact"
    if param_name == "search.semantic":
        return "semantic", "semantic"

    rest = param_name[len("search."):]
    if rest.endswith(".exact"):
        return rest[:-len(".exact")], "exact"
    return rest, "default"


def validate_export_format(export_format):
    valid_formats = ["csv", "json", "xlsx"]
    if export_format and export_format.lower() not in valid_formats:
        raise APIQueryParamsError(f"Valid formats are {', '.join(valid_formats)}")


# Numeric (RangeField) columns that ARE groupable, by exception — every other
# RangeField is rejected by `group_by_rejection` below. Module-level so the
# properties catalog can derive the `group_by` capability from the same list
# the request-time validator enforces (#450 — one source of truth).
GROUP_BY_RANGE_FIELD_EXCEPTIONS = [
    "apc_usd",
    "apc_list.value",
    "apc_list.value_usd",
    "apc_paid.value",
    "apc_paid.value_usd",
    "authors_count",
        "cited_by_count",
        "cited_by_percentile_year.min",
        "cited_by_percentile_year.max",
        "concepts_count",
        "domain.id",
        "end_year",
        "field.id",
        "fields.id",
        "hierarchy_level",
        "awards_count",
        "level",
        "countries_distinct_count",
        "institutions_distinct_count",
        "locations_count",
        "primary_topic.domain.id",
        "primary_topic.subfield.id",
        "primary_topic.field.id",
        "publication_year",
        "referenced_works_count",
        "start_year",
        "subfield.id",
        "subfields.id",
        "summary_stats.2yr_mean_citedness",
        "summary_stats.h_index",
        "summary_stats.i10_index",
        "topics.domain.id",
        "topics.subfield.id",
        "topics.field.id",
        "works_count",
    ]


def group_by_rejection(field):
    """The request-independent reason this field can NEVER be a group_by
    dimension (the exact error message `validate_group_by` raises), or None when
    the field is groupable. Split out (#450) so the properties catalog derives
    each property's `group_by` capability from the SAME rule the request-time
    validator enforces — the two cannot drift. Request-dependent rules (the
    cursor × boolean interaction) stay in `validate_group_by`."""
    if field.filter_refusal:  # no record stores it: its groups were silently empty (oxjob #1901)
        return f"Cannot group by {field.param}: {field.filter_refusal}"
    if field.group_by_refusal:  # its stored values leave most records out (oxjob #2065)
        return f"Cannot group by {field.param}: {field.group_by_refusal}"
    if (
        type(field).__name__ == "DateField"
        or type(field).__name__ == "DateTimeField"
        or (
            is_field_class(field, "RangeField")
            and field.param not in GROUP_BY_RANGE_FIELD_EXCEPTIONS
            and not getattr(field, "groupable", False)   # a field may say so itself (clinical trials' years)
        )
        or is_field_class(field, "SearchField")   # its subclasses too (clinical trials' searches, oxjob #3262)
    ):
        return "Cannot group by date, number, or search fields."
    if type(field).__name__ == "JoinField":
        return (
            f"Cannot group by {field.param}: it is looked up from the related "
            f"{field.target_entity} at query time. Group by {field.local_field} instead."
        )
    # referenced_works was refused here from 2022 "because it times out"; its alias
    # `cites` always grouped. With execution_hint map (buckets._MAP_HINT_FIELDS,
    # analytics.plan_levels) MIT 2023 answers in ~1 s, so the canonical column
    # groups too and the `group_by=cites` echo runs (oxjob #1513).
    if field.param in settings.DO_NOT_GROUP_BY:
        return f"Cannot group by {field.param}."
    return None


def validate_group_by(field, params):
    rejection = group_by_rejection(field)
    if rejection:
        raise APIQueryParamsError(rejection)
    elif type(field).__name__ == "BooleanField" and params.get("cursor"):
        raise APIQueryParamsError(
            "Cannot use cursor pagination when grouping fields that return true or false."
        )
