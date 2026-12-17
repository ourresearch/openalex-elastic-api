from elasticsearch_dsl import AttrDict

from core.group_by.buckets import (
    get_bucket_keys,
    get_default_buckets,
    buckets_to_keep,
    last_group_sort,
    parse_metric_sort_key,
    GROUP_BY_METRIC_AGG_NAME,
)
from core.group_by.custom_results import (
    group_by_best_open_version,
    group_by_continent,
    group_by_version,
)
from core.group_by.utils import (
    group_page_size,
    parse_group_by,
    parse_group_by_dimensions,
    get_all_groupby_values,
    is_boolean_field,
    is_works_version_group_by,
    lineage_kind_prefix,
)

from core.utils import (
    get_field,
)
from core.group_by.display_names import (
    get_key_display_name,
    get_display_name_mapping,
    requires_display_name_conversion,
)


def get_group_by_results(
    group_by,
    include_unknown,
    params,
    index_name,
    fields_dict,
    response,
    connection='default',
):
    """
    Top level function for getting boolean, custom, or default group by results.
    """
    field = get_field(fields_dict, group_by)
    if is_boolean_field(field):
        return get_boolean_group_by_results(response, group_by, params)
    elif "continent" in field.param:
        results = group_by_continent(field, index_name, params, include_unknown, fields_dict)
    elif is_works_version_group_by(field):
        results = group_by_version(
            field, index_name, params, include_unknown, fields_dict
        )
    elif field.param == "best_open_version":
        results = group_by_best_open_version(field, index_name, params, fields_dict)
    # temp function until topics propagation done
    elif field.param in (
        "topics.domain.id",
        "topics.subdomain.id",
        "topics.field.id",
        "primary_topic.domain.id",
        "primary_topic.field.id",
        "primary_topic.subfield.id",
    ):
        results = get_topics_group_by_results(
            group_by, response, index_name, connection, get_metric_result_key(params)
        )
    else:
        results = get_default_group_by_results(
            group_by, response, index_name, connection, get_metric_result_key(params),
            repositories_only=not params.get("cursor"),
        )
    results = add_zero_values(results, include_unknown, index_name, group_by, params, connection)
    if field.param == "repository":  # asked ES for more (buckets.group_list_size)
        results = results[: group_page_size(params)]

    # support new id formats so duplicates do not show up with 0 values
    if (
        field.param
        in (
            "topics.domain.id",
            "topics.subdomain.id",
            "topics.field.id",
            "primary_topic.domain.id",
            "primary_topic.field.id",
            "primary_topic.subfield.id",
            "country_code",
            "countries",
            "language",
            "sustainable_development_goals.id",
            "locations.source.type",
            "primary_location.source.type",
            "keywords.id",
            "best_oa_location.license",
            "best_oa_location.license_id",
            "locations.license",
            "locations.license_id",
            "primary_location.license",
            "primary_location.license_id",
        )
        or (field.param == "type" and "works" in index_name)
        or (field.param == "type" and "sources" in index_name)
    ):
        results = [
            result
            for result in results
            if "openalex.org" in result["key"]
            or (include_unknown and result["key"] == "unknown")
        ]
    return results


def _keep_only_openalex_keys(results, field, include_unknown):
    """Mirror the single-dim id-field filter (keep only openalex.org keys, plus
    `unknown` when requested) so nested levels behave like a single-dim group_by
    on the same field."""
    filtered_params = (
        "country_code",
        "countries",
        "language",
        "sustainable_development_goals.id",
        "locations.source.type",
        "primary_location.source.type",
        "keywords.id",
        "best_oa_location.license",
        "best_oa_location.license_id",
        "locations.license",
        "locations.license_id",
        "primary_location.license",
        "primary_location.license_id",
    )
    if field.param not in filtered_params and field.param != "type":
        return results
    return [
        r
        for r in results
        if "openalex.org" in str(r["key"])
        or (include_unknown and r["key"] == "unknown")
    ]


def get_nested_group_by_results(
    dimensions, params, index_name, fields_dict, response, connection="default"
):
    """Multi-dim (nested) group_by results — oxjob #387. Walks the nested bucket
    tree the matching builder produced (core.group_by.buckets
    .create_nested_group_by_buckets) and emits the nested shape:
        [{key, key_display_name, doc_count, groups: [ ...same shape... ]}]
    Each level resolves display names in one batch (like single-dim)."""
    outer_group_by = dimensions[0][0]
    bucket_key = get_bucket_keys(outer_group_by)["default"]
    buckets = response.aggregations[bucket_key].buckets
    return _build_nested_level(
        buckets, dimensions, 0, index_name, fields_dict, connection,
        get_metric_result_key(params),
    )


def _build_nested_level(
    buckets, dimensions, level, index_name, fields_dict, connection, metric_key=None
):
    group_by, include_unknown = dimensions[level]
    field = get_field(fields_dict, group_by)

    if requires_display_name_conversion(group_by):
        keys = [b.key for b in buckets]
        key_display_names = get_display_name_mapping(keys, group_by, connection) or {}
    else:
        key_display_names = {}
    buckets = keep_repository_buckets(buckets, group_by, key_display_names)

    has_child = level + 1 < len(dimensions)
    if has_child:
        child_group_by = dimensions[level + 1][0]
        child_bucket_key = get_bucket_keys(child_group_by)["default"]

    results = []
    for b in buckets:
        result = get_result(b, key_display_names, group_by, index_name, metric_key)
        if not result:
            continue
        if has_child:
            child_buckets = b[child_bucket_key].buckets
            result["groups"] = _build_nested_level(
                child_buckets,
                dimensions,
                level + 1,
                index_name,
                fields_dict,
                connection,
                metric_key,
            )
        results.append(result)

    return _keep_only_openalex_keys(results, field, include_unknown)


def calculate_nested_group_by_count(params, response):
    """`meta.groups_count` for a nested group_by = number of top-level buckets."""
    dimensions = parse_group_by_dimensions(params["group_by"])
    bucket_key = get_bucket_keys(dimensions[0][0])["default"]
    return len(response.aggregations[bucket_key].buckets)


def get_boolean_group_by_results(response, group_by, params=None):
    """A yes/no group_by: keys "true" and "false" (the values its filter takes), and
    "unknown" with include_unknown when some works have no value. Most works
    first, or as `sort` says (oxjob #1859; keys were "1"/"0" on most fields)."""
    buckets = response.aggregations[get_bucket_keys(group_by)["default"]].buckets
    metric_key = get_metric_result_key(params)
    results = []
    for key in ("true", "false", "unknown"):
        b = buckets[key] if key in buckets else None
        if b is None or (key == "unknown" and not b.doc_count):
            continue
        result = {"key": key, "key_display_name": key, "doc_count": b.doc_count}
        if metric_key and GROUP_BY_METRIC_AGG_NAME in b:
            result[metric_key] = b[GROUP_BY_METRIC_AGG_NAME].value
        results.append(result)
    return order_boolean_results(results, (params or {}).get("sort"), metric_key)


def is_boolean_group_by_response(response, group_by):
    """A yes/no group_by answers with keyed `filters` buckets, not a bucket list."""
    aggs = getattr(response, "aggregations", None)
    key = get_bucket_keys(group_by)["default"]
    return aggs is not None and key in aggs and isinstance(aggs[key].buckets, AttrDict)


def order_boolean_results(results, sort_params, metric_key=None):
    """Order yes/no groups the way ES orders a terms agg: most works first by
    default, else by the sort key that orders groups. Groups without a metric
    value go last."""
    key, direction = last_group_sort(sort_params) or ("count", "desc")
    reverse = direction == "desc"
    if key == "count":
        return sorted(results, key=lambda r: r["doc_count"], reverse=reverse)
    if key == "key":
        return sorted(results, key=lambda r: r["key"], reverse=reverse)
    valued = [r for r in results if r.get(metric_key) is not None]
    return (sorted(valued, key=lambda r: r[metric_key], reverse=reverse)
            + [r for r in results if r.get(metric_key) is None])


def get_metric_result_key(params):
    """If the request sorts group_by buckets by a metric aggregate (oxjob #389,
    e.g. `sort=cited_by_count.mean:desc`), return the response key under which the
    metric value is surfaced per group: `<metric>_<field>` (e.g.
    `mean_cited_by_count`). Returns None for plain count/key/no sort."""
    sort_params = params.get("sort") if params else None
    if not sort_params:
        return None
    for key in sort_params:
        metric_field, metric = parse_metric_sort_key(key)
        if metric_field and metric:
            return f"{metric}_{metric_field.replace('.', '_')}"
    return None


def get_default_group_by_results(
    group_by, response, index_name, connection='default', metric_key=None,
    repositories_only=True,
):
    """
    Default group by results. `repositories_only=False` (cursor pages): a
    `repository` cursor walks the agg's keys in id order, and the first
    thousands of ids are journals, so dropping them served empty pages. Those
    pages stay as they were: every source, each named (oxjob #106).
    """
    group_by_results = []
    buckets = get_default_buckets(group_by, response)
    buckets = buckets_to_keep(buckets, group_by)

    if requires_display_name_conversion(group_by):
        keys = [b.key for b in buckets]
        # only `repository` swaps its lookup on cursor pages; every other group_by
        # keeps its own (a subfield key sent to the source lookup answered 400, #1089)
        swap = group_by == "repository" and not repositories_only
        lookup = "locations.source.id" if swap else group_by
        key_display_names = get_display_name_mapping(keys, lookup, connection)
    else:
        key_display_names = {}
    if repositories_only:
        buckets = keep_repository_buckets(buckets, group_by, key_display_names)

    for b in buckets:
        result = get_result(b, key_display_names, group_by, index_name, metric_key)
        if result:
            group_by_results.append(result)

    return group_by_results


def keep_repository_buckets(buckets, group_by, key_display_names):
    """`repository` groups keep only repository sources. Its terms agg counts every
    location source of the works that hold a repository copy, so the search's own
    journals, ebook platforms and aggregators came back as "repositories" (ZD 1148,
    oxjob #106; #2270). `key_display_names` holds only the repositories
    (display_names.get_display_names_repositories); `unknown` stays when asked for."""
    if group_by != "repository":
        return buckets
    return [b for b in buckets if b.key == "unknown" or b.key in key_display_names]


def outer_group_drops_buckets(group_by_param):
    """True when the (outer) group list drops buckets after the ES agg, so
    `meta.groups_count` must count the groups served: `repository`, and a one-kind
    lineage group, whose institution walk's last page can hold publisher ids (#3642)."""
    if not group_by_param:
        return False
    (outer, _), *_ = parse_group_by_dimensions(group_by_param)
    return outer == "repository" or lineage_kind_prefix(outer) is not None


def get_topics_group_by_results(
    group_by, response, index_name, connection='default', metric_key=None
):
    group_by_results = get_default_group_by_results(
        group_by, response, index_name, connection, metric_key
    )

    # format single integer keys as URLs
    entity = f"{group_by.split('.')[1]}s"
    for group_by_result in group_by_results:
        if "openalex.org" not in group_by_result["key"]:
            group_by_result[
                "key"
            ] = f"https://openalex.org/{entity}/{group_by_result['key']}"

    # merge the duplicate ids together and sum the doc_counts
    for group_by_result in group_by_results:
        if (
            group_by_result["key"] in [item["key"] for item in group_by_results]
            and group_by_result["key_display_name"]
        ):
            group_by_result["doc_count"] = sum(
                [
                    item["doc_count"]
                    for item in group_by_results
                    if item["key"] == group_by_result["key"]
                ]
            )
            group_by_results = [
                item
                for item in group_by_results
                if item["key"] != group_by_result["key"]
            ]
            group_by_results.append(group_by_result)

    return group_by_results


def get_result(b, key_display_names, group_by, index_name, metric_key=None):
    if group_by in ["authorships.author.id", "author.id"] or "licenses/None" in str(
        b.key
    ):
        if not key_display_names or not key_display_names.get(b.key):
            return None

    if b.key == "unknown":
        key_display_name = "unknown"
    elif key_display_names:
        key_display_name = key_display_names.get(b.key)
    else:
        key_display_name = get_key_display_name(b, group_by)

    doc_count = b.inner.doc_count if "inner" in b else b.doc_count

    if "cited_by_percentile_year" in group_by:
        # format as one decimal place
        b.key = str(round(b.key, 1))

    key = format_key(b.key, group_by, index_name)
    result = {"key": key, "key_display_name": key_display_name, "doc_count": doc_count}

    # Surface the metric sub-agg value per group (oxjob #389). The terms-agg
    # bucket carries the metric sub-agg `GROUP_BY_METRIC_AGG_NAME`; expose its
    # `.value` under `<metric>_<field>` (declared on GroupBySchema so marshmallow
    # keeps it). ES returns None for an empty/all-missing bucket -> pass through.
    if metric_key and GROUP_BY_METRIC_AGG_NAME in b:
        result[metric_key] = b[GROUP_BY_METRIC_AGG_NAME].value

    return result


def add_zero_values(results, include_unknown, index_name, field, params, connection='default'):
    ignore_values = set([str(item["key"]) for item in results])
    if not include_unknown:
        ignore_values.update(["unknown", "-111"])
    possible_buckets = get_all_groupby_values(
        entity=index_name.split("-")[0], field=field, connection=connection
    )
    for bucket in possible_buckets:
        if (
            bucket["key"] not in ignore_values
            and not bucket["key"].startswith("http://metadata.un.org")
            and "licenses/None" not in bucket["key"]
            and len(results) < params["per_page"]
        ):
            results.append(
                {
                    "key": bucket["key"],
                    "key_display_name": bucket["key_display_name"],
                    "doc_count": 0,
                }
            )
    return results


def calculate_group_by_count(params, response):
    group_by, _ = parse_group_by(params["group_by"])
    # before the "version" test below: has_oa_submitted_version is a yes/no column
    if is_boolean_group_by_response(response, group_by):
        return len(get_boolean_group_by_results(response, group_by))
    try:
        return len(get_default_buckets(group_by, response))   # a scoped or within-entry group sits one level down
    except KeyError:
        # no aggregation: a custom group_by (continent, version, best_open_version) builds
        # its groups with searches of its own, so format_response counts the groups it
        # serves. This was a flat 3, whatever the list held (oxjob #3110).
        return None


def format_key(key, group_by, index_name):
    id_prefix = "https://openalex.org"
    if group_by.endswith("country_code") or group_by.endswith("countries"):
        formatted_key = f"{id_prefix}/countries/{key.upper()}"
    elif group_by == "language":
        formatted_key = f"{id_prefix}/languages/{key}"
    elif group_by == "type" and "works" in index_name:
        formatted_key = f"{id_prefix}/types/{key}"
    elif group_by == "sustainable_development_goals.id":
        sdg_number = key.split("/")[-1]
        formatted_key = f"{id_prefix}/sdgs/{sdg_number}"
    elif (
        group_by == "locations.source.type"
        or group_by == "primary_location.source.type"
        or (group_by == "type" and "sources" in index_name)
    ):
        key = key.replace(" ", "%20")
        formatted_key = f"{id_prefix}/source-types/{key}"
    else:
        formatted_key = key
    return formatted_key
