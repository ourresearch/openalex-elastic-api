import re

from elasticsearch_dsl import Search

import settings
from core.entities import entity_for_id_prefix, get_entity_type
from core.exceptions import APIQueryParamsError
from core.filter_split import split_filter_string
from core.institution_ror import rors_to_ids


def get_data_version_connection(request):
    return 'walden'


def get_valid_fields(fields_dict):
    valid_fields = sorted(list(fields_dict.keys()))
    if "from_updated_date" in valid_fields:
        valid_fields.remove("from_updated_date")
    return valid_fields


def get_field(fields_dict, key):
    try:
        field = fields_dict[key]
        return field
    except KeyError:
        valid_fields = get_valid_fields(fields_dict)
        raise APIQueryParamsError(
            f"{key} is not a valid field. Valid fields are underscore or hyphenated versions of: {', '.join(valid_fields)}"
        )


def map_filter_params(filter_params):
    """
    Split filter params by comma, then map to a dictionary based on key:value.
    Respects quoted strings - commas inside double quotes are preserved.
    Quotes are kept on values so filter_records can distinguish quoted single
    values (spaces are literal) from unquoted multi-values (spaces mean AND).
    """
    if filter_params:
        try:
            results = []
            params = split_filter_string(filter_params)
            for param in params:
                key, value = param.split(":", 1)
                key = key.replace("-", "_")  # convert key to underscore
                if key.startswith("_default."):
                    # core.default_view's HIDDEN_*_KEY: how the works default view travels inside the
                    # API, never something a request can name (oxjob #2065, #2264)
                    raise APIQueryParamsError(f"{key} is not a valid field.")
                # Keep surrounding quotes on non-search values so filter_records
                # can distinguish quoted single values (spaces are literal) from
                # unquoted multi-values (spaces mean AND).  Quotes are stripped
                # later in filter_records before the ES query is built.
                # Reject empty or placeholder values
                if not value or value.lower() in ("none", "undefined"):
                    raise APIQueryParamsError(
                        f"Invalid filter value for '{key}': value cannot be empty or '{value}'. "
                        f"Use a valid value like filter={key}:your_value"
                    )
                results.append({key: rors_to_ids(key, value)})
        except ValueError:
            raise APIQueryParamsError(f"Invalid query parameter in {param}.")
    else:
        results = None
    return results


def map_sort_params(param):
    """
    Split sort params by comma, then map to a dictionary based on key:value.
    Assign default value of "asc" if no value specificed after the colon.
    """
    if param:
        try:
            result = {}
            params = param.split(",")
            # parse params and set asc as default
            for param in params:
                key, value = param.split(":") if ":" in param else (param, "asc")
                if key.startswith("-"):
                    # sort=-cited_by_count is another API's convention; say ours (oxjob #3353)
                    raise APIQueryParamsError(
                        f"To sort by {key[1:]} highest first, write sort={key[1:]}:desc. "
                        f"A leading '-' isn't a sort direction here."
                    )
                key = key.replace("-", "_")
                # any other direction was dropped silently (`:DESC`, `:descending`; oxjob #2140)
                value = value.strip().lower() or "asc"
                if value not in ("asc", "desc"):
                    raise APIQueryParamsError(
                        f"A sort direction is asc or desc, not '{value}': sort={key}:desc sorts "
                        f"from the highest {key} down."
                    )
                result[key] = value
        except ValueError:
            raise APIQueryParamsError(f"Invalid query parameter in {param}.")
    else:
        result = None
    return result


def convert_group_by(response, field):
    """
    Convert to key, doc_count dictionary
    """
    if not response.hits.hits:
        return []
    r = response.hits.hits[0]._source.to_dict()
    stats = r.get(field)
    result = [{"key": key, "doc_count": count} for key, count in stats.items()]
    result_sorted = sorted(
        result, key=lambda i: i["doc_count"], reverse=True
    )  # sort by count
    return result_sorted


def set_number_param(request, param, default):
    """
    Tries to get a number param with hyphen or underscore. Returns an error if not a number.
    """
    result = request.args.get(param) or request.args.get(param.replace("-", "_"))
    if result:
        try:
            result = int(result)
        except ValueError:
            raise APIQueryParamsError(f"Param {param} must be a number.")
    else:
        result = default
    return result


def get_index_name_by_id(openalex_id, connection=None):
    """Takes an openalex ID and returns an appropriate index."""
    clean_id = normalize_openalex_id(openalex_id)
    if not clean_id:
        error_id = f"'{openalex_id.replace('https://openalex.org/', '')}'"
        raise APIQueryParamsError(f"{error_id} is not a valid OpenAlex ID.")
    index_name = None

    if clean_id.startswith("G"):
        index_name = settings.AWARDS_INDEX
    elif clean_id.startswith("A"):
        index_name = settings.AUTHORS_INDEX_WALDEN if connection == 'walden' else settings.AUTHORS_INDEX_LEGACY
    elif clean_id.startswith("C"):
        index_name = settings.CONCEPTS_INDEX
    elif clean_id.startswith("F"):
        # without this, funder ids fell through to None = every index on the cluster (171 shards, oxjob #1617)
        index_name = settings.FUNDERS_INDEX
    elif clean_id.startswith("I"):
        index_name = settings.INSTITUTIONS_INDEX
    elif clean_id.startswith("P"):
        index_name = settings.PUBLISHERS_INDEX
    elif clean_id.startswith("S"):
        index_name = settings.SOURCES_INDEX
    elif clean_id.startswith("T"):
        index_name = settings.TOPICS_INDEX
    elif clean_id.startswith("W"):
        index_name = settings.WORKS_INDEX
    return index_name


SHORT_OPENALEX_ID_PATTERN = r"[WAICFVPSTG]\d{2,}"  # W2741809807, A5031124015, ...
_OPENALEX_ID_RE = re.compile(f"({SHORT_OPENALEX_ID_PATTERN})")
# One OpenAlex ID and nothing else (oxjob #2075): the short form in any case (A5031124015, a5031124015), or its URL
# with or without the scheme (https://, http://, openalex.org/...), optionally with the entity's path
# (https://openalex.org/authors/A5031124015, authors/A5031124015) and a trailing slash.
_STRICT_OPENALEX_ID_RE = re.compile(
    r"(?:(?:https?://)?(?:www\.|api\.)?openalex\.org/|openalex:)?"
    r"(?:(?:entities/)?(?:works|authors|people|institutions|sources|journals|venues|concepts|publishers|funders"
    r"|topics|awards)/)?"
    f"({SHORT_OPENALEX_ID_PATTERN})/?",
    re.IGNORECASE,
)


def normalize_openalex_id(openalex_id, strict=False):
    """The short OpenAlex ID (`A5031124015`) in `openalex_id`, or None.

    strict=False (entity paths, internal ids) takes the first ID found anywhere in the text, so
    `/works/W123/anything` still finds W123. strict=True (filter values) takes the value only when
    it is one ID and nothing else: `A5031124015~editor` or `A5031124015/editor` used to answer as
    if it were `A5031124015` (every work of that author), so a filter now says it is not an ID
    (oxjob #2075)."""
    if not openalex_id:
        return None
    openalex_id = openalex_id.replace("\0", "").strip().upper()
    m = _STRICT_OPENALEX_ID_RE.fullmatch(openalex_id) if strict else _OPENALEX_ID_RE.search(openalex_id)
    return m.group(1) if m else None


def strict_openalex_id(value):
    """The short ID when a filter value is one OpenAlex ID and nothing else (short form in any case, or its
    URL), else None. An ID with text after it (`A5031124015~editor`, `A5031124015/editor`) used to filter as the
    ID alone, every work of that author; it is now a 400 that names the value (oxjob #2075)."""
    short_id = normalize_openalex_id(value, strict=True)
    if short_id or not value:
        return short_id
    found = normalize_openalex_id(value)
    if found:
        entity = get_entity_type(entity_for_id_prefix(found[0]))
        kind = f"{entity.display_name_singular} " if entity and entity.display_name_singular else ""
        raise APIQueryParamsError(
            f"'{value}' is not a valid OpenAlex {kind}ID. Give the ID alone, like {found} or "
            f"https://openalex.org/{found}; join several IDs with | (any of them) or + (all of them)."
        )
    return None


def get_full_openalex_id(openalex_id, strict=False):
    short_openalex_id = normalize_openalex_id(openalex_id, strict=strict)
    if short_openalex_id:
        full_openalex_id = f"https://openalex.org/{short_openalex_id}"
    else:
        full_openalex_id = None
    return full_openalex_id


def is_cached(request):
    bypass_cache = request.args.get("bypass_cache") == "true"
    # cache urls with group-by
    if (
        (request.args.get("group_by") or request.args.get("group-by"))
        and not request.args.get("format")
        and not bypass_cache
        and not settings.DEBUG
    ):
        cached = True
    else:
        cached = False
    return cached


def get_country_name(country_id):
    from core.country_names import get_country_name as friendly_country_name

    return friendly_country_name(country_id, default=country_id)


def is_field_class(field, class_name):
    """True when `field` is a `class_name` or a subclass of it. The engine's rules are keyed on the
    class NAME (a number can't be grouped, an OpenAlex ID has a display name...), so a small
    subclass must keep its parent's rules (oxjob #2065)."""
    return any(c.__name__ == class_name for c in type(field).__mro__)


def select_fields(request):
    """The field names in ?select=, or None when it names none. An empty select
    (`select=`, `select=,`) means every field, as if it were absent; a stray comma
    (`select=id,`) is ignored. An empty select used to reach marshmallow as
    only="": HTTP 500 (Sentry OPENALEX-SEARCH-API-4, oxjob #1913)."""
    fields = [f.strip() for f in (request.args.get("select") or "").split(",")]
    return [f for f in fields if f] or None


# Result fields the API used to return, with what to use instead: a ?select= naming one
# answers a 400 that says it was removed, rather than "not a valid select field".
REMOVED_SELECT_FIELDS = {
    # oxjob #1300: Aurora's frozen SDG tags, deprecated October 2026.
    "sustainable_development_goals_aurora": (
        "sustainable_development_goals_aurora was removed on 2 November 2026 (deprecated since October 2026). "
        "Use sustainable_development_goals. See https://help.openalex.org/api/deprecations/"
    ),
    # oxjob #2065: a work's book is now one of its parent works.
    "volume": (
        "volume was retired on 14 November 2026: a work's book is now one of its parent_works. "
        "Use select=parent_works (each entry has the same id and display_name, plus link_type)."
    ),
}


def check_select_field(field, schema_fields):
    """Raise the 400 for a ?select= field the schema doesn't declare."""
    if field in schema_fields:
        return
    if field in REMOVED_SELECT_FIELDS:
        raise APIQueryParamsError(REMOVED_SELECT_FIELDS[field])
    raise APIQueryParamsError(
        f"{field} is not a valid select field. Valid fields for select are: {', '.join(schema_fields)}."
    )


def check_select_fields(only_fields, schema):
    """Raise the 400 for the first ?select= name `schema` doesn't take: its declared fields, or its select_names when
    a release gate hides some of them (works, oxjob #3262: a GatedDict, asked only when a select names a hidden one)."""
    names = getattr(schema, "select_names", None)
    names = list(schema._declared_fields) if names is None else names
    for field in only_fields:
        check_select_field(field, names)


def process_only_fields(request, schema):
    only_fields = select_fields(request)
    if only_fields:
        check_select_fields(only_fields, schema)
        only_fields = [f"results.{field}" for field in only_fields]
        # add back meta and group_by fields
        only_fields.insert(0, "meta")
        only_fields.append("group_by")
    return only_fields


def dump_field_names_recurse(field, collected=None, prefix=None):
    if collected is None:
        collected = []
    if prefix is None:
        prefix = []
    if hasattr(field, "schema"):
        prefix = prefix + [field.name]
        for field2 in field.schema.fields.values():
            collected = dump_field_names_recurse(field2, collected, prefix=prefix)
    else:
        item = ".".join(prefix + [field.name])
        collected.append(item)
    return collected


def get_flattened_fields(schema):
    fields = schema.fields
    flattened_fields = []
    for field in fields.values():
        flattened_fields.extend(dump_field_names_recurse(field))
    return flattened_fields


def get_display_name(openalex_id):
    """Takes an openalex id and returns a single display name."""
    if not openalex_id:
        return None
    elif openalex_id == "null":
        return "unknown"

    if "https://openalex.org" not in openalex_id:
        openalex_id = f"https://openalex.org/{openalex_id}"

    index_name = get_index_name_by_id(openalex_id)
    s = Search(index=index_name)
    s = s.filter("term", ids__openalex__lower=openalex_id)
    response = s.execute()

    if response:
        display_name = response[0].display_name
    else:
        display_name = None
    return display_name


def get_entity_counts(request=None, connection=None):
    """
    Get counts for all entity types from Elasticsearch.
    Returns a dictionary mapping entity type names to their counts.

    Args:
        request: Flask request object (preferred - will auto-detect data version)
        connection: The Elasticsearch connection to use ('default' or 'walden') - only if request not provided
    """
    # Determine connection from request if provided, otherwise use explicit connection or default
    if connection is None and request is not None:
        connection = get_data_version_connection(request)
    elif connection is None:
        connection = 'default'

    # Use different index for works and authors when using walden connection (data-version=2)
    works_index = settings.WORKS_INDEX
    authors_index = settings.AUTHORS_INDEX_WALDEN if connection == 'walden' else settings.AUTHORS_INDEX_LEGACY

    entities_to_indices = {
        "authors": authors_index,
        "institutions": settings.INSTITUTIONS_INDEX,
        "sources": settings.SOURCES_INDEX,
        "publishers": settings.PUBLISHERS_INDEX,
        "funders": settings.FUNDERS_INDEX,
        "works": works_index,
        "topics": settings.TOPICS_INDEX,
        "subfields": settings.SUBFIELDS_INDEX,
        "fields": settings.FIELDS_INDEX,
        "domains": settings.DOMAINS_INDEX,
        "sustainable_development_goals": settings.SDGS_INDEX,
        "countries": settings.COUNTRIES_INDEX,
        "continents": settings.CONTINENTS_INDEX,
        "concepts": settings.CONCEPTS_INDEX,
        "keywords": settings.KEYWORDS_INDEX,
    }

    results = {}
    for name, index in entities_to_indices.items():
        s = Search(using=connection, index=index)
        results[name] = s.count()

    return results
