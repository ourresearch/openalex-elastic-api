from elasticsearch_dsl import A, AttrDict, Q
from flask import current_app as app


from core.cursor import decode_group_by_cursor
from core.exceptions import APIQueryParamsError
from core.group_by.utils import (PUBLISHER_ID_PREFIX, get_bucket_keys, group_page_size,
                                 is_boolean_field, is_custom_group_by, lineage_kind_include,
                                 lineage_kind_prefix)
from core.validate import validate_group_by
from core.preference import clean_preference
from core.same_entry import entry_key, within_entry
from core.utils import get_field, is_field_class


# Multi-dimensional (nested) group_by — oxjob #387. ES nests terms aggs natively
# (no mapping change). We cap the depth: each level multiplies bucket cardinality,
# so deep nesting is an ES-load footgun.
MAX_GROUP_BY_DIMENSIONS = 3


# Sort group_by buckets by a metric SUB-AGGREGATION — oxjob #389 (old corpus row
# L18, e.g. funders ranked by mean(cited_by_count) of their works). ES computes a
# metric sub-agg on each bucket and orders the terms agg by its path natively (no
# mapping change). The URL/sort surface is a dotted pseudo-field
# `sort=<numeric_field>.<metric>:desc` (e.g. `cited_by_count.mean:desc`).
#
# Maps our public metric names -> ES metric agg types. `mean` -> ES `avg`.
GROUP_BY_METRICS = {
    "mean": "avg",
    "sum": "sum",
    "min": "min",
    "max": "max",
}

# The sub-agg name we attach to each bucket and order by. Also the prefix of the
# surfaced response key (`<metric>_<field>`, e.g. `mean_cited_by_count`).
GROUP_BY_METRIC_AGG_NAME = "group_by_metric"
# Orders groups with no value of the metric after those with one (see _apply_group_order).
GROUP_BY_METRIC_PRESENT_AGG_NAME = "group_by_metric_present"


def parse_metric_sort_key(key):
    """Split a dotted metric sort key `<field>.<metric>` into `(field, metric)`,
    or return `(None, None)` when `key` is not a metric-aggregate sort key.

    `metric` must be one of GROUP_BY_METRICS (mean/sum/min/max). The field part
    may itself contain dots (e.g. `apc_paid.value_usd.mean`) — only the LAST
    dotted segment is the metric, so we rsplit once. Plain bucket-order keys
    (`count`/`key`) and non-metric sort columns return `(None, None)`.
    """
    if not isinstance(key, str) or "." not in key:
        return None, None
    field_part, _, metric = key.rpartition(".")
    if metric in GROUP_BY_METRICS and field_part:
        return field_part, metric
    return None, None


"""
Bucket creation.
"""


class _AggTarget:
    """Stands in for a Search when a group's terms aggregation must hang under a
    `filter` aggregation instead of the search root: the builders below only call
    `s.aggs.bucket(...)` on it."""

    def __init__(self, parent_agg):
        self.aggs = parent_agg


# A group on a field of a nested list (trials' investigators, works' clinical_trials) whose request also filters that
# list on another field counts only the entries those filters match, as clicking the group filters within one entry
# (core.same_entry, oxjob #3262): nested -> filter (ENTRY_KEY) -> terms -> reverse_nested `inner`, whose doc_count
# get_result reads (records, not entries).
ENTRY_KEY = "entry"


def entry_filter(fields_dict, field, params):
    """The query an entry of the group's list must match, or None when the request filters the list on no other field.
    A field that names its own entries (`entry_query`: the lead sponsor) counts those alone; its filters never join
    the list's others (clinical_trials.fields), so neither does its group."""
    if field.entry_query is not None:
        return field.entry_query
    if not field.nested_path:
        return None
    from core.filter import list_filters   # core.filter imports this package's neighbours
    if params.get("_oqo_on_lists") is not None:   # an OQO's filters (query_translation.oqo_to_es.filters_on_lists)
        found = [(key, q) for path, key, q in params["_oqo_on_lists"] if path == field.nested_path]
    else:
        found = list_filters(fields_dict, params.get("filters"), field.nested_path)
    if not {key for key, _ in found} - {entry_key(field)}:
        return None
    return within_entry(field.nested_path, [q for _, q in found])


def yes_no_queries(fields_dict, field, params):
    """The records in a yes/no column's two groups: those its filter's true and false match. A yes/no of a nested list
    the request also filters on another field reads the entry those filters match, as that filter beside them does:
    among works with clinical_trials.id:R1, "false" is the ones that don't report R1's results (oxjob #3262)."""
    queries = {value: field.query_for(value) for value in ("true", "false")}
    entry = entry_filter(fields_dict, field, params)
    if entry is None:
        return queries
    return {value: Q("nested", path=field.nested_path, query=within_entry(field.nested_path, [entry, q]))
            for value, q in queries.items()}


def _count_records(terms):
    """Count each group's records, not its entries, and order by that count (a count sort's direction kept)."""
    terms.bucket("inner", "reverse_nested")
    order = terms._params.get("order") or {"_count": "desc"}
    if "_count" in order:
        terms.order = [{"inner": order["_count"]}, {"_key": "asc"}]


def scope_bucket_key(group_by):
    """The `filter` aggregation that holds a scoped group's terms aggregation."""
    return get_bucket_keys(group_by)["default"] + "__scope"


def create_group_by_buckets(fields_dict, group_by, include_unknown, s, params, scoped=False):
    """`scoped=True` (the plural `group_bys` path): a field whose groups count only
    some works (repository, journal) filters inside its own aggregation, so the
    other side-by-side groups and meta.count keep the whole result set. As a
    search-level filter it cut every group of `group_bys=...,repository` down to
    the works with a repository copy (ZD 1493: 68 of 396 works; oxjob #1027)."""
    cursor = params.get("cursor")
    q = params.get("q")
    per_page = group_page_size(params)
    sort_params = params.get("sort")

    s = s.params(preference=clean_preference(group_by))
    field = get_field(fields_dict, group_by)
    validate_group_by(field, params)

    if is_custom_group_by(field):
        return s

    bucket_keys = get_bucket_keys(group_by)
    if is_boolean_field(field):
        return create_boolean_group_by_buckets(
            yes_no_queries(fields_dict, field, params), bucket_keys, include_unknown, s, sort_params, fields_dict
        )

    group_by_field = field.alias if field.alias else field.es_sort_field()
    kind_prefix = lineage_kind_prefix(field.param)

    missing = get_missing(field)
    shard_size = determine_shard_size(q)

    size = group_list_size(field, per_page)
    scope = scope_filter(field)
    # within one entry; a cursor's composite agg can't sit under a nested one, and a metric is of the records
    over_records = cursor or _has_metric_sort(sort_params)
    if field.entry_query is not None and over_records:
        raise APIQueryParamsError(f"group_by={group_by} counts one entry of each record, so it can't page with a "
                                  "cursor or sort by a metric; drop the cursor or the metric sort")
    entry = None if over_records else entry_filter(fields_dict, field, params)
    if entry is not None:
        path = field.nested_path or field.entry_path
        target = _AggTarget(s.aggs.bucket(scope_bucket_key(group_by), "nested", path=path)
                            .bucket(ENTRY_KEY, "filter", filter=entry))
    elif scoped and scope is not None and not cursor:
        target = _AggTarget(
            s.aggs.bucket(scope_bucket_key(group_by), "filter", filter=scope))
    else:
        s = filter_by_repository_or_journal(field, s)
        target = s

    if sort_params:
        create_sorted_group_by_buckets(
            bucket_keys,
            group_by_field,
            include_unknown,
            missing,
            size,
            target,
            shard_size,
            sort_params,
            fields_dict,
        )
    elif cursor:
        if cursor and cursor != "*":
            after_key = decode_group_by_cursor(cursor)
        else:
            after_key = None
        create_pagination_group_by_buckets(
            bucket_keys, group_by_field, include_unknown, missing, params, s, after_key, kind_prefix
        )
    else:
        create_default_group_by_buckets(
            bucket_keys,
            group_by_field,
            include_unknown,
            missing,
            size,
            target,
            shard_size,
        )
    terms = target.aggs._params.get("aggs", {}).get(bucket_keys["default"])
    if kind_prefix and terms is not None and terms.name == "terms":
        terms.include = lineage_kind_include(kind_prefix)
    if entry is not None:
        _count_records(target.aggs[bucket_keys["default"]])

    return s


def _has_metric_sort(sort_params):
    return any(parse_metric_sort_key(key)[1] for key in sort_params or {})


def create_sorted_group_by_buckets(
    bucket_keys,
    group_by_field,
    include_unknown,
    missing,
    per_page,
    s,
    shard_size,
    sort_params,
    fields_dict=None,
):
    for key, direction in sort_params.items():
        spec = _group_order(fields_dict, key, direction)
        if spec is None:
            continue
        a = A("terms", field=group_by_field, size=per_page, shard_size=shard_size)
        if include_unknown:
            a.missing = missing
        _apply_field_hints(a, group_by_field)
        _apply_group_order(a, spec)
        s.aggs.bucket(bucket_keys["default"], a)
    return s


def last_group_sort(sort_params):
    """The (key, direction) that orders groups: the last `count`, `key` or metric
    sort key, as on a nested group_by (oxjob #1513). None when none orders groups."""
    last = None
    for key, direction in (sort_params or {}).items():
        if key in ("count", "key") or parse_metric_sort_key(key)[1]:
            last = (key, direction)
    return last


def _group_order(fields_dict, key, direction):
    """How one sort key orders groups: `count` / `key`, or a metric
    (`cited_by_count.mean`, oxjob #389). Returns (terms order, metric sub-agg as
    (es agg, es field) or None), or None for a key that doesn't order groups."""
    if key in ("count", "key"):
        return {f"_{key}": direction}, None
    metric_field, metric = parse_metric_sort_key(key)
    if metric_field and metric:
        es_field = resolve_metric_es_field(fields_dict, metric_field)
        return {GROUP_BY_METRIC_AGG_NAME: direction}, (
            GROUP_BY_METRICS[metric], es_field, _metric_options(fields_dict[metric_field]))
    return None


def _metric_options(field):
    """Extra options for a metric agg over `field`: a count stored only where it isn't 0 (works
    child_works_count, oxjob #2065) aggregates a record with no stored value as 0."""
    missing = getattr(field, "sort_missing", None)
    return {} if missing is None else {"missing": missing}


def _apply_group_order(a, spec):
    """Order a terms agg by `spec` (from `_group_order`). ES orders by the metric
    sub-agg natively; get_result reads its value back per group.

    A group none of whose works has a value (mean NaN, min +inf, max -inf) sorted
    FIRST under mean:desc, min:desc and max:asc: `fwci.mean:desc` on 2020's computer
    science sources served 200 groups with no mean (oxjob #3642). There a 0/1
    "has a value" sub-agg orders groups first. It reads every matched work's doc
    values once more: +0.1 s on 50K works, ~+1 s on 10M."""
    order, metric = spec
    a.order = order
    if metric:
        a.metric(GROUP_BY_METRIC_AGG_NAME, metric[0], field=metric[1], **metric[2])
        if _empty_groups_sort_first(metric, order[GROUP_BY_METRIC_AGG_NAME]):
            a.metric(GROUP_BY_METRIC_PRESENT_AGG_NAME, "max", script={
                "source": "doc.containsKey(params.f) && doc[params.f].size() != 0 ? 1 : 0",
                "params": {"f": metric[1]}})
            a.order = [{GROUP_BY_METRIC_PRESENT_AGG_NAME: "desc"}, order]


def _empty_groups_sort_first(metric, direction):
    """True when ES ranks a group with no metric value ahead of the rest: an empty
    avg is NaN (above every number), min +inf, max -inf. A metric whose missing
    values count as a number (`missing`) is never empty; an empty sum is 0."""
    agg, _, options = metric
    if "missing" in options:
        return False
    return (agg, direction) in {("avg", "desc"), ("min", "desc"), ("max", "asc")}


def resolve_metric_es_field(fields_dict, metric_field):
    """Resolve the metric sort key's field part to its ES field path, rejecting
    non-numeric (non-RangeField) columns with a clear 400. A metric sub-agg
    (avg/sum/min/max) only makes sense over a numeric field; ordering by a metric
    of a keyword/date field is a user error, not a silent empty result."""
    if not fields_dict or metric_field not in fields_dict:
        raise APIQueryParamsError(
            f"Invalid sort field '{metric_field}'. Metric-aggregate group sort "
            f"requires a numeric field, e.g. cited_by_count.mean:desc."
        )
    field = fields_dict[metric_field]
    if not is_field_class(field, "RangeField"):
        raise APIQueryParamsError(
            f"Cannot compute a metric aggregate over non-numeric field "
            f"'{metric_field}'. Metric-aggregate group sort "
            f"(mean/sum/min/max) requires a numeric field."
        )
    return field.es_field()


def create_boolean_group_by_buckets(
    queries, bucket_keys, include_unknown, s, sort_params, fields_dict
):
    """A yes/no group_by counts what its own filter matches: group "true" = the works
    `filter=<field>:true` returns, "false" = those `<field>:false` returns, and with
    include_unknown, "unknown" = works neither matches (ES's other bucket). It used to
    run a terms agg on the raw field or an `exists` on it, which disagreed with the
    filter: every work carries `has_abstract`, so group_by put all 328M under true
    while the filter found 148.7M without one; columns with no ES field of their own
    (has_oa_accepted_or_published_version) came back empty (oxjob #1859)."""
    a = A("filters", filters=queries)
    if include_unknown:
        a.other_bucket_key = "unknown"
    # a metric sort (`cited_by_count.mean:desc`) returns its value per group;
    # get_boolean_group_by_results orders the groups
    order = last_group_sort(sort_params)
    spec = _group_order(fields_dict, *order) if order else None
    if spec and spec[1]:
        a.metric(GROUP_BY_METRIC_AGG_NAME, spec[1][0], field=spec[1][1], **spec[1][2])
    s.aggs.bucket(bucket_keys["default"], a)
    return s


def create_pagination_group_by_buckets(
    bucket_keys, group_by_field, include_unknown, missing, params, s, after_key, kind_prefix=None
):
    """`kind_prefix` (a one-kind lineage group): a composite walks keys in id order, all I ids before
    all P ids. A publisher walk starts after the last institution id, its unknown group (asked for)
    last; an institution walk ends at the first publisher id (core.cursor.get_group_by_after_key)."""
    terms_source = {"field": group_by_field}
    if include_unknown and missing is not None:
        terms_source["missing_bucket"] = True
        if kind_prefix == PUBLISHER_ID_PREFIX:
            terms_source["missing_order"] = "last"
    sources = [{"sub_key": {"terms": terms_source}}]

    composite_agg = A("composite", sources=sources, size=params["per_page"])

    if kind_prefix == PUBLISHER_ID_PREFIX and _sorts_before(after_key, kind_prefix):
        after_key = {"sub_key": kind_prefix}   # a cursor issued mid-way through the institution ids too
    if after_key:
        composite_agg.after = after_key

    try:
        if not include_unknown and missing is not None:
            s = s.filter(
                "bool", must=[{"exists": {"field": group_by_field.es_field()}}]
            )
    except AttributeError:
        app.logger.warn(f"No field available for {group_by_field}.es_field()")
    s.aggs.bucket(bucket_keys["default"], composite_agg)
    return s


def _sorts_before(after_key, prefix):
    """True for no after key, or one whose key sorts before `prefix`'s ids (null sorts last here)."""
    key = after_key["sub_key"] if after_key else None
    return not after_key or (isinstance(key, str) and key < prefix)


def create_default_group_by_buckets(
    bucket_keys, group_by_field, include_unknown, missing, per_page, s, shard_size
):
    a = A(
        "terms",
        field=group_by_field,
        size=per_page,
        shard_size=shard_size,
    )
    if include_unknown:
        a.missing = missing
    _apply_field_hints(a, group_by_field)
    s.aggs.bucket(bucket_keys["default"], a)
    return s


# `referenced_works` and `related_works` carry no eager global ordinals, so a plain
# terms agg builds them on every request: about 10 s even on 3,827 works (#1512),
# past the 7 s client timeout, so `group_by=cites` answered HTTP 500 (oxjob #1513).
# `map` reads the matching works' values directly: 0.4 s, the same buckets.
# shortcut: map's cost grows with the matching set; on tens of millions of works
# the search's 5 s soft timeout (execute_search) cuts it off. If broad sets get
# common, eager global ordinals on the mapping are the fix (Casey owns mappings).
_MAP_HINT_FIELDS = ("referenced_works", "related_works")


def _apply_field_hints(a, group_by_field):
    if "cited_by_percentile_year" in group_by_field:
        a.format = "0.0"
    if group_by_field in _MAP_HINT_FIELDS:
        a.execution_hint = "map"


def _reject_unsupported_nested_field(field):
    """The exotic single-dim group_by shapes (yes/no columns, continent, version,
    best_open_version) use bespoke bucket builders + result paths that don't
    nest. Multi-dim group_by supports the plain `terms`-agg fields only — reject
    the rest with a clear 400 rather than silently producing wrong buckets."""
    # Topic-hierarchy id fields carry bare-integer bucket keys that a dedicated
    # single-dim path (results.get_topics_group_by_results) rewrites to URLs and
    # de-dupes; that logic doesn't nest. Reject for now (oxjob #387 scope; can be
    # added later). `primary_topic.id` itself is a normal URL-keyed field and is
    # fully supported.
    topic_hierarchy_fields = (
        "topics.domain.id",
        "topics.subdomain.id",
        "topics.field.id",
        "primary_topic.domain.id",
        "primary_topic.field.id",
        "primary_topic.subfield.id",
    )
    if (
        is_boolean_field(field)
        or is_custom_group_by(field)
        or field.param in topic_hierarchy_fields
        or field.entry_query is not None     # one kind of entry (the lead sponsor): its own nested agg, not nestable
    ):
        raise APIQueryParamsError(
            f"Field '{field.param}' is not supported in a multi-dimensional "
            f"group_by. Combine plain group-able fields instead."
        )


def create_nested_group_by_buckets(fields_dict, dimensions, s, params):
    """Build a NESTED chain of terms aggregations — one level per dimension,
    outermost first — so the response is a cross-product (e.g. years within each
    topic). oxjob #387. Single-dim grouping is untouched; this path runs only
    when `group_by=a,b[,c]`."""
    if len(dimensions) > MAX_GROUP_BY_DIMENSIONS:
        raise APIQueryParamsError(
            f"group_by supports at most {MAX_GROUP_BY_DIMENSIONS} dimensions; "
            f"got {len(dimensions)}."
        )
    if params.get("cursor"):
        raise APIQueryParamsError(
            "Cursor pagination is not supported with multi-dimensional group_by."
        )

    q = params.get("q")
    per_page = group_page_size(params)
    shard_size = determine_shard_size(q, nested=True)

    preference_seed = ",".join(group_by for group_by, _ in dimensions)
    s = s.params(preference=clean_preference(preference_seed))
    # every level takes the sort's order, as a single-field group does (the last
    # key that orders groups wins); it used to be ignored (oxjob #1513)
    specs = [spec for key, direction in (params.get("sort") or {}).items()
             if (spec := _group_order(fields_dict, key, direction))]

    fields = []
    for group_by, include_unknown in dimensions:
        field = get_field(fields_dict, group_by)
        validate_group_by(field, params)
        _reject_unsupported_nested_field(field)
        s = filter_by_repository_or_journal(field, s)
        fields.append(field)

    # The aggregations go on the search the filters returned: a filter clones the
    # search, so aggregations added to the one before it were lost and a leading
    # `journal` or `repository` answered HTTP 500 (KeyError on its bucket key).
    parent = s.aggs
    for (group_by, include_unknown), field in zip(dimensions, fields):
        group_by_field = field.alias if field.alias else field.es_sort_field()
        bucket_key = get_bucket_keys(group_by)["default"]

        a = A("terms", field=group_by_field, size=per_page, shard_size=shard_size)
        if include_unknown:
            a.missing = get_missing(field)
        if lineage_kind_prefix(field.param):
            a.include = lineage_kind_include(lineage_kind_prefix(field.param))
        _apply_field_hints(a, group_by_field)
        if specs:
            _apply_group_order(a, specs[-1])

        parent = parent.bucket(bucket_key, a)
    return s


def determine_shard_size(q, nested=False):
    """How many top keys each shard sends for a terms group list. Works sit on 72
    shards, so an author with ~100 works has one or two per shard and ties there
    with thousands of collaboration-paper authors; a short shard list drops them
    on some shards and the author is undercounted or missing. On 20 big
    institutions' 2023 works plus Medicine 2024, the top 10 authors had 85 wrong
    counts and 37 wrong people at 3,000 keys, 9 and 3 at 10,000, 2 and 0 at
    20,000; top 200: 253 wrong people at 10,000, 19 at 20,000; ES time ~0.4 s,
    ~0.55 s, ~0.6 s (oxjob #1513, 2026-10-27). Only high-cardinality fields pay:
    a field with fewer keys per shard sends what it has. Nested group_bys keep
    3,000: there the size multiplies across levels."""
    if q:
        return 5000
    return 3000 if nested else SINGLE_LIST_SHARD_SIZE


SINGLE_LIST_SHARD_SIZE = 20_000


def get_missing(field):
    if (
        is_field_class(field, "RangeField")
        or field.param == "ids.crossref"
    ):
        missing = -111
    else:
        missing = "unknown"
    return missing


REPOSITORY_EXTRA_GROUPS = 100


def group_list_size(field, per_page):
    """How many groups to ask ES for. `repository` asks for more than the page
    shows: its terms agg counts every location source of the works that hold a
    repository copy (`locations_full` is not nested, so ES can't tie a location's
    type to its id), and the journals, ebook platforms and aggregators among them
    are dropped after the agg (results.keep_repository_buckets). In the top 200 of
    three live searches on 16 Nov 2026, 21, 39 and 46 groups were not
    repositories (oxjob #106, ZD 1148; #2270). The extra keeps the page full."""
    if field.param == "repository" and per_page:
        return per_page * 2 + REPOSITORY_EXTRA_GROUPS
    return per_page


def scope_filter(field):
    """The works a group_by field counts, when that's not all of them: works with
    a repository copy for `repository` and host-institution lineage, works whose
    primary location is a journal for `journal`. None for every other field."""
    if (
        field.param == "repository"
        or field.param == "locations.source.host_institution_lineage"
    ):
        return Q("term", **{"locations_full.source.type": "repository"})
    if field.param == "journal":
        return Q("term", **{"primary_location.source.type": "journal"})
    return None


def filter_by_repository_or_journal(field, s):
    scope = scope_filter(field)
    if scope is not None:
        s = s.filter(scope)
    return s


"""
Bucket retrieval.
"""


def get_default_buckets(group_by, response):
    bucket_keys = get_bucket_keys(group_by)
    aggregations = response.aggregations
    scope_key = scope_bucket_key(group_by)
    if scope_key in aggregations:  # a scoped group of `group_bys`, or one within list entries (create_group_by_buckets)
        aggregations = aggregations[scope_key]
        if ENTRY_KEY in aggregations:
            aggregations = aggregations[ENTRY_KEY]
    buckets = aggregations[bucket_keys["default"]].buckets
    buckets = transform_paginated_buckets(buckets)
    return buckets


def transform_paginated_buckets(buckets):
    """
    Paginated buckets (composite) have a different structure than non-paginated buckets.
    Convert the paginated buckets to the same structure as non-paginated buckets.
    """
    for b in buckets:
        if isinstance(b.key, AttrDict):
            b.key = b.key["sub_key"]
        if b.key is None:
            b.key = "unknown"
    return buckets


def buckets_to_keep(buckets, group_by):
    """A one-kind lineage group keeps its own kind. ES ranks only that kind (`include`), but an
    institution cursor walk's last page can still hold publisher ids."""
    prefix = lineage_kind_prefix(group_by)
    return filter_buckets_by_key_start(buckets, prefix) if prefix else buckets


def filter_buckets_by_key_start(buckets, key_prefix):
    return [
        b
        for b in buckets
        if b["key"] and (b["key"].startswith(key_prefix) or b["key"] == "unknown")
    ]


def create_apc_sum(params, index_name, s):
    display_apc_sum = params.get("apc_sum") and params.get("apc_sum").lower() == "true"
    if display_apc_sum and index_name.startswith("sources"):
        a = A("sum", field="apc_usd")
        s.aggs.bucket("apc_list_sum_usd", a)
    elif display_apc_sum and index_name.startswith("works"):
        a = A("sum", field="apc_list.value_usd")
        s.aggs.bucket("apc_list_sum_usd", a)
        s.aggs.bucket(
            "filtered_apc_paid_sum",
            "filter",
            filter={"terms": {"open_access.oa_status": ["gold", "hybrid"]}},
            aggs={"apc_paid_sum_usd": A("sum", field="apc_paid.value_usd")},
        )
    return s


def create_cited_by_count_sum(params, s):
    display_cited_by_count_sum = (
        params.get("cited_by_count_sum")
        and params.get("cited_by_count_sum").lower() == "true"
    )
    if display_cited_by_count_sum:
        a = A("sum", field="cited_by_count")
        s.aggs.bucket("cited_by_count_sum", a)
    return s


def add_meta_sums(params, index_name, s):
    s = create_apc_sum(params, index_name, s)
    s = create_cited_by_count_sum(params, s)
    return s
