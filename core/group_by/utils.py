from elasticsearch import NotFoundError
from elasticsearch_dsl import Search

from core.exceptions import APIQueryParamsError
from settings import GROUPBY_VALUES_INDEX


# host_organization_lineage holds both kinds of host: publishers (P ids) and the institutions that
# run repositories (I ids). Its two one-kind spellings group their own kind alone, ranked by
# Elasticsearch among that kind: dropping the other kind after ES had picked the top N served 2 of
# 10 groups on preprints and 0 on datasets, and a cursor walk began with 41 empty pages of
# institution ids (oxjob #3642).
PUBLISHER_ID_PREFIX = "https://openalex.org/P"
INSTITUTION_ID_PREFIX = "https://openalex.org/I"
LINEAGE_KIND_PREFIXES = {
    "publisher_lineage": PUBLISHER_ID_PREFIX,
    "host_institution_lineage": INSTITUTION_ID_PREFIX,
}


def lineage_kind_prefix(group_by):
    """The id prefix a one-kind lineage group keeps (`...publisher_lineage` -> P ids), or None."""
    for suffix, prefix in LINEAGE_KIND_PREFIXES.items():
        if group_by and group_by.endswith(suffix):
            return prefix
    return None


def lineage_kind_include(prefix):
    """A terms agg `include` regex for one kind's ids, and the `unknown` a work with no lineage takes
    under include_unknown."""
    return prefix.replace(".", "\\.") + ".*|unknown"


def is_works_version_group_by(field):
    """True only for the WORKS `version` param — an alias whose es field is the
    nested `locations_full.version` inside the works index, served by the bespoke
    `group_by_version` MultiSearch. The locations ENTITY has its own plain
    `version` column (es field `version`), which must take the default terms-agg
    path: routing it through the works override termed on `locations.version`, a
    path absent from the locations index, and returned all-zero buckets
    (oxjob #850, 2026-08-30)."""
    return field.param == "version" and field.es_field() == "locations_full.version"


def is_custom_group_by(field):
    """Continent, works version and best open version: core/group_by/custom_results.py
    counts each group with a search of its own, so the main query has no aggregation
    for them."""
    return (
        field.param == "best_open_version"
        or is_works_version_group_by(field)
        or "continent" in field.param
    )


def is_boolean_field(field):
    """A yes/no column. Its group_by counts the works its own filter's `:true` and
    `:false` match, so the two always agree (oxjob #1859)."""
    return type(field).__name__ == "BooleanField"


def group_page_size(params):
    """How many groups a group list serves: 500 when `q` will pick the matches by
    name afterwards (core/group_by/search.py), else per_page."""
    return 500 if params.get("q") else params.get("per_page")


def get_bucket_keys(group_by):
    return {"default": format_key("groupby", group_by)}


def format_key(base, group_by):
    return f"{base}_{group_by.replace('.', '_')}"


def is_multi_dim_group_by(group_by_string):
    """A comma in the (singular) `group_by` param means multi-dimensional,
    NESTED grouping (cross-product) — distinct from `group_bys` (plural), which
    is independent side-by-side facets. See oxjob #387."""
    return bool(group_by_string) and "," in group_by_string


def parse_group_by_dimensions(group_by_string):
    """Split a multi-dim `group_by=a,b[,c]` string into an ordered list of
    (field, include_unknown) tuples — one per nesting level, outermost first.
    A single-dim string yields a one-element list."""
    return [parse_group_by(part) for part in group_by_string.split(",")]


def parse_group_by(group_by):
    include_unknown = False
    if ":" in group_by:
        group_by_split = group_by.split(":")
        if len(group_by_split) == 2 and group_by_split[1].lower() == "include_unknown":
            group_by = group_by_split[0]
            include_unknown = True
        elif len(group_by_split) == 2 and group_by_split[1].lower() == "known":
            group_by = group_by_split[0]
            include_unknown = False
        elif len(group_by_split) == 2:
            raise APIQueryParamsError(
                "The only valid filters for a group_by param is 'include_unknown' or the deprecated value 'known'"
            )

    return group_by, include_unknown


def get_all_groupby_values(entity, field, connection='default'):
    # temp fix for best_oa_location.license
    if field == "best_oa_location.license":
        field = "locations.license"

    s = Search(index=GROUPBY_VALUES_INDEX, using=connection)
    s = s.filter("term", entity=entity)
    s = s.filter("term", group_by=field)
    try:
        response = s.execute()
        buckets = response[0].buckets
        return buckets if buckets else []
    except (NotFoundError, IndexError):
        # Nothing found for this entity/groupby combination
        return []
