from elasticsearch_dsl import MultiSearch, Search, Q

import settings
from core.elided_articles import built_within, filter_languages
from core.fields import BestOpenVersionField
from core.filter import filter_records
from core.search import full_search_query, scoped_search_query, full_search_query_exact, SearchOpenAlex
from country_list import COUNTRIES_BY_CONTINENT


def group_by_continent(field, index_name, params, include_unknown, fields_dict):
    """One count per continent, from one search per continent (its countries).

    Shaped like every other group_by (oxjob #3110): a continent with no works is no group,
    and `unknown` (works with no value) is listed only with `:include_unknown`."""
    q = (params["q"] or "").lower()
    group_by_results = []
    ms = MultiSearch(index=index_name)
    for continent in COUNTRIES_BY_CONTINENT:
        s = search_and_filter(fields_dict, index_name, params)
        country_codes = [c["country_code"] for c in COUNTRIES_BY_CONTINENT[continent]]
        ms = ms.add(s.filter("terms", **{field.es_field(): country_codes}))
    with_unknown = include_unknown and q in "unknown"
    if with_unknown:
        # the field's own `:null` filter, so the two can't disagree: the hand-built exists
        # query named the double-underscore field form, matched nothing, and every work
        # read as unknown (oxjob #3110)
        s = search_and_filter(fields_dict, index_name, params)
        ms = ms.add(filter_records(fields_dict, [{field.param: "null"}], s))

    responses = ms.execute()

    for continent, response in zip(COUNTRIES_BY_CONTINENT, responses):
        count = response.hits.total.value
        if count and q in continent.lower():
            group_by_results.append(
                {
                    "key": settings.CONTINENT_PARAMS.get(
                        continent.lower().replace(" ", "_")
                    ),
                    "key_display_name": continent,
                    "doc_count": count,
                }
            )
    if with_unknown and responses[-1].hits.total.value:
        group_by_results.append(
            {
                "key": "unknown",
                "key_display_name": "unknown",
                "doc_count": responses[-1].hits.total.value,
            }
        )

    # sort by count
    group_by_results = sorted(
        group_by_results, key=lambda d: d["doc_count"], reverse=True
    )
    return group_by_results


def group_by_version(field, index_name, params, include_unknown, fields_dict):
    group_by_results = []
    ms = MultiSearch(index=index_name)
    for version in settings.VERSIONS:
        s = search_and_filter(fields_dict, index_name, params)
        if version == "null":
            s = s.filter(~Q("exists", field="locations_full.version"))
        else:
            kwargs1 = {"locations_full.version": version}
            s = s.query(Q("term", **kwargs1))
        ms = ms.add(s)

    responses = ms.execute()

    for version, response in zip(settings.VERSIONS, responses):
        version = "unknown" if version == "null" else version
        key_display_name = "unknown" if version == "null" else version
        if key_display_name == "unknown" and not include_unknown:
            continue
        if not params["q"] or params["q"] and params["q"].lower() in version.lower():
            group_by_results.append(
                {
                    "key": version,
                    "key_display_name": key_display_name,
                    "doc_count": response.hits.total.value,
                }
            )

    # sort by count
    group_by_results = sorted(
        group_by_results, key=lambda d: d["doc_count"], reverse=True
    )
    return group_by_results


def group_by_best_open_version(field, index_name, params, fields_dict):
    group_by_results = []
    ms = MultiSearch(index=index_name)
    versions = ["any", "acceptedOrPublished", "published"]
    for version in versions:
        s = search_and_filter(fields_dict, index_name, params)
        # the filter's own table, so the two can't read a version differently (oxjob #2140)
        query = Q("terms", best_oa_location__version=BestOpenVersionField.VERSIONS[version])
        ms = ms.add(s.filter(query))

    responses = ms.execute()

    for version, response in zip(versions, responses):
        key_display_name = version
        if not params["q"] or params["q"] and params["q"].lower() in version.lower():
            group_by_results.append(
                {
                    "key": version,
                    "key_display_name": key_display_name,
                    "doc_count": response.hits.total.value,
                }
            )

    # sort by count
    group_by_results = sorted(
        group_by_results, key=lambda d: d["doc_count"], reverse=True
    )

    return group_by_results


@built_within(lambda fields_dict, index_name, params: filter_languages(params.get("filters")))
def search_and_filter(fields_dict, index_name, params):
    s = Search(index=index_name)
    # OQO execution path (#323 Pattern G2): the OQO executor applies search/filters
    # via pre-built Q objects (not params["search"]/["filters"], which it leaves
    # unset), and stashes the main query's exact query+filter contexts here so this
    # custom group_by sub-search (continent/version/best_open_version) honors the
    # same filter instead of running global. Replicate those contexts and return.
    # Strictly additive: the legacy URL path never sets these keys.
    if "_oqo_filter_qs" in params:
        oqo_search_q = params.get("_oqo_search_q")
        if oqo_search_q is not None:
            s = s.query(oqo_search_q)
        for fq in params["_oqo_filter_qs"]:
            s = s.filter(fq)
        return s.extra(size=0, track_total_hits=True)
    searches = params.get("searches", [])
    if len(searches) > 1:
        # Multi-search: build sub-queries without citation boost, AND them, wrap once
        sub_queries = []
        for search_item in searches:
            query_str = search_item["search"]
            search_scope = search_item["search_scope"]
            search_type = search_item["search_type"]
            if not query_str or query_str == '""':
                continue
            if search_scope:
                sub_queries.append(scoped_search_query(query_str, search_scope, search_type, skip_citation_boost=True))
            elif search_type == "exact":
                sub_queries.append(full_search_query_exact(query_str, skip_citation_boost=True))
            else:
                sub_queries.append(full_search_query(index_name, query_str, skip_citation_boost=True))
        if sub_queries:
            combined = Q("bool", must=sub_queries)
            s = s.query(SearchOpenAlex.citation_boost_query(combined))
    elif params["search"] and params["search"] != '""':
        # Single search — existing behavior unchanged
        search_query = full_search_query(index_name, params["search"])
        s = s.query(search_query)
    # filter
    if params["filters"]:
        s = filter_records(fields_dict, params["filters"], s)
    return s.extra(size=0, track_total_hits=True)
