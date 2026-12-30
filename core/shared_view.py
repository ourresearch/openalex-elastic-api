import dataclasses
import urllib.parse
from collections import OrderedDict

from elasticsearch.exceptions import RequestError
from elasticsearch_dsl import Search

import settings
from core import es_response_cache, merged_ids, rerank
from core.cursor import drop_peeked_hit, get_next_cursor, handle_cursor, peek_one_more, shards_failed
from core.elided_articles import built_within, filter_languages
from core.exceptions import APIPaginationError, APIQueryParamsError
from core.filter import filter_records
from core.group_by.results import (
    outer_group_drops_buckets,
    get_group_by_results,
    get_nested_group_by_results,
    calculate_group_by_count,
    calculate_nested_group_by_count,
)
from core.group_by.filter import filter_group_by
from core.group_by.utils import (
    parse_group_by,
    parse_group_by_dimensions,
    is_multi_dim_group_by,
)
from core.group_by.search import search_group_by_strings_with_q
from core.group_by.buckets import (
    add_meta_sums,
    create_group_by_buckets,
    create_nested_group_by_buckets,
)
from core.knn import KNNQueryWithFilter
from core.paginate import get_pagination
from core.params import parse_params
from core.preference import (
    clean_preference,
    combine_preferences,
    pin_paged_list,
    set_preference_for_filter_search,
)
from core.search import SearchOpenAlex, check_is_search_query, full_search_query, full_search_query_exact, scoped_search_query, works_citation_scaling, works_keyword_search_query, wildcard_chars_as_punctuation, strip_singleton_wildcard_quotes, validate_search_terms, validate_top_level_search_wildcard
from core.search_variants import follow_cursor
from core.semantic_search import embed_query, VECTOR_FIELD
from core.sort import (
    get_sort_fields,
    sort_with_cursor,
    sort_with_sample,
    with_tie_break,
)
from core.utils import get_data_version_connection, get_field, select_fields
from core.validate import xpac_controls
from core.vector_index import vector_semantic_search


def shared_view(request, fields_dict, index_name, default_sort, connection=None, default_filters=None, extra_valid_params=()):
    """Primary function used to search, filter, and aggregate across all entities."""
    if connection is None:
        connection = get_data_version_connection(request)
    params = parse_params(request, extra_valid_params)
    follow_cursor(params)  # a cursor page runs the query its walk started with (oxjob #4131)
    params["select"] = select_fields(request)  # for set_source; the view has checked the names

    # Merge default filters with user filters
    if default_filters:
        if params["filters"] is None:
            params["filters"] = default_filters
        else:
            # Add default filters that aren't already specified by user
            params["filters"] = default_filters + params["filters"]

    # Two-phase semantic search via dedicated vector index
    is_semantic = (
        params.get("search_type") == "semantic"
        and params.get("search")
        and params["search"] != '""'
        and index_name.lower().startswith("works")
    )
    if is_semantic and settings.USE_VECTOR_INDEX:
        if rerank.rerank_requested(request):
            raise APIQueryParamsError(rerank.SEMANTIC_REFUSAL)  # oxjob #2003: was dropped without a word
        return with_shed_note(attach_merged_ids(vector_semantic_search(params, index_name, connection)), request)

    # rerank=true (oxjob #1521): Jev reorders the top 100 of a relevance-sorted works
    # search. A rerank cursor ("rr.") implies it, so a walk that started reranked
    # stays consistent even if a later request drops the param.
    rerank_on = index_name.lower().startswith("works") and (
        rerank.rerank_requested(request) or rerank.is_rerank_cursor(params.get("cursor"))
    )
    if rerank_on:
        rerank.validate(params, index_name)
        got = None
        if getattr(settings, "RERANK_ENABLED", True):
            got = rerank.reranked_response(
                request, params, index_name,
                lambda p: construct_query(p, fields_dict, index_name, default_sort, connection).params(timeout="5s"),
            )
        if got is not None:
            response, meta_overrides = got
            result = format_response(response, params, index_name, fields_dict, None, connection)
            result["meta"].update(meta_overrides)
            attach_merged_ids(result)
            attach_x_query(result, request, index_name)
            return result
        if rerank.is_rerank_cursor(params.get("cursor")):
            # RERANK_ENABLED is off mid-walk: the reranked window can't be served.
            raise APIPaginationError("This cursor came from a reranked search, and rerank is off right now. Start again with cursor=*.")

    s = construct_query(params, fields_dict, index_name, default_sort, connection)
    response = execute_search(s, params)
    result = format_response(response, params, index_name, fields_dict, s, connection)
    if rerank_on:
        result["meta"].update(reranked=False, rerank_reason=rerank.skip_reason(params))
    else:
        with_shed_note(result, request)
    attach_merged_ids(result)
    attach_x_query(result, request, index_name)
    if settings.DEBUG:
        print(s.to_dict())
    return result


def with_shed_note(result, request):
    """meta.reranked false + rerank_reason search_busy when the proxy shed this request's rerank (oxjob #2003)."""
    note = rerank.shed_note(request)
    if note and isinstance(result, dict) and "meta" in result:
        result["meta"].update(note)
    return result


def attach_merged_ids(result):
    """meta.merged_ids (oxjob #1975): each merged-away ID the request's filters named, with the surviving ID it was
    read as, so a batched lookup (`filter=openalex_id:A1|A2`) can map each record back to the ID it asked for
    (IDfuse, ZD 26415). Same names as the snapshot's merged_ids.csv.gz. Present only when a filter named one."""
    pairs = merged_ids.resolved_in_request()
    if pairs and isinstance(result, dict) and "meta" in result:
        result["meta"]["merged_ids"] = pairs
    return result


def attach_x_query(result, request, index_name):
    """Attach the private `meta.x_query` echo {oql, oqo, url} so the GUI can source
    its chip state from the server's canonical query object instead of re-parsing
    the route (oxjob #378). The corresponding MetaSchema `x_query` pass-through
    field lets it survive marshmallow's `.dump()`.

    Best-effort: x_query is additive metadata, so any failure here just omits it —
    it must never break a results response (this is the hot path serving every
    entity query).

    Built from the RAW request args, not `params`: `params["filters"]` folds in
    server-injected defaults (e.g. `is_xpac:false`), but x_query must mirror the
    user's own query so the chips match what the user typed.

    `entity_resolver` is left as None (default) on this path — resolving entity
    display names would add per-request ES lookups to every SERP call. The
    legacy-path `oql` therefore renders bare IDs; that's fine because the client
    sources chips from `url`, and the "too complex → view as OQL" card (which is
    the only consumer of `oql`) only appears when `url is None`, which never
    happens for a query that arrived as a URL.

    Known gap: the two-phase semantic search path returns earlier and never
    reaches here. (The scoped-search family — `search.exact`, `search.title`,
    `search.title_and_abstract`, and their `.exact` variants — IS threaded
    since oxjob #633; before that a scoped search echoed as bare `works`, a
    whole-corpus silent mis-scope for every x_query consumer.)
    """
    try:
        if not isinstance(result, dict) or "meta" not in result:
            return
        # Imported lazily, at request time: `query_translation/__init__` imports
        # `views`, which imports back from `core.shared_view`, so a module-level
        # import here deadlocks when shared_view is the entry point of the import
        # graph. By call time everything is fully initialized.
        from query_translation.url_parser import parse_url_to_oqo
        from query_translation.x_query import build_x_query

        # shortcut: an index's first word names its entity, which cuts hyphenated ones (link-types reads as
        # "link"); clinical trials name theirs here (oxjob #3262). A map for every hyphenated entity is the fix.
        entity_type = {settings.CLINICAL_TRIALS_INDEX: "clinical-trials"}.get(index_name) or index_name.split("-")[0]
        if not entity_type:
            return
        group_by_string = (
            request.args.get("group_by") or request.args.get("group-by")
            or request.args.get("group_bys") or request.args.get("group-bys")
        )
        oqo = parse_url_to_oqo(
            entity_type=entity_type,
            filter_string=request.args.get("filter"),
            sort_string=request.args.get("sort"),
            sample=request.args.get("sample", type=int),
            group_by_string=group_by_string,
            select_string=request.args.get("select"),
            seed=request.args.get("seed"),
            per_page=request.args.get("per-page", type=int)
            or request.args.get("per_page", type=int),
            page=request.args.get("page", type=int),
            cursor=request.args.get("cursor"),
            search_string=request.args.get("search"),
            semantic_search_string=request.args.get("search.semantic"),
            # The scoped-search family (validate.py 400s any other `search.*`
            # spelling before we get here, so this can't pick up junk keys).
            # `search.semantic` is excluded — it's threaded separately above.
            scoped_searches={
                p: request.args.get(p)
                for p in (
                    "search.exact",
                    "search.title",
                    "search.title.exact",
                    "search.title_and_abstract",
                    "search.title_and_abstract.exact",
                    "search.title_abstract_keywords",
                    "search.title_abstract_keywords.exact",
                )
                if request.args.get(p)
            }
            or None,
            include_xpac=xpac_controls(request)[0],  # parameter or filter clause (oxjob #2140)
            # Top-level `corpus=` REST param (works-only, oxjob #763). The view
            # has already 400'd invalid values and corpus+xpac combos by the
            # time a result exists to attach x_query to.
            corpus=request.args.get("corpus"),
        )
        group_bys = request.args.get("group_bys") or request.args.get("group-bys")
        if group_bys and "," in group_bys and group_by_string == group_bys:
            # independent groups per field: the parser read them as one nested split
            result["meta"]["x_query"] = _independent_groups_echo(
                build_x_query(dataclasses.replace(oqo, group_by=[])), group_bys)
        else:
            result["meta"]["x_query"] = build_x_query(oqo)
    except Exception:
        # Additive metadata only — never let it break the results response.
        pass


def _independent_groups_echo(x_query, group_bys):
    """The echo of `group_bys=a,b` (one list of groups per field, side by side),
    built from the query without the split. OQL has no form for independent groups
    (`by a and b` nests them; #1512, 2026-10-03), so it carries no OQL and says why
    (oxjob #1513); the URL keeps `group_bys`."""
    x_query = dict(
        x_query, oql=None, x_new_oql=None, order=None, order_default=False,
        oql_unavailable="group_bys returns separate groups for each field; OQL has no "
                        "form for that (`by a and b` nests the groups). Ask for each "
                        "field on its own.",
    )
    if x_query.get("url"):
        sep = "&" if "?" in x_query["url"] else "?"
        x_query["url"] += f"{sep}group_bys={urllib.parse.quote(group_bys, safe=':, |')}"
    return x_query


@built_within(lambda params, *_, **__: filter_languages(params.get("filters")))
def construct_query(params, fields_dict, index_name, default_sort, connection):
    s = Search(index=index_name, using=connection)

    s = set_source(index_name, s, params.get("select"))

    s = set_size(params, s)

    s = set_cursor_pagination(params, s)

    is_semantic = (
        params.get("search_type") == "semantic"
        and params.get("search")
        and params["search"] != '""'
        and index_name.lower().startswith("works")
    )

    if is_semantic:
        s = add_semantic_search(params, fields_dict, s)
    else:
        s = add_search_query(params, index_name, s)
        s = apply_filters(params, fields_dict, s)

    s = apply_sorting(params, fields_dict, default_sort, index_name, s)

    s = apply_grouping(params, fields_dict, s)

    s = filter_group_with_q(params, fields_dict, s)

    s = add_meta_sums(params, index_name, s)

    s = add_highlighting(params, index_name, s)

    return s


def set_source(index_name, s, select=None):
    """Which _source fields Elasticsearch returns. `select`: the result fields the request names, or None for all;
    on works only those are fetched when settings.WORKS_SELECT_SOURCE is on (oxjob #4131)."""
    if index_name.startswith("works"):
        if select and settings.WORKS_SELECT_SOURCE:
            from works.schemas import source_fields  # at call time: the works package imports this module
            s = s.source(includes=source_fields(select))
        s = s.source(
            excludes=[
                "abstract",
                "embeddings",
                "fulltext",
                "authorships_full",
                "locations_full",
                "vector_embedding",
                # oxjob #1300: removed from the API 2026-11-02; docs written before then still
                # carry it until the next works rebuild.
                "sustainable_development_goals_aurora",
            ]
        )
    elif index_name.startswith("funder-search"):
        s = s.source(excludes=["html"])
    return s


def set_size(params, s):
    # Set track_total_hits to true to get accurate counts beyond 10k for all queries
    if params["group_by"]:
        s = s.extra(size=0, track_total_hits=True)
    else:
        s = s.extra(size=params["per_page"], track_total_hits=True)
    return s


def set_cursor_pagination(params, s):
    if not params["group_by"]:
        s = handle_cursor(params["cursor"], params["page"], s)
    return s


def citation_boost_needed(params):
    """Whether the citation boost can affect the response.

    The boost only matters when results are ranked by relevance _score. When the
    response can't read _score for ordering (aggregation, sample-as-filter, or an
    explicit non-relevance sort), wrapping the query in citation_boost_query is
    wasted scoring work — skip it. See oxjob #520.
    """
    if params["group_by"]:
        # aggregation, size=0 → hits not returned, _score never read
        return False
    if params["sample"]:
        # search applied as filter; ordering is random_score
        return False
    if params["sort"]:
        # explicit sort overrides relevance unless it asks for relevance_score
        return "relevance_score" in params["sort"]
    # no sort + search → default sort leads with _score
    return True


def split_leading_negation(search_str):
    """Peel a leading `!` off a top-level search value (oxjob #633).

    Returns `(negated, remaining_value)`. The param door mirrors the filter door's
    operator — `?search.title=!dog` means the same query as
    `?filter=display_name.search:!dog` — so the two spellings of one query stop giving
    two different answers (the filter door negated, the param door 400'd).

    Only a LEADING `!` is the operator. A mid-value `!` is literal text, escaped by
    `escape_undocumented_lucene`; the documented way to negate mid-query is `NOT`.
    `!` alone is not a negation of nothing — it leaves an empty value, so it is left
    untouched for the normal empty-value handling to deal with.
    """
    if search_str and search_str.startswith("!") and search_str[1:].strip():
        return True, search_str[1:]
    return False, search_str


def _negate(query):
    """NOT <query> — the same shape core/filter.py uses for a negated filter value."""
    from elasticsearch_dsl import Q

    return ~Q("bool", must=query)


def _build_one_search_operand(
    index_name, query_str, search_scope, search_type, skip_citation_boost
):
    """Validate + build the query for ONE search operand (no `!`/`|` operators left)."""
    # A title's `?` (or a lone `*`) is punctuation, not a wildcard (oxjob #1327); done first so the
    # validators, the text query and the keyword lookup all read the same text.
    # On works a multi-word search is also read as pasted text: a starred title, a Markdown
    # reference (oxjob #2201).
    pasted = None
    if index_name.lower().startswith("works"):
        pasted = "exact" if search_type == "exact" else "stemmed"
    query_str = wildcard_chars_as_punctuation(query_str, pasted=pasted)
    validate_search_terms(query_str)

    if search_scope and not index_name.lower().startswith("works"):
        raise APIQueryParamsError(
            f"search.{search_scope} is only supported for /works."
        )

    # #364: a wildcard on the stemmed top-level search returns wrong
    # results; require &search_type=exact (or the default.search.exact
    # filter). search_scope=... with search_type=exact also routes no-stem.
    validate_top_level_search_wildcard(
        query_str, index_name, is_exact=(search_type == "exact")
    )

    if search_scope:
        return scoped_search_query(
            query_str, search_scope, search_type,
            skip_citation_boost=skip_citation_boost,
        )
    if index_name.lower().startswith("works") and getattr(settings, "SEARCH_KEYWORDS", True):
        # search= / search.exact= on works: title + abstract + fulltext + keywords
        # (oxjob #1521); SEARCH_KEYWORDS=false reverts to text only.
        return works_keyword_search_query(
            query_str, search_type, with_fulltext=True,
            skip_citation_boost=skip_citation_boost,
        )
    if search_type == "exact" and index_name.lower().startswith("works"):
        return full_search_query_exact(
            query_str, skip_citation_boost=skip_citation_boost
        )
    return full_search_query(
        index_name, query_str, skip_citation_boost=skip_citation_boost
    )


def _scaling_for(index_name):
    return works_citation_scaling() if index_name.lower().startswith("works") else "sqrt"


def build_search_value_query(
    index_name, value, search_scope, search_type, skip_citation_boost=False
):
    """Build the query for one search PARAM value, with the same value operators
    as the filter door (core/filter.py:handle_or_query), so the two spellings of
    one query agree (oxjob #633):

    - a leading `!` negates the whole value (`?search.title=!dog`);
    - `|` is OR (`?search.title=dog|cat`) — lifted as part of #633 item 1; it was
      rejected on this door only so the filter door's empty-OR-operand bug would
      not spread here, and both doors now 400 an empty operand instead;
    - `!a|b` / `!a|!b` = NOT (a OR b), the filter door's whole-list negation; a
      non-leading `!` on an OR operand is the same error the filter door raises.
    """
    from elasticsearch_dsl import Q

    negated, value = split_leading_negation(value)

    if "|" not in value:
        query = _build_one_search_operand(
            index_name, value, search_scope, search_type, skip_citation_boost
        )
        return _negate(query) if negated else query

    or_queries = []
    for operand in value.split("|"):
        if operand.startswith("!"):
            if not negated:
                raise APIQueryParamsError(
                    f"The ! operator can only be used at the beginning of an OR "
                    f"query. Problem value: {operand}"
                )
            operand = operand[1:]
        # An empty operand would build match_all() and swallow the whole index —
        # the filter-door bug this door's `|` ban existed to contain (#633 item
        # 1). validate.py already 400s it for request args; this covers direct
        # callers.
        if not operand.strip():
            raise APIQueryParamsError(
                f"Search value contains an empty OR operand ('{value}'). Remove "
                f"the stray | (or supply a value on each side of it)."
            )
        or_queries.append(
            _build_one_search_operand(
                index_name, operand, search_scope, search_type,
                skip_citation_boost=True,
            )
        )
    combined = Q("bool", should=or_queries, minimum_should_match=1)
    if negated:
        return _negate(combined)
    if skip_citation_boost:
        return combined
    return SearchOpenAlex.citation_boost_query(combined, scaling_type=_scaling_for(index_name))


def add_search_query(params, index_name, s):
    searches = params.get("searches", [])
    skip_boost = not citation_boost_needed(params)

    if len(searches) <= 1:
        # Single search (or no search) — existing behavior unchanged
        if params["search"] and params["search"] != '""':
            # Quotes around a single word are a no-op (the OCS contract: quotes only
            # constrain multi-word adjacency/order), so a single-word wildcard like
            # `"machin*"` is unwrapped to `machin*` and runs on the no-stem field
            # instead of being rejected. Multi-word phrases / proximity are untouched.
            # zd#9063
            search_str = strip_singleton_wildcard_quotes(params["search"])
            # Leading `!` = negation and `|` = OR — the same value operators as
            # the filter door, composed in build_search_value_query (oxjob #633).
            search_query = build_search_value_query(
                index_name,
                search_str,
                params.get("search_scope"),
                params.get("search_type"),
                skip_citation_boost=skip_boost,
            )

            if params["sample"]:
                s = s.filter(search_query)
            else:
                s = s.query(search_query)
            s = s.params(preference=clean_preference(search_str))
        return s

    # Multiple searches — AND sub-queries with single citation boost
    from elasticsearch_dsl import Q

    sub_queries = []
    preference_parts = []
    for search_item in searches:
        query_str = search_item["search"]
        search_scope = search_item["search_scope"]
        search_type = search_item["search_type"]

        if not query_str or query_str == '""':
            continue

        # Single-word wildcard like `"machin*"` -> `machin*` (see single-search
        # branch above). zd#9063
        query_str = strip_singleton_wildcard_quotes(query_str)
        # Leading `!` = negation and `|` = OR, per search param (oxjob #633). Each
        # sub-query composes its own value operators, then the sub-queries are
        # ANDed as before — `?search.title=!dog&search.abstract=cat|dog` is
        # NOT(title:dog) AND (abstract:cat OR abstract:dog).
        sub_query = build_search_value_query(
            index_name, query_str, search_scope, search_type,
            skip_citation_boost=True,
        )

        sub_queries.append(sub_query)
        preference_parts.append(query_str)

    if not sub_queries:
        return s

    combined = Q("bool", must=sub_queries)
    # Only pay for citation scoring when _score actually drives ordering (#520).
    query = combined if skip_boost else SearchOpenAlex.citation_boost_query(
        combined, scaling_type=_scaling_for(index_name)
    )

    if params["sample"]:
        s = s.filter(query)
    else:
        s = s.query(query)

    s = s.params(preference=combine_preferences(preference_parts))
    return s


# Filter keys that represent search operations — cannot be combined with semantic search
SEARCH_FILTER_KEYS = {
    "abstract.search", "default.search", "display_name.search",
    "fulltext.search", "keyword.search", "raw_affiliation_strings.search",
    "raw_affiliation_strings.search.exact", "raw_author_name.search", "text.search", "title.search",
    "title_and_abstract.search", "title_abstract_keywords.search",
}


def add_semantic_search(params, fields_dict, s):
    """Build top-level kNN with pre-filtering for semantic search."""

    # Only one search mechanism at a time
    _reject_search_filters(params)

    query_vector = embed_query(params["search"])

    # Build filter dict from user params (reuses existing filter_records logic)
    filter_dict = _build_knn_filter(params, fields_dict)

    # Build kNN with pre-filter
    knn = KNNQueryWithFilter(
        field=VECTOR_FIELD,
        query_vector=query_vector,
        k=100,
        num_candidates=150,
        filter_query=filter_dict,
        similarity=0.5,
    )
    s = s.update_from_dict({"knn": knn.to_dict()})

    # Citation boost via rescore (only when returning hits, not group_by).
    # Rescore is incompatible with explicit sort, so skip if user specified sort.
    if not (params.get("group_by") or params.get("group_bys") or params.get("sort")):
        s = _add_citation_rescore(s)

    s = s.params(preference=clean_preference(params["search"]))
    return s


def _reject_search_filters(params):
    """Raise error if semantic search is combined with search-type filters."""
    if not params.get("filters"):
        return
    for f in params["filters"]:
        for key in f:
            if key in SEARCH_FILTER_KEYS or key.endswith(".search"):
                raise APIQueryParamsError(
                    f"Cannot combine search.semantic with filter={key}. "
                    "Use only one search method per request."
                )


def _build_knn_filter(params, fields_dict):
    """Build ES filter dict from user params for kNN pre-filtering.

    Uses a temporary Search object + existing filter_records() to build
    the filter query, then extracts the dict representation.
    """
    if not params.get("filters"):
        return None

    temp_s = Search()
    temp_s = filter_records(fields_dict, params["filters"], temp_s, params.get("sample"))
    temp_dict = temp_s.to_dict()

    if "query" in temp_dict:
        return temp_dict["query"]
    return None


def _add_citation_rescore(s, window_size=100):
    """Add citation-count rescore to re-rank semantic results.

    Replicates the existing citation_boost_query(scaling_type="log") behavior:
    final_score = similarity * (1 + log(cited_by_count))
    """
    return s.extra(rescore={
        "window_size": window_size,
        "query": {
            "rescore_query": {
                "function_score": {
                    "query": {"match_all": {}},
                    "functions": [{
                        "script_score": {
                            "script": {
                                "source": (
                                    "if (doc['cited_by_count'].size() == 0 || "
                                    "doc['cited_by_count'].value <= 1) { return 0.5; } "
                                    "else { return 1 + Math.log(doc['cited_by_count'].value); }"
                                )
                            }
                        }
                    }],
                    "boost_mode": "replace"
                }
            },
            "query_weight": 1.0,
            "rescore_query_weight": 1.0,
            "score_mode": "multiply"
        }
    })


def apply_filters(params, fields_dict, s):
    if params["filters"]:
        s = filter_records(fields_dict, params["filters"], s, params["sample"])
        s = set_preference_for_filter_search(params["filters"], s)
    return s


def apply_sorting(params, fields_dict, default_sort, index_name, s):
    is_search_query = check_is_search_query(params["filters"], params["search"]) or (
        # every clinical-trials `*.search` filter ranks by relevance, as its OQL does (any `.search` leaf,
        # query_translation.validator._has_search_clause), so the echo answers alike (oxjob #3262)
        index_name.startswith("clinical-trials")
        and any(k.endswith(".search") and v != "" for f in params["filters"] or [] for k, v in f.items()))

    # do not allow sorting by relevance score without search query
    if not is_search_query and params["sort"] and "relevance_score" in params["sort"]:
        raise APIQueryParamsError(
            "Must include a search query (such as ?search=example or /filter=fulltext.search:example) in order to sort by relevance_score."
        )

    if params["sort"] and params["cursor"]:
        s = sort_with_cursor(
            default_sort, fields_dict, params["group_by"], s, params["sort"]
        )
    elif params["sample"]:
        s = sort_with_sample(s, params["seed"])
    elif params["sort"]:
        sort_fields = get_sort_fields(fields_dict, params["group_by"], params["sort"])

        # override cited_by_percentile_year into default sort
        if (
            sort_fields
            and sort_fields == ["-cited_by_percentile_year.min"]
            or sort_fields == ["-cited_by_percentile_year.max"]
        ):
            sort_fields = default_sort

        # oxjob #879: deterministic tie-break so tied rows (e.g. all
        # zero-citation works under sort=cited_by_count:desc) have a stable,
        # legible order. Safe with semantic search: add_semantic_search never
        # adds a rescore when an explicit sort is present.
        sort_fields = with_tie_break(sort_fields, default_sort, index_name)

        s = s.sort(*sort_fields)
    elif is_search_query and not params["sort"] and index_name.startswith("works"):
        # Skip explicit sort when rescore is active (semantic search) —
        # ES doesn't allow sort + rescore together. Rescore sorts by _score implicitly.
        if "rescore" not in s.to_dict():
            s = s.sort("_score", "publication_date", "id")
    elif is_search_query and not params["sort"] and index_name.startswith("funder-search"):
        # Sort by relevance score for funder-search
        s = s.sort("_score", "doi")
    elif is_search_query and not params["sort"] and index_name.startswith(("awards", "clinical-trials")):
        # Sort by relevance score for awards and clinical trials (no works_count field; oxjob #3262)
        s = s.sort("_score", "id")
    elif is_search_query and not params["sort"] and index_name.startswith("locations"):
        # Sort by relevance score for locations (no works_count field)
        s = s.sort("_score", "id")
    elif is_search_query and not params["sort"]:
        s = s.sort("_score", "-works_count", "id")
    elif not params["group_by"]:
        s = s.sort(*default_sort)
    return s


def apply_grouping(params, fields_dict, s):
    if params["group_by"] and is_multi_dim_group_by(params["group_by"]):
        dimensions = parse_group_by_dimensions(params["group_by"])
        s = create_nested_group_by_buckets(fields_dict, dimensions, s, params)
    elif params["group_by"]:
        group_by, include_unknown = parse_group_by(params["group_by"])
        s = create_group_by_buckets(fields_dict, group_by, include_unknown, s, params)
    elif params["group_bys"]:
        for group_by_item in params["group_bys"]:
            group_by, include_unknown = parse_group_by(group_by_item)
            s = create_group_by_buckets(
                fields_dict, group_by, include_unknown, s, params, scoped=True
            )
    return s


def filter_group_with_q(params, fields_dict, s):
    if (
        params["group_by"]
        and not is_multi_dim_group_by(params["group_by"])
        and params["q"]
        and params["q"] != "''"
    ):
        group_by, _ = parse_group_by(params["group_by"])
        field = get_field(fields_dict, group_by)
        s = filter_group_by(field, group_by, params["q"], s)
    return s


def add_highlighting(params, index_name, s):
    if index_name.startswith("funder-search") and params["search"] and params["search"] != '""':
        s = s.highlight(
            'html',
            fragment_size=300,
            number_of_fragments=5,
            type='plain',
            pre_tags=['>>'],
            post_tags=['<<']
        )
    return s


SEARCH_TIMEOUT_S = 5  # oxjob #521: 10s -> 5s
WEBSITE_MAILTO = "ui@openalex.org"


def from_website():
    """openalex.org's own request: the proxy's website mark (UI token or openalex.org origin, oxjob #1533) or the
    website's mailto, which its executeOql/executeOqo put on every OQL-page search (oxjob #2500)."""
    from flask import request
    return (request.headers.get("X-Credits-Website") == "1"
            or (request.args.get("mailto") or "").strip().lower() == WEBSITE_MAILTO)


def search_timeout_s(params):
    """Elasticsearch's soft timeout for this request, in seconds.

    oxjob #2500 (card C4d4933a67b): a list search an API caller sends by POST / gets
    settings.POST_LIST_SEARCH_TIMEOUT_S, at most 10, so a systematic-review strategy of a few hundred proximity
    phrases can finish (ZD 28095: cut at 5 s it counted 826, then 1,063). The setting is 5 (off) until the search
    cluster has shown it has room. Every website search (openalex.org's OQL page also uses POST /), every GET,
    every other path, every group_by and a query whose walks or sets already ran (g.oql_deadline set) keep #521's 5 s."""
    if params.get("group_by") or params.get("group_bys"):
        return SEARCH_TIMEOUT_S
    try:
        from flask import g, has_request_context, request
        if (has_request_context() and request.method == "POST" and request.path == "/"
                and getattr(g, "oql_deadline", None) is None and not from_website()):
            # at most 10 s: the client waits 1 s more, and gunicorn kills a worker at 12 s (Procfile)
            budget = min(max(SEARCH_TIMEOUT_S, getattr(settings, "POST_LIST_SEARCH_TIMEOUT_S", SEARCH_TIMEOUT_S)), 10)
            left = proxy_time_left_s()
            if left is not None:
                # never search on after the proxy stopped waiting (oxjob #1682, 13 Dec): keep 1.5 s to answer
                budget = min(budget, left - 1.5)
            # whole seconds: Elasticsearch refuses fractional time values
            return max(SEARCH_TIMEOUT_S, int(budget))
    except Exception:  # pragma: no cover: a request we can't read keeps the default
        pass
    return SEARCH_TIMEOUT_S


def proxy_time_left_s():
    """Seconds before the api.openalex.org proxy stops waiting for this request, or None without its headers
    (core/stale_requests.py: X-Request-Start from Heroku's router, X-OpenAlex-Wait-Ms from the proxy)."""
    import time
    from flask import request
    from core.stale_requests import STARTED_HEADER, WAIT_HEADER
    started = request.headers.get(STARTED_HEADER, type=int)
    wait = request.headers.get(WAIT_HEADER, type=int)
    if started is None or wait is None:
        return None
    waited = max(0, int(time.time() * 1000) - started)  # the router's clock ahead of ours: count no wait
    return (wait - waited) / 1000


def execute_search(s, params):
    paginate = get_pagination(params)

    # Add query timeout to prevent long-running queries (oxjob #521: 10s -> 5s).
    # Soft/best-effort ES timeout: returns partial results with timed_out=true rather
    # than hard-cancelling. Applies to both search and group_by aggregations below.
    timeout_s = search_timeout_s(params)
    if timeout_s > SEARCH_TIMEOUT_S:
        # oxjob #2500: the client waits 1 s past the soft timeout (app.py's 7 s would cut a 10 s search off);
        # gunicorn's 12 s worker kill stays the ceiling.
        s = s.params(timeout=f"{timeout_s}s", request_timeout=timeout_s + 1)
    else:
        s = s.params(timeout='5s')
    s = pin_paged_list(s, params)

    # A repeat of the same ES request within a few minutes can come from Redis (oxjob #1682).
    if params["group_by"]:
        return es_response_cache.execute(s)
    else:
        peek = peek_one_more(params)  # oxjob #1029: a full last cursor page ends the walk
        try:
            response = es_response_cache.execute(s[paginate.start:paginate.end + peek])
            if peek:
                drop_peeked_hit(response, paginate.end - paginate.start)
            return response
        except RequestError as e:
            if "search_after has" in str(e) and "sort has" in str(e):
                raise APIPaginationError("Cursor value is invalid.")
            # Defense-in-depth: the app->ES request line overflowing ES's
            # http.max_initial_line_length (4096 B) used to surface as a raw
            # 500. The preference value is now hashed (core/preference.py) so
            # this should not fire for search, but if any path still produces
            # an over-long ES request line, return a clear 4xx, not a 500.
            if "too_long_http_line" in str(e):
                raise APIQueryParamsError(
                    "Your query is too long. Split a large Boolean query into "
                    "smaller chunks, request each separately, and combine the "
                    "returned IDs client-side."
                )
            raise e


def format_response(response, params, index_name, fields_dict, s, connection='default'):
    result = OrderedDict()

    result["meta"] = format_meta(response, params, s)

    if params["group_by"]:
        result["group_by"] = format_group_by(response, params, index_name, fields_dict, connection)
        # some groups are dropped after the agg; a custom group_by has no agg (oxjob #3110)
        if outer_group_drops_buckets(params["group_by"]) or result["meta"]["groups_count"] is None:
            result["meta"]["groups_count"] = len(result["group_by"])
    elif params["group_bys"]:
        result["group_bys"] = format_group_bys(
            response, params, index_name, fields_dict, connection
        )
        result["group_by"] = []
    else:
        result["group_by"] = []
        result["results"] = response

    if params["q"] and params["q"] != "''":
        result = search_group_by_strings_with_q(params, result)

    return result


def format_meta(response, params, s):
    meta = {
        "count": calculate_sample_or_default_count(params, response),
        "db_response_time_ms": response.took,
        "page": params["page"] if not params["cursor"] else None,
        "per_page": params["per_page"],
        "groups_count": (
            calculate_nested_group_by_count(params, response)
            if is_multi_dim_group_by(params["group_by"])
            else calculate_group_by_count(params, response)
        )
        if params["group_by"]
        else None,
    }

    # oxjob #521: surface partial results when the 5s ES timeout fires, so callers
    # don't treat an incomplete result/count as authoritative. oxjob #3647: a shard that failed the query leaves the
    # count, results and groups short in the same way (ES still answers 200), so it carries the same mark; the help
    # page's meaning of timed_out ("the count, results and groups are incomplete") holds for both.
    if getattr(response, "timed_out", False) or shards_failed(response):
        meta["timed_out"] = True

    if params.get("cursor"):
        meta["next_cursor"] = get_next_cursor(params, response)

    if (
        hasattr(response, "aggregations")
        and "apc_list_sum_usd" in response.aggregations
    ):
        meta["apc_list_sum_usd"] = response.aggregations.apc_list_sum_usd.value

    if (
        hasattr(response, "aggregations")
        and "filtered_apc_paid_sum" in response.aggregations
    ):
        agg_result = response.aggregations.filtered_apc_paid_sum
        if "apc_paid_sum_usd" in agg_result:
            meta["apc_paid_sum_usd"] = agg_result.apc_paid_sum_usd.value

    if (
        hasattr(response, "aggregations")
        and "cited_by_count_sum" in response.aggregations
    ):
        meta["cited_by_count_sum"] = response.aggregations.cited_by_count_sum.value
    return meta


def format_group_by(response, params, index_name, fields_dict, connection='default'):
    if is_multi_dim_group_by(params["group_by"]):
        dimensions = parse_group_by_dimensions(params["group_by"])
        return get_nested_group_by_results(
            dimensions, params, index_name, fields_dict, response, connection
        )
    group_by, include_unknown = parse_group_by(params["group_by"])
    group_by_data = get_group_by_results(
        group_by, include_unknown, params, index_name, fields_dict, response, connection
    )
    return group_by_data


def format_group_bys(response, params, index_name, fields_dict, connection='default'):
    group_bys_data = []

    for group_by_item in params["group_bys"]:
        group_by_item, include_unknown = parse_group_by(group_by_item)
        item_results = get_group_by_results(
            group_by_item, include_unknown, params, index_name, fields_dict, response, connection
        )
        group_bys_data.append({"group_by_key": group_by_item, "groups": item_results})

    return group_bys_data


def calculate_sample_or_default_count(params, response):
    count = response.hits.total.value
    if params.get("sample") and params["sample"] < count:
        return params["sample"]
    return count
